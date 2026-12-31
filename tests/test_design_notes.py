"""Prove the installed design-note leaves, exact SQLite acceptance and local Git freshness."""

import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.files import views
from pinboard.adapters.files.models import UnavailableViewRefresh, ViewWarning
from pinboard.adapters.sqlite.errors import (
    SQLiteWalRecoveryRequired,
    SQLiteWriteUnconfirmed,
    StorageError,
    StorageErrorCode,
)
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import design_notes
from pinboard.application.project_export import ProjectExportV13
from pinboard.domain import work_models
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import (
    IsolationReason,
    NativeTools,
    native_tools,
    shared_native_tools,
    validate_advertised_result,
)
from tests.sqlite_support import block_sqlite_commit
from tests.support import JsonObject


class DesignNoteTest(CheckpointPackageSupport):
    def request(self, fixture: CheckpointFixture, operation: str, **fields: JsonObject | str | int) -> JsonObject:
        return {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "item_id": "work-a",
                "operation": operation,
                **fields,
            }
        }

    def note(self, fixture: CheckpointFixture) -> JsonObject:
        definition = fixture.store.read_item_definition(WorkItemId("work-a")).definition
        assert definition is not None
        return {
            "schema": "pinboard-design-note/v1",
            "authority": "advisory",
            "definition_pin": {"revision": definition.revision, "digest": definition.digest},
            "observed_base_revision": fixture.brief.base_revision,
            "code_anchors": [{"path": "tracked.txt", "observation": "The original contract lives here."}],
            "baseline_gaps": ["The consumer duplicates the projection."],
            "target_architecture": "One producer owns the projection.",
            "refactor_sequence": ["Move the shared projection to the owner."],
            "dismissed_alternatives": [
                {"alternative": "Duplicate storage", "reason": "Two writers", "reopen_when": "A second owner appears."},
            ],
            "open_checks": ["Check the export consumer."],
            "verification_strategy": "Exercise the selected consumer through its public entry point.",
        }

    def design_call(self, native: NativeTools, request: JsonObject) -> JsonObject:
        return native.call_advertised_tool(tool_names.DESIGN_NOTE_TOOL, request)

    def test_named_note_published_after_the_brief_is_late_for_both_reviewers(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", additional_scope=("Design note revision: 1",))
        native = shared_native_tools()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        brief = native.call_advertised_tool(
            tool_names.BRIEF_LOOKUP_TOOL,
            roots | {"attempt_id": fixture.brief.attempt_id, "artifact_revision": fixture.brief.artifact_revision},
        )
        self.assertTrue(brief["verified"], brief)
        status_request: JsonObject = {
            "request": roots | {"operation": "status", "brief_artifact_ref_id": brief["artifact_ref_id"]}
        }
        job_request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}

        def candidate_prompt() -> bytes:
            job = self.review_result(fixture, job_request)
            self.assertEqual("ready", job["status"], job)
            reference = self.json_object(job["prompt_reference"])
            return read_artifact_bytes(fixture.work, str(reference["selector"]))

        before = native.call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, status_request)
        self.assertEqual("missing-named-revision", self.json_object(before["design_note"])["reason"])
        self.assertIn(b"names design note revision 1", candidate_prompt())

        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual(("published", "committed"), (published["status"], published["effect"]), published)
        metadata = self.json_object(published["metadata"])
        self.assertEqual(1, metadata["note_revision"])
        note_bytes = read_artifact_bytes(fixture.work, str(metadata["selector"]))

        with self.subTest(reviewer="brief"):
            after = native.call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, status_request)
            self.assertEqual(before["accepted_brief_sha256"], after["accepted_brief_sha256"])
            context = self.json_object(after["design_note"])
            for field in ("note_revision", "artifact_ref_id", "selector"):
                self.assertEqual(metadata[field], context[field])
            self.assertEqual(
                (sha256(note_bytes).hexdigest(), len(note_bytes)), (context["sha256"], context["size_bytes"])
            )
            self.assertEqual("named-published-after-brief", context["selection"])
        with self.subTest(reviewer="candidate"):
            prompt = candidate_prompt()
            self.assertIn(str(metadata["selector"]).encode(), prompt)
            self.assertIn(b"revision 1 (named-published-after-brief)", prompt)

    def test_candidate_review_commissions_exact_note_bytes_without_checking_freshness(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        native = shared_native_tools()
        job_request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        first_page = fixture.store.read_overview_page(0, 1)
        before = self.review_result(fixture, job_request)
        self.assertEqual("ready", before["status"], before)
        original_reference = self.json_object(before["prompt_reference"])
        original_selector = str(original_reference["selector"])
        original = read_artifact_bytes(fixture.work, original_selector)
        after_commission = fixture.store.read_overview_page(0, 1)
        self.assertNotEqual(first_page.revision, after_commission.revision)
        self.assertEqual(first_page.queue_revision, after_commission.queue_revision)

        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        metadata = self.json_object(published["metadata"])
        selector = str(metadata["selector"])
        note_bytes = read_artifact_bytes(fixture.work, selector)
        with patch(
            "pinboard.adapters.files.root.observe_design_anchors", side_effect=AssertionError("Review did Git work")
        ):
            later = self.review_result(fixture, job_request)
            self.assertEqual("ready", later["status"], later)
            self.assertEqual(original, read_artifact_bytes(fixture.work, original_selector))
            self.assertEqual(first_page.queue_revision, fixture.store.read_overview_page(0, 1).queue_revision)
            prompt_reference = self.json_object(later["prompt_reference"])
            prompt = read_artifact_bytes(fixture.work, str(prompt_reference["selector"]))
            self.assertEqual(sha256(prompt).hexdigest(), prompt_reference["sha256"])
            self.assertIn(b"published-after-brief", prompt)
            for identity in (selector, sha256(note_bytes).hexdigest()):
                self.assertIn(identity.encode(), prompt)
                self.assertNotIn(identity.encode(), original)
            evidence: JsonObject = {
                "request": {
                    "operation": "artifact-start",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "max_batch_bytes": "host-profile",
                    "source": {
                        "kind": "artifact",
                        "selector": selector,
                        "artifact_ref_id": metadata["artifact_ref_id"],
                        "sha256": sha256(note_bytes).hexdigest(),
                        "size_bytes": len(note_bytes),
                    },
                },
            }
            read = native.call_advertised_tool(tool_names.EVIDENCE_READ_TOOL, evidence)
            self.assertEqual(("ok", note_bytes.decode(), None), (read["status"], read["text"], read["continuation"]))
            replace_artifact_payload(fixture.work, selector, None)
            rejected = native.call_advertised_tool(tool_names.EVIDENCE_READ_TOOL, evidence)
            self.assertEqual(("rejected", "unchanged"), (rejected["status"], rejected["effect"]))
            reread = self.review_result(fixture, job_request)
            self.assertEqual(("ready", "unchanged"), (reread["status"], reread["effect"]))
            self.assertEqual(prompt_reference | {"ledger_changed": False}, reread["prompt_reference"])

    def test_brief_review_selects_named_history_or_the_note_available_at_acceptance(self) -> None:
        fixture = self.checkpoint_fixture()
        native = shared_native_tools()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}

        def publish_brief(revision: int, scope: tuple[str, ...]) -> JsonObject:
            brief = replace_struct(fixture.brief, artifact_revision=revision, scope=scope)
            published = native.call_advertised_tool(
                tool_names.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(brief)}
            )
            self.assertEqual("committed", published["status"], published)
            return self.json_object(published["reference"])

        def status_request(reference: JsonObject) -> JsonObject:
            return roots | {"operation": "status", "brief_artifact_ref_id": reference["artifact_ref_id"]}

        def status(reference: JsonObject) -> JsonObject:
            return native.call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, {"request": status_request(reference)})

        note = self.note(fixture)
        unpinned = publish_brief(2, fixture.brief.scope)
        self.assertNotIn("design_note", status(unpinned))
        first = self.design_call(native, self.request(fixture, "publish", note=note))
        first_ref = self.json_object(first["metadata"])
        first_revision = first_ref["note_revision"]
        later = self.json_object(status(unpinned)["design_note"])
        self.assertEqual(("published-after-brief", first_revision), (later["selection"], later["note_revision"]))
        omitted = publish_brief(3, fixture.brief.scope)
        second = self.design_call(
            native, self.request(fixture, "publish", note=note | {"open_checks": ["Check the projection and export."]})
        )
        self.assertNotEqual(first_revision, self.json_object(second["metadata"])["note_revision"])
        cited = publish_brief(
            4,
            (
                *fixture.brief.scope,
                f"Declined the alternatives for this checkpoint.\nDesign note revision: {first_revision}",
            ),
        )
        with patch(
            "pinboard.adapters.files.root.observe_design_anchors", side_effect=AssertionError("Review did Git work")
        ):
            missing_accounting = status(omitted)
            context = self.json_object(missing_accounting["design_note"])
            self.assertEqual("available-at-brief-acceptance", context["selection"])
            self.assertEqual(first_revision, context["note_revision"])
            named = self.json_object(status(cited)["design_note"])
            self.assertEqual(context | {"selection": "named"}, named)
            self.assertEqual(first_ref["artifact_ref_id"], named["artifact_ref_id"])
            raw = read_artifact_bytes(fixture.work, str(first_ref["selector"]))
            self.assertEqual((sha256(raw).hexdigest(), len(raw)), (named["sha256"], named["size_bytes"]))

            checkpoint = fixture.brief.checkpoint
            negative: JsonObject = {
                "schema": "pinboard-work-brief-review-needs-correction/v1",
                "artifact_revision": 1,
                "attempt_id": fixture.brief.attempt_id,
                "checkpoint_id": checkpoint.checkpoint_id,
                "reviewer_task_id": "note-accounting-reviewer",
                "status": "complete",
                "verdict": "needs-correction",
                **{
                    field: missing_accounting[field]
                    for field in ("accepted_brief_sha256", "checkpoint_sha256", "reviewed_authority_set_sha256")
                },
                "findings": [
                    {
                        "finding_id": "omitted-note",
                        "summary": "The brief omitted applicable advisory evidence.",
                        "detail": "The note was available before brief acceptance.",
                        "correction": "Account for the relevant advice in the existing brief.",
                    }
                ],
            }
            published = native.call_advertised_tool(
                tool_names.BRIEF_REVIEW_TOOL,
                {"request": status_request(omitted) | {"operation": "publish", "review": negative}},
            )
            self.assertEqual("committed", published["status"], published)
            needs_correction = status(omitted)
            self.assertEqual(
                ("needs-correction", context), (needs_correction["status"], needs_correction["design_note"])
            )

        for revision, marker, reason in (
            (5, "Design note revision: 90", "missing-named-revision"),
            (6, "Design note revision: wrong", "invalid-brief-reference"),
            (
                7,
                f"Design note revision: {first_revision}\nDesign note revision: {first_revision}",
                "invalid-brief-reference",
            ),
        ):
            with self.subTest(marker=marker):
                result = status(publish_brief(revision, (*fixture.brief.scope, marker)))
                self.assertEqual("no-needs-correction-evidence", result["status"])
                context = self.json_object(result["design_note"])
                self.assertEqual(("unavailable", reason), (context["kind"], context["reason"]))
                self.assertNotIn("artifact_ref_id", context)

        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE artifact_refs SET size_bytes = 0 WHERE artifact_ref_id = ?",
                (first_ref["artifact_ref_id"],),
            )
        damaged = status(cited)
        self.assertEqual("no-needs-correction-evidence", damaged["status"], damaged)
        context = self.json_object(damaged["design_note"])
        self.assertEqual(("unavailable", "invalid-note-metadata"), (context["kind"], context["reason"]))
        self.assertIn(str(first_revision), str(context["message"]))

    def test_published_note_reloads_and_all_freshness_states_match_the_sdk_schema(self) -> None:  # noqa: PLR0915 - one note from publication to every observation
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        note = self.note(fixture)
        before = fixture.store.validated_snapshot()
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        map_path = fixture.work / "views" / "map.html"
        map_before = map_path.read_bytes()
        item_request = self.request(fixture, "item")
        self.assertIsNone(self.item_status_with_root_discovery(native, item_request)["design_note"])
        published = self.design_call(native, self.request(fixture, "publish", note=note))
        self.assertEqual("published", published["status"], published)
        metadata = self.json_object(published["metadata"])
        selector = str(metadata["selector"])
        self.assertEqual("artifacts/designs/work-a/1.json", selector)
        raw = read_artifact_bytes(fixture.work, selector)
        decoded = msgspec.convert(note, type=design_notes.DesignNote)
        self.assertEqual(design_notes.canonical_bytes(decoded), raw)
        fresh_store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        after = fresh_store.validated_snapshot()
        (link,) = after.design_notes
        reference = next(ref for ref in after.artifact_references if ref.artifact_ref_id == link.artifact_ref_id)
        self.assertEqual(work_models.ArtifactKind.DESIGN, reference.kind)
        self.assertEqual((), reference.owners)
        self.assertEqual(before.lifecycle.definition_revisions, after.lifecycle.definition_revisions)
        self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
        self.assertEqual(before.transition_receipts, after.transition_receipts)
        self.assertEqual(map_before, map_path.read_bytes())
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(map_before, map_path.read_bytes())
        item_view = fixture.work / "views" / "items" / "work-a.md"
        self.assertIn("Design note (advisory)", item_view.read_text())
        self.assertIn("[Revision 1](../design-notes/work-a.json)", item_view.read_text())
        self.assertEqual(
            read_artifact_bytes(fixture.work, selector),
            (fixture.work / "views" / "design-notes" / "work-a.json").read_bytes(),
        )
        self.assertEqual(metadata, self.item_status_with_root_discovery(native, item_request)["design_note"])
        history = self.design_call(native, self.request(fixture, "history", limit=1))
        self.assertEqual([metadata], history["notes"])
        read = self.design_call(native, self.request(fixture, "read"))
        self.assertEqual(note, read["note"])
        base = fixture.brief.base_revision
        self.assertEqual({"kind": "fresh", "target_revision": base, "commit_distance": 0}, read["freshness"])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        current_export = self.run_json_cli(*fixture.common, "export")
        self.assertEqual(1, len(self.json_array(current_export["design_notes"])))
        changed = self.commit_all(fixture.project, "Commit a change along the anchored path")
        moved = self.design_call(native, self.request(fixture, "read"))
        self.assertEqual(
            {"kind": "code-moved", "target_revision": changed, "drifted_paths": ["tracked.txt"], "commit_distance": 1},
            moved["freshness"],
        )
        self.assertEqual(
            read["freshness"], self.design_call(native, self.request(fixture, "read", local_ref=base))["freshness"]
        )
        invalid_ref = self.design_call(native, self.request(fixture, "read", local_ref="missing-ref"))
        self.assertEqual("local-ref-unresolved", invalid_ref["code"])
        self.assertEqual("unchanged", invalid_ref["effect"])
        self.publish_from_file(native, fixture, {**note, "observed_base_revision": "a" * 40})
        unreachable = self.design_call(native, self.request(fixture, "read"))
        self.assertEqual(
            {"kind": "base-unreachable", "target_revision": changed, "base_revision": "a" * 40},
            unreachable["freshness"],
        )
        first_page = self.design_call(native, self.request(fixture, "history", limit=1))
        self.assertEqual(2, first_page["next_before_revision"])
        old_page = self.design_call(native, self.request(fixture, "history", limit=1, before_revision=2))
        self.assertEqual([metadata], old_page["notes"])
        self.assertIsNone(old_page["next_before_revision"])
        self.revise(fixture)
        def_changed = self.design_call(native, self.request(fixture, "read", note_revision=1))
        freshness = self.json_object(def_changed["freshness"])
        self.assertEqual("definition-changed", freshness["kind"])
        self.assertEqual(2, self.json_object(freshness["current_definition"])["revision"])
        self.assertEqual(
            [metadata], self.design_call(native, self.request(fixture, "history", before_revision=2))["notes"]
        )
        self.assertEqual(
            2,
            self.json_object(native.call_advertised_tool(tool_names.ITEM_STATUS_TOOL, item_request)["design_note"])[
                "note_revision"
            ],
        )
        stale = self.design_call(native, self.request(fixture, "publish", note=note))
        self.assertEqual(("definition-changed", "unchanged"), (stale["code"], stale["effect"]))
        self.assertEqual(2, len(fresh_store.validated_snapshot().design_notes))
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        code, exported, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, code, stderr)
        portable = msgspec.json.decode(exported, type=ProjectExportV13)
        self.assertEqual(fresh_store.validated_snapshot().design_notes, portable.design_notes)
        contents = next(
            value for value in portable.artifact_contents if value.artifact_ref_id == reference.artifact_ref_id
        )
        self.assertEqual(raw, contents.content.encode())

    def item_status_with_root_discovery(self, native: NativeTools, request: JsonObject) -> JsonObject:
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            status = native.call_advertised_tool(tool_names.ITEM_STATUS_TOOL, request)
        self.assertEqual(1, git.call_count)
        command = git.call_args.args[0]
        self.assertEqual(["git", "rev-parse"], command[:2])
        self.assertIn("--show-toplevel", command)
        self.assertIn("--git-common-dir", command)
        return status

    def publish_from_file(self, native: NativeTools, fixture: CheckpointFixture, note: JsonObject) -> None:
        path = fixture.work / "selected-note.json"
        raw = msgspec.json.format(msgspec.json.encode(note), indent=2)
        path.write_bytes(raw)
        published = self.design_call(
            native, self.request(fixture, "publish-file", note_path=str(path), note_sha256=sha256(raw).hexdigest())
        )
        self.assertEqual("published", published["status"], published)
        self.assertEqual(2, self.json_object(published["metadata"])["note_revision"])

    def revise(self, fixture: CheckpointFixture) -> None:
        before = fixture.call_native_tool(tool_names.ITEM_DEFINITION_TOOL, self.request(fixture, "current"))
        updated = self.transition_result(
            fixture,
            self.project_action(fixture, "revise-item:work-a"),
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": before["definition_revision"],
                "expected_digest": before["definition_digest"],
                "source_task": "design-note-test",
                "reason": "Clarify the outcome.",
                "definition": {**self.json_object(before["definition"]), "title": "Revised design target"},
            },
        )
        self.assertEqual("committed", updated["status"], updated)

    def test_refusals_and_acceptance_failure_preserve_the_last_accepted_ledger(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        note = self.note(fixture)
        before = fixture.store.validated_snapshot()
        invalid = self.design_call(native, self.request(fixture, "publish", note={**note, "extra": "unknown"}))
        self.assertEqual(("input-invalid", "unchanged"), (invalid["code"], invalid["effect"]))
        source = fixture.work / "selected-note.json"
        source.write_bytes(msgspec.json.encode(note))
        file_rejection = self.design_call(
            native, self.request(fixture, "publish-file", note_path=str(source), note_sha256="b" * 64)
        )
        self.assertEqual("input-file-digest-mismatch", file_rejection["code"])
        db_error = StorageError(StorageErrorCode.INVALID_STATE, "Controlled acceptance failure")
        with patch("pinboard.adapters.sqlite.design_notes.artifacts.accept_artifact_reference", side_effect=db_error):
            failed = self.design_call(native, self.request(fixture, "publish", note=note))
        self.assertEqual(("rejected", "publication-failed"), (failed["status"], failed["code"]), failed)
        self.assertEqual([], failed["changed_surfaces"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        warning = UnavailableViewRefresh(ViewWarning("Views unavailable", "Run pinboard views rebuild."))
        with patch("pinboard.mcp.design_note_operations.refresh", return_value=warning):
            retry = self.design_call(native, self.request(fixture, "publish", note=note))
        self.assertEqual("published-with-warning", retry["status"], retry)
        self.assertEqual(["accepted-artifact-reference", "ledger"], retry["changed_surfaces"])
        self.assertEqual(1, len(fixture.store.validated_snapshot().design_notes))

    def test_publication_reports_an_unconfirmed_sqlite_commit(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        before = fixture.store.validated_snapshot()
        request = self.request(fixture, "publish", note=self.note(fixture))
        error = SQLiteWriteUnconfirmed(StorageErrorCode.OPERATION_FAILED, "Unable to verify the commit.")
        with patch("pinboard.adapters.sqlite.design_notes.artifacts.accept_artifact_reference", side_effect=error):
            first = self.design_call(native, request)
            second = self.design_call(native, request)
        self.assertEqual([], first["changed_surfaces"])
        self.assertEqual([], second["changed_surfaces"])
        for response in (first, second):
            self.assertEqual("write-outcome-unconfirmed", response["status"])
            self.assertEqual("unconfirmed", response["effect"])
            self.assertEqual("do-not-retry", response["retry"])
            self.assertIsNone(response["state_changed"])
        self.assertEqual(first["selector"], second["selector"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_confirmed_rollback_allows_identical_inline_and_file_publication(self) -> None:
        native = shared_native_tools()
        for operation in ("publish", "publish-file"):
            with self.subTest(operation=operation):
                fixture = self.checkpoint_fixture(local=True)
                note = self.note(fixture)
                if operation == "publish":
                    request = self.request(fixture, operation, note=note)
                else:
                    source = fixture.work / "note.json"
                    content = msgspec.json.encode(note)
                    source.write_bytes(content)
                    request = self.request(
                        fixture, operation, note_path=str(source), note_sha256=sha256(content).hexdigest()
                    )
                store = SQLiteWorkStore(fixture.work / "state.sqlite3")
                before = store.validated_snapshot()
                with block_sqlite_commit(fixture.work / "state.sqlite3"):
                    refused = self.design_call(native, request)
                self.assertEqual("STORAGE_BUSY", refused["code"])
                self.assertEqual("unchanged", refused["effect"])
                self.assertEqual("retry-same-input", refused["retry"])
                self.assertEqual([], refused["changed_surfaces"])
                self.assertEqual(before, store.validated_snapshot())
                published = self.design_call(native, request)
                self.assertEqual("published", published["status"], published)
                self.assertEqual(1, self.json_object(published["metadata"])["note_revision"])
                self.assertEqual(note, self.design_call(native, self.request(fixture, "read", note_revision=1))["note"])

    def test_note_read_reports_wal_recovery_without_an_acceptance_effect(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        database = fixture.work / "state.sqlite3"
        error = SQLiteWalRecoveryRequired(database, database.with_name("state.sqlite3-wal"))
        with patch("pinboard.adapters.sqlite.design_notes.database.open_database", side_effect=error):
            read = self.design_call(native, self.request(fixture, "read"))
        self.assertEqual("SQLITE_WAL_RECOVERY_REQUIRED", read["code"])
        self.assertEqual(str(database), read["database_path"])
        self.assertEqual("unchanged", read["effect"])
        self.assertEqual([], read["changed_surfaces"])

    def test_publication_schema_couples_view_warnings_to_the_committed_status(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        warning = ViewWarning("Views unavailable", "Run pinboard views rebuild.")
        fault = StorageError(StorageErrorCode.INVALID_STATE, "Controlled acceptance failure")
        contradictory: list[JsonObject] = []

        for existing_bytes, view_warning in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(existing_bytes=existing_bytes, view_warning=view_warning):
                note = {**self.note(fixture), "target_architecture": f"Case {existing_bytes}, {view_warning}"}
                request = self.request(fixture, "publish", note=note)
                if existing_bytes:
                    with patch(
                        "pinboard.adapters.sqlite.design_notes.artifacts.accept_artifact_reference", side_effect=fault
                    ):
                        unaccepted = self.design_call(native, request)
                    self.assertEqual(("rejected", []), (unaccepted["status"], unaccepted["changed_surfaces"]))
                if view_warning:
                    with patch(
                        "pinboard.mcp.design_note_operations.refresh", return_value=UnavailableViewRefresh(warning)
                    ):
                        published = self.design_call(native, request)
                else:
                    published = self.design_call(native, request)

                status = "published-with-warning" if view_warning else "published"
                surfaces = ["accepted-artifact-reference", "ledger"]
                self.assertEqual(status, published["status"])
                self.assertEqual(surfaces, published["changed_surfaces"])
                self.assertEqual(
                    {"message": warning.message, "repair": warning.repair} if view_warning else None,
                    published["warning"],
                )
                wrong_status = "published" if view_warning else "published-with-warning"
                contradictory.append({**published, "status": wrong_status})

        for payload in contradictory:
            with (
                self.subTest(status=payload["status"], surfaces=payload["changed_surfaces"]),
                self.assertRaisesRegex(RuntimeError, "Invalid structured content returned by tool"),
            ):
                validate_advertised_result(tool_names.DESIGN_NOTE_TOOL, payload)

    def test_two_publishers_allocate_distinct_revisions_under_one_item_pin(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        first = self.enterContext(native_tools(IsolationReason.CONCURRENT_EXECUTOR))
        second = self.enterContext(native_tools(IsolationReason.CONCURRENT_EXECUTOR))
        rendezvous = Barrier(2, timeout=10)

        def publish(native: NativeTools, target: str) -> JsonObject:
            note = {**self.note(fixture), "target_architecture": target}
            rendezvous.wait()
            return self.design_call(native, self.request(fixture, "publish", note=note))

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = (pool.submit(publish, first, "First proposal"), pool.submit(publish, second, "Second proposal"))
            results = tuple(call.result() for call in calls)
        self.assertEqual(["published", "published"], [result["status"] for result in results], results)
        self.assertEqual({1, 2}, {self.json_object(result["metadata"])["note_revision"] for result in results})
        self.assertEqual(2, len(SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().design_notes))

    def test_failed_publication_does_not_consume_revision_after_definition_changes(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        original = self.note(fixture)
        db_error = StorageError(StorageErrorCode.INVALID_STATE, "Controlled acceptance failure")
        with patch("pinboard.adapters.sqlite.design_notes.artifacts.accept_artifact_reference", side_effect=db_error):
            failed = self.design_call(native, self.request(fixture, "publish", note=original))
        self.assertEqual(("rejected", []), (failed["status"], failed["changed_surfaces"]), failed)
        self.assertEqual([], self.design_call(native, self.request(fixture, "history"))["notes"])

        self.revise(fixture)
        stale = self.design_call(native, self.request(fixture, "publish", note=original))
        self.assertEqual(("definition-changed", "unchanged"), (stale["code"], stale["effect"]))
        current = self.note(fixture)
        self.assertNotEqual(original["definition_pin"], current["definition_pin"])
        published = self.design_call(native, self.request(fixture, "publish", note=current))
        self.assertEqual("published", published["status"], published)
        metadata = self.json_object(published["metadata"])
        self.assertEqual(1, metadata["note_revision"])
        self.assertEqual(current["definition_pin"], metadata["definition_pin"])
        self.assertEqual([metadata], self.design_call(native, self.request(fixture, "history"))["notes"])

    def test_delayed_item_view_publication_leaves_the_newest_advisory_revision(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        first = self.enterContext(native_tools(IsolationReason.CONCURRENT_EXECUTOR))
        second = self.enterContext(native_tools(IsolationReason.CONCURRENT_EXECUTOR))
        note = self.note(fixture)
        older_write = Event()
        allow_older_write = Event()
        later_lock = Event()
        original_replace = views.atomic_replace
        original_flock = views.fcntl.flock

        def wait_before_older_item_write(path: Path, content: bytes) -> None:
            if path.name == "work-a.md" and b"[Revision 1](../design-notes/work-a.json)" in content:
                older_write.set()
                if not allow_older_write.wait(10):
                    self.fail("Timed out waiting to resume the older item-view write.")
            original_replace(path, content)

        def observe_lock(descriptor: int, operation: int) -> None:
            if older_write.is_set() and not allow_older_write.is_set():
                later_lock.set()
            original_flock(descriptor, operation)

        with (
            patch.object(views, "atomic_replace", wait_before_older_item_write),
            patch.object(views.fcntl, "flock", observe_lock),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            earlier = pool.submit(self.design_call, first, self.request(fixture, "publish", note=note))
            try:
                self.assertTrue(older_write.wait(10), "The first publication did not reach the item view.")
                newer_note = {**note, "target_architecture": "A later proposal"}
                later = pool.submit(self.design_call, second, self.request(fixture, "publish", note=newer_note))
                self.assertTrue(later_lock.wait(10), "The later publication did not reach the board lock.")
            finally:
                allow_older_write.set()
            self.assertEqual("published", earlier.result()["status"])
            newest = later.result()
            self.assertEqual("published", newest["status"], newest)

        selector = str(self.json_object(newest["metadata"])["selector"])
        self.assertEqual("artifacts/designs/work-a/2.json", selector)
        page = (fixture.work / "views" / "items" / "work-a.md").read_text()
        self.assertIn("[Revision 2](../design-notes/work-a.json)", page)
        self.assertEqual(
            read_artifact_bytes(fixture.work, selector),
            (fixture.work / "views" / "design-notes" / "work-a.json").read_bytes(),
        )

    def test_revision_selectors_at_the_sqlite_integer_boundary(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual("published", published["status"])
        maximum_revision = 2**63 - 1
        for operation, selector, accepted in (
            ("read", "note_revision", "rejected"),
            ("history", "before_revision", "history"),
        ):
            with self.subTest(operation=operation):
                maximum = self.design_call(native, self.request(fixture, operation, **{selector: maximum_revision}))
                self.assertEqual(accepted, maximum["status"])
                if operation == "read":
                    self.assertEqual("note-not-found", maximum["code"])
                else:
                    self.assertEqual([published["metadata"]], maximum["notes"])
                out_of_range = self.design_call(
                    native, self.request(fixture, operation, **{selector: maximum_revision + 1})
                )
                self.assertEqual(("input-invalid", "unchanged"), (out_of_range["code"], out_of_range["effect"]))
                self.assertIn(selector, str(out_of_range["message"]))

    def test_malformed_stored_link_names_its_item_and_revision_in_validate_and_export(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual("published", published["status"])
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE item_design_notes SET observed_base_revision = ? WHERE item_id = ? AND note_revision = ?",
                ("not-a-commit", "work-a", 1),
            )
        for operation, status, expected_code in (
            ("validate", 10, "WORK_STATE_INVALID"),
            ("export", 12, "STORAGE_INVARIANT_VIOLATION"),
        ):
            with self.subTest(operation=operation):
                code, stdout, stderr = self.run_cli(*fixture.common, operation, "--json")
                self.assertEqual(status, code, stderr)
                self.assertEqual("", stderr)
                self.assertIn(expected_code, stdout)
                self.assertIn("Design note 'work-a' revision 1", stdout)
                self.assertIn("observed_base_revision", stdout)

    def test_missing_historical_definition_reports_the_exact_stale_note(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual("published", published["status"])
        self.revise(fixture)
        request = self.request(fixture, "read", note_revision=1)
        stale = self.design_call(native, request)
        self.assertEqual("definition-changed", self.json_object(stale["freshness"])["kind"])
        published_current = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual("published", published_current["status"], published_current)
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "DELETE FROM work_item_definition_revisions WHERE item_id = ? AND definition_revision = ?",
                ("work-a", 1),
            )

        subject = "Design note 'work-a' revision 1"
        for operation, status, expected_code in (
            ("validate", 10, "WORK_STATE_INVALID"),
            ("export", 12, "STORAGE_INVARIANT_VIOLATION"),
        ):
            with self.subTest(operation=operation):
                code, stdout, stderr = self.run_cli(*fixture.common, operation, "--json")
                self.assertEqual(status, code, (stdout, stderr))
                self.assertEqual("", stderr)
                self.assertIn(expected_code, stdout)
                self.assertIn(subject, stdout)
                self.assertIn("definition revision 1", stdout)
        for read_request in (request, self.request(fixture, "history")):
            with self.subTest(request=read_request):
                damaged = self.design_call(native, read_request)
                self.assertEqual(("stored-note-invalid", "unchanged"), (damaged["code"], damaged["effect"]))
                self.assertIn(subject, str(damaged["message"]))
        latest = self.design_call(native, self.request(fixture, "read"))
        self.assertEqual(published_current["metadata"], latest["metadata"])
        status = native.call_advertised_tool(tool_names.ITEM_STATUS_TOOL, self.request(fixture, "item"))
        self.assertEqual(published_current["metadata"], status["design_note"])

    def test_damaged_bindings_name_the_selected_note_before_general_checks(self) -> None:
        native = shared_native_tools()
        for damage, sql, use_artifact_id, reason in (
            ("missing item", "DELETE FROM work_items WHERE item_id = ?", False, "owning item"),
            (
                "wrong definition pin",
                "UPDATE item_design_notes SET definition_digest = hex(zeroblob(32)) WHERE item_id = ?",
                False,
                "historical definition revision",
            ),
            (
                "wrong current definition digest",
                """UPDATE work_item_definition_revisions
                   SET definition_digest = hex(zeroblob(32)), after_digest = hex(zeroblob(32))
                   WHERE item_id = ?""",
                False,
                "historical definition revision",
            ),
            (
                "missing reference",
                "DELETE FROM artifact_refs WHERE artifact_ref_id = ?",
                True,
                "missing its accepted artifact reference",
            ),
            (
                "wrong kind",
                "UPDATE artifact_refs SET kind = 'evidence' WHERE artifact_ref_id = ?",
                True,
                "mismatched artifact reference",
            ),
            (
                "wrong key",
                "UPDATE artifact_refs SET artifact_key = 'work-b' WHERE artifact_ref_id = ?",
                True,
                "mismatched artifact reference",
            ),
            (
                "wrong revision",
                "UPDATE artifact_refs SET artifact_revision = 2 WHERE artifact_ref_id = ?",
                True,
                "mismatched artifact reference",
            ),
            (
                "wrong selector",
                "UPDATE artifact_refs SET relative_path = 'unreadable' WHERE artifact_ref_id = ?",
                True,
                "mismatched artifact reference",
            ),
            (
                "bad metadata",
                "UPDATE artifact_refs SET created_at = 'bad-time' WHERE artifact_ref_id = ?",
                True,
                "invalid accepted artifact reference",
            ),
            (
                "attempt ownership",
                "INSERT INTO artifact_ownership VALUES (?, 'work-a-1', X'7b7d')",
                True,
                "attempt ownership",
            ),
        ):
            with self.subTest(damage=damage):
                fixture = self.checkpoint_fixture(local=True)
                published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
                self.assertEqual("published", published["status"], published)
                artifact_id = self.json_object(published["metadata"])["artifact_ref_id"]
                with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
                    changed = connection.execute(sql, (artifact_id if use_artifact_id else "work-a",))
                    self.assertEqual(1, changed.rowcount)
                self.assert_invalid_binding(fixture, native, reason, item_missing=damage == "missing item")

    def assert_invalid_binding(
        self, fixture: CheckpointFixture, native: NativeTools, reason: str, *, item_missing: bool
    ) -> None:
        subject = "Design note 'work-a' revision 1"
        for operation, status, code in (
            ("validate", 10, "WORK_STATE_INVALID"),
            ("export", 12, "STORAGE_INVARIANT_VIOLATION"),
        ):
            with self.subTest(operation=operation):
                actual, stdout, stderr = self.run_cli(*fixture.common, operation, "--json")
                self.assertEqual(status, actual, (stdout, stderr))
                self.assertEqual("", stderr)
                self.assertIn(code, stdout)
                self.assertIn(subject, stdout)
                self.assertIn(reason, stdout)
        for operation in ("read", "history"):
            with self.subTest(operation=operation):
                result = self.design_call(native, self.request(fixture, operation))
                if item_missing:
                    self.assertEqual(("item-not-found", "unchanged"), (result["code"], result["effect"]))
                    self.assertIn("work-a", str(result["message"]))
                else:
                    self.assertEqual(("stored-note-invalid", "unchanged"), (result["code"], result["effect"]))
                    self.assertIn(subject, str(result["message"]))
                    self.assertIn(reason, str(result["message"]))

    def test_malformed_verified_json_names_the_selected_note_but_history_and_status_use_metadata(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        published = self.design_call(native, self.request(fixture, "publish", note=self.note(fixture)))
        self.assertEqual("published", published["status"], published)
        metadata = self.json_object(published["metadata"])
        selector = str(metadata["selector"])
        malformed = b"{"
        replace_artifact_payload(fixture.work, selector, malformed)
        self.record_bytes(fixture.work / "state.sqlite3", metadata, malformed)

        invalid = self.design_call(native, self.request(fixture, "read", note_revision=1))
        self.assertEqual(("stored-note-invalid", "unchanged"), (invalid["code"], invalid["effect"]))
        self.assertIn("Design note 'work-a' revision 1", str(invalid["message"]))
        self.assertEqual([metadata], self.design_call(native, self.request(fixture, "history"))["notes"])
        status = native.call_advertised_tool(tool_names.ITEM_STATUS_TOOL, self.request(fixture, "item"))
        self.assertEqual(metadata, status["design_note"])
        for operation, expected_status, code in (
            ("validate", 10, "DESIGN_NOTE_INVALID"),
            ("export", 12, "STORAGE_INVARIANT_VIOLATION"),
        ):
            with self.subTest(operation=operation):
                actual, stdout, stderr = self.run_cli(*fixture.common, operation, "--json")
                self.assertEqual(expected_status, actual, (stdout, stderr))
                self.assertIn(code, stdout)
                self.assertIn(selector, stdout)

    def test_canonical_note_damage_rejects_read_validate_and_export_but_keeps_status_metadata(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        native = shared_native_tools()
        note = self.note(fixture)
        published = self.design_call(native, self.request(fixture, "publish", note=note))
        meta = self.json_object(published["metadata"])
        selector = str(meta["selector"])
        modified = b" " + read_artifact_bytes(fixture.work, selector)
        replace_artifact_payload(fixture.work, selector, modified)
        self.record_bytes(fixture.work / "state.sqlite3", meta, modified)
        self.assertEqual("stored-note-invalid", self.design_call(native, self.request(fixture, "read"))["code"])
        status = native.call_advertised_tool(tool_names.ITEM_STATUS_TOOL, self.request(fixture, "item"))
        self.assertEqual(meta, status["design_note"])
        code, stdout, stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(10, code, stderr)
        self.assertIn("DESIGN_NOTE_INVALID", stdout)
        self.assertIn("artifacts/designs/work-a/1.json", stdout)
        code, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertNotEqual(0, code, (stdout, stderr))
        self.assertIn("artifacts/designs/work-a/1.json", stdout)

    def record_bytes(self, db_path: Path, meta: JsonObject, content: bytes) -> None:
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute(
                "UPDATE artifact_refs SET content_sha256 = ?, size_bytes = ? WHERE artifact_ref_id = ?",
                (sha256(content).hexdigest(), len(content), meta["artifact_ref_id"]),
            )
