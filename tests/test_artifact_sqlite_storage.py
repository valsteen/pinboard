"""Normal v23 artifact effects and the guarded v22 migration."""

import contextlib
import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from msgspec.structs import replace as replace_struct

from pinboard.adapters import artifact_repository, native_inputs
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifact_blobs, artifacts, database
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.decision_reads import SelectedBriefReader
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    authority_operations,
    candidate_snapshots,
    dispatch_models,
    hotspot_map,
    project_export,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifacts import ArtifactPayloadFailure, NewArtifact, VerifiedArtifactContents
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HostId, LeaseId, TaskId, WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes, terminal_payloads_as_in_v22
from tests.checkpoint_support import CheckpointFixture
from tests.domain_support import expect_success
from tests.native_support import artifact_read_arguments
from tests.sqlite_support import block_sqlite_commit, downgrade_to_v21, downgrade_to_v22
from tests.support import SQLITE_NOW, JsonObject, board_reader
from tests.test_item_status_facts import ItemLifecycleSupport
from tests.test_proposals import proposal as proposal_input


class ArtifactSQLiteStorageTest(ItemLifecycleSupport):
    def _accept(self, fixture: CheckpointFixture, key: str, data: bytes) -> ArtifactRefId:
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, key, 1, ".txt", data)
        prepared = repository.prepare(artifact)
        accepted = expect_success(
            fixture.store.accept_artifact_reference(
                prepared,
                SQLITE_NOW,
                artifact_identity.AttemptMembership(
                    AttemptId(fixture.brief.attempt_id), artifact_identity.AttemptRole.SOURCE
                ),
            )
        )
        self.assertEqual(prepared.content, repository.read(accepted.reference))
        self.assertFalse((fixture.work / prepared.selector).exists())
        return accepted.reference.artifact_ref_id

    def _create_proposal(self, fixture: CheckpointFixture, item_id: str, evidence: tuple[str, ...]) -> None:
        created = fixture.call_advertised_tool(
            tool_names.PROPOSAL_CREATE_TOOL,
            {
                **self.roots(fixture),
                "proposal": proposal_input() | {"proposal_id": item_id, "evidence": list(evidence)},
                "actor_task_id": "proposal-author",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", created["status"], created)

    def test_proposal_citations_survive_terminal_purge_and_new_intake(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        shared = self._accept(fixture, "proposed-evidence", b"evidence for the new item")
        reference = fixture.store.read_artifact_reference_by_id(shared)
        assert reference is not None
        self._create_proposal(fixture, "available-citation", (reference.selector,))
        path = fixture.work / "state.sqlite3"
        self.complete(fixture, "Completed with an independently reviewed candidate.")
        self.assertEqual(reference, SQLiteWorkStore(path).read_artifact_reference_by_id(shared))
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")
        self._create_proposal(fixture, "purged-citation", (reference.selector, "source:arbitrary"))
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.run_json_cli(*fixture.common, "diagnose")
        exported = msgspec.json.decode(
            msgspec.json.encode(self.run_json_cli(*fixture.common, "export")), type=project_export.ProjectExportV13
        )
        self.assertNotIn(shared, {value.artifact_ref_id for value in exported.artifact_contents})
        self.assertEqual(
            {"available-citation": (reference.selector,), "purged-citation": (reference.selector, "source:arbitrary")},
            {
                value.proposal_id: value.evidence
                for value in exported.proposals
                if value.proposal_id in {"available-citation", "purged-citation"}
            },
        )
        with contextlib.closing(sqlite3.connect(path)) as connection:
            self.assertEqual(
                [("available-citation", reference.selector), ("purged-citation", reference.selector)],
                connection.execute(
                    "SELECT proposal_id, selector FROM proposal_evidence WHERE selector = ? ORDER BY proposal_id",
                    (reference.selector,),
                ).fetchall(),
            )
        self.assert_consolidation_keeps_citations(fixture, reference.selector)

    def assert_consolidation_keeps_citations(self, fixture: CheckpointFixture, purged_selector: str) -> None:
        note = self._publish_design_note(fixture, self.roots(fixture), "purged-citation")
        source = fixture.call_advertised_tool(
            tool_names.ITEM_DEFINITION_TOOL,
            {"request": self.roots(fixture) | {"operation": "current", "item_id": "purged-citation"}},
        )
        definition = self.json_object(source["definition"])
        selection: JsonObject = {
            "sources": [{"item_id": "purged-citation", "replacement_cost": "The campaign owns the same goal."}],
            "campaign": {
                "item_id": "citation-campaign",
                "create": True,
                "definition": definition
                | {
                    "title": "Citation campaign",
                    "checkpoints": ["usable"],
                    "route_facts": self.json_object(definition["route_facts"])
                    | {"size_class": "campaign", "declares_checkpoints": True},
                },
            },
            "checkpoint_targets": [],
            "membership_intent": {"kind": "no-initiatives"},
        }
        request = self.roots(fixture) | {"selection": selection, "actor_task_id": "consolidation-owner"}
        preview = fixture.call_advertised_tool(
            tool_names.CONSOLIDATE_TOOL, {"request": request | {"operation": "preview"}}
        )
        self.assertEqual("ok", preview["status"], preview)
        committed = fixture.call_advertised_tool(
            tool_names.CONSOLIDATE_TOOL,
            {
                "request": request
                | {
                    "operation": "confirm",
                    "binding": preview["binding"],
                    "human_confirmation": "Consolidate these cited requirements.",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", committed["status"], committed)
        self.assert_purged_note(fixture, note, "purged-citation")
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.run_json_cli(*fixture.common, "diagnose")
        exported = msgspec.json.decode(
            msgspec.json.encode(self.run_json_cli(*fixture.common, "export")), type=project_export.ProjectExportV13
        )
        campaign = next(value for value in exported.proposals if value.proposal_id == "citation-campaign")
        self.assertIn(purged_selector, campaign.evidence)

    def test_rolls_back_checkpoint_reference_blob_and_receipt_after_first_insert(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.record_commissioned_review(fixture, fixture.candidate_revision, "artifact-sqlite-reviewer")
        before = fixture.store.validated_snapshot()
        payload = self.json_object(json.loads(fixture.payload.read_bytes()))
        action = self.project_action(fixture, "accept-checkpoint:work-a-1")
        path = fixture.work / "state.sqlite3"
        real_insert = artifacts.insert_blob
        inserted: list[ArtifactRefId] = []

        def insert(
            connection: sqlite3.Connection,
            artifact_ref_id: ArtifactRefId,
            reference: stored_state.ArtifactReference,
            content: bytes,
        ) -> None:
            if inserted:
                error = sqlite3.OperationalError("locked during second payload insert")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            real_insert(connection, artifact_ref_id, reference, content)
            inserted.append(artifact_ref_id)

        with patch.object(artifacts, "insert_blob", side_effect=insert):
            failed = self.transition_result(fixture, action, payload)
        self.assertEqual("infrastructure-failure", failed["status"], failed)
        self.assertEqual([], failed["changed_surfaces"])
        self.assertEqual(1, len(inserted))
        fresh = SQLiteWorkStore(path)
        self.assertEqual(before, fresh.validated_snapshot())
        with contextlib.closing(sqlite3.connect(path)) as connection:
            self.assertIsNone(
                connection.execute("SELECT 1 FROM artifact_blobs WHERE artifact_ref_id = ?", inserted).fetchone()
            )
        committed = self.transition_result(fixture, action, payload)
        self.assertEqual("committed", committed["status"], committed)
        self.assertEqual(len(before.artifact_references) + 4, len(fresh.validated_snapshot().artifact_references))

    def _publish_design_note(
        self, fixture: CheckpointFixture, roots: JsonObject, item_id: str
    ) -> stored_state.ArtifactReference:
        definition = fixture.store.read_item_definition(WorkItemId(item_id)).definition
        assert definition is not None
        note = fixture.call_advertised_tool(
            tool_names.DESIGN_NOTE_TOOL,
            {
                "request": roots
                | {
                    "operation": "publish",
                    "item_id": item_id,
                    "note": {
                        "schema": "pinboard-design-note/v1",
                        "authority": "advisory",
                        "definition_pin": {"revision": definition.revision, "digest": definition.digest},
                        "observed_base_revision": fixture.brief.base_revision,
                        "code_anchors": [{"path": "tracked.txt", "observation": "The original contract lives here."}],
                        "baseline_gaps": ["Two consumers read the evidence."],
                        "target_architecture": "One producer accepts the evidence.",
                        "refactor_sequence": ["Move to the common owner."],
                        "dismissed_alternatives": [],
                        "open_checks": ["Check the consumer."],
                        "verification_strategy": "Check the selected API.",
                    },
                }
            },
        )
        self.assertEqual("published", note["status"], note)
        metadata = self.json_object(note["metadata"])
        reference = fixture.store.read_artifact_reference_by_id(ArtifactRefId(int(str(metadata["artifact_ref_id"]))))
        assert reference is not None
        return reference

    def assert_purged_note(
        self, fixture: CheckpointFixture, note: stored_state.ArtifactReference, item_id: str
    ) -> None:
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertEqual(note, fresh.read_artifact_reference_by_id(note.artifact_ref_id))
        identity: JsonObject = {
            "artifact_ref_id": note.artifact_ref_id,
            "selector": note.selector,
            "sha256": note.content_sha256,
            "size_bytes": note.size_bytes,
        }
        result = fixture.call_advertised_tool(
            tool_names.EVIDENCE_READ_TOOL, artifact_read_arguments(self.roots(fixture), identity)
        )
        self.assertEqual(
            ("ARTIFACT_PURGED", "do-not-retry", "unchanged"), (result["code"], result["retry"], result["effect"])
        )
        self.assertFalse((fixture.work / "views" / "design-notes" / f"{item_id}.json").exists())

    def test_direct_close_keeps_payload_through_stale_and_rolled_back_writes(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        roots = self.roots(fixture)
        already_closed = self._publish_design_note(fixture, roots, "work-b")
        previous_queue = fixture.store.read_overview_page(0, 1).queue_revision
        self._create_proposal(fixture, "queue-only", (already_closed.selector,))
        self.assertEqual(previous_queue + 1, fixture.store.read_overview_page(0, 1).queue_revision)
        self.assertTrue(read_artifact_bytes(fixture.work, already_closed.selector))
        note = self._publish_design_note(fixture, roots, "work-c")
        action = self.project_action(fixture, "close:work-c")
        request: JsonObject = roots | {
            "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
            "payload": {"outcome": "done", "reason": "Delivered.", "human_decision": "Close the delivered work."},
            "actor_task_id": "coordinator",
            "actor_host_id": "local",
        }
        path = fixture.work / "state.sqlite3"
        before = fixture.store.validated_snapshot()
        selector = note.selector
        original = read_artifact_bytes(fixture.work, selector)
        stale = request | {"receipt": self.json_object(request["receipt"]) | {"subject_revision": "0"}}
        refused = fixture.call_advertised_tool(tool_names.CLOSE_TOOL, stale)
        self.assertEqual("unchanged", refused["effect"], refused)
        with block_sqlite_commit(path), self.assertRaises(UnexpectedToolError) as failed:
            fixture.call_native_tool(tool_names.CLOSE_TOOL, request)
        cause = failed.exception.__cause__
        assert isinstance(cause, StorageError), cause
        self.assertEqual(StorageErrorCode.BUSY, cause.code)
        self.assertEqual(before, SQLiteWorkStore(path).validated_snapshot())
        self.assertEqual(original, read_artifact_bytes(fixture.work, selector))
        closed = fixture.call_advertised_tool(tool_names.CLOSE_TOOL, request)
        self.assertEqual("committed", closed["status"], closed)
        self.assert_purged_note(fixture, note, "work-c")
        self.assert_purged_note(fixture, already_closed, "work-b")
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_pr_review_closes_purge_note_for_accepted_and_stopped_outcomes(self) -> None:
        for outcome, state in (("accepted", "done"), ("stopped", "dropped")):
            with self.subTest(outcome=outcome):
                self.assert_pr_review_purges_note(outcome, state)

    def assert_pr_review_purges_note(self, outcome: str, expected_state: str) -> None:
        fixture = self.checkpoint_fixture(local=True)
        item_id = WorkItemId("work-c")
        roots = self.roots(fixture)
        note = self._publish_design_note(fixture, roots, item_id)
        current = fixture.store.read_item_status(item_id)
        definition = fixture.store.read_item_definition(item_id).definition
        assert current is not None and definition is not None
        request = roots | {"item_id": item_id, "actor_task_id": "project-owner", "actor_host_id": "local"}
        started = fixture.call_advertised_tool(
            tool_names.PR_REVIEW_TOOL,
            {
                "request": request
                | {
                    "operation": "start",
                    "expected_subject_revision": current.work_item.subject_revision,
                    "brief": {
                        "schema": "pinboard-pr-review-brief/v1",
                        "item_id": item_id,
                        "definition_revision": definition.revision,
                        "definition_digest": definition.digest,
                        "pr_url": "https://github.com/example/repo/pull/42",
                        "pr_author": "colleague",
                        "requirements": [
                            {
                                "source": "issue:42",
                                "expected_behavior": "The CLI serves the selected record.",
                                "consumer": "CLI",
                                "owner": "application",
                            }
                        ],
                        "repository_criteria": ["Repository tests"],
                        "prepared_by_task_id": "project-owner",
                    },
                }
            },
        )
        self.assertEqual("committed", started["status"], started)
        closed = fixture.call_advertised_tool(
            tool_names.PR_REVIEW_TOOL,
            {
                "request": request
                | {
                    "operation": "close",
                    "expected_subject_revision": started["subject_revision"],
                    "close": {
                        "schema": "pinboard-pr-review-close/v1",
                        "item_id": item_id,
                        "final_round_history_id": None,
                        "last_reviewed_head": None,
                        "newer_observed_head": None,
                        "newer_observation_source": None,
                        "final_dispositions": [],
                        "human_direction": "Close the PR review with the selected outcome.",
                        "human_task_id": "project-owner",
                        "outcome": outcome,
                    },
                }
            },
        )
        self.assertEqual("committed", closed["status"], closed)
        final = SQLiteWorkStore(fixture.work / "state.sqlite3").read_item_status(item_id)
        assert final is not None
        self.assertEqual(expected_state, final.work_item.state.value)
        self.assert_purged_note(fixture, note, item_id)

    def test_migration_binds_live_shared_and_closed_note_bytes_and_reverses(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        live_id = self._accept(fixture, "compressed-live", b"live text\n" * 100)
        shared_id = self._accept(fixture, "shared", b"shared")
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        for item_id in ("work-b", "work-c"):
            self._publish_design_note(fixture, roots, item_id)
        state = fixture.store.validated_snapshot()
        note_ids = {str(note.item_id): note.artifact_ref_id for note in state.design_notes}
        refs = {reference.artifact_ref_id: reference for reference in state.artifact_references}
        self.assert_note_projection_rebuilds(fixture, refs[note_ids["work-c"]])
        path = fixture.work / "state.sqlite3"
        downgrade_to_v21(path)
        step = schema_procedure.preview_schema(path)
        assert isinstance(step, schema_procedure.PlannedSchema) and isinstance(
            step.plan, schema_procedure.ReviewPauseAdvancePlan
        ), step
        applied = schema_procedure.apply_schema(path, step.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(22, applied.resulting_version)
        # A terminal receipt and the live attempt both refer to the same payload.
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                """INSERT INTO transition_history
                   SELECT (SELECT max(history_id) + 1 FROM transition_history),
                          (SELECT revision FROM project_meta),
                          'close:work-b', 'close', 'work-b', ?, 'evidence',
                          'project', NULL, NULL, 'decision/v1', '{}',
                          'transition-receipt/v1', '{"evidence":"Shared evidence","outcome":"superseded"}', ?
                   FROM project_meta""",
                (shared_id, SQLITE_NOW.isoformat()),
            )
        closed_path = fixture.work / refs[note_ids["work-b"]].selector
        closed_data = closed_path.read_bytes()
        closed_path.unlink()
        live_path = fixture.work / refs[live_id].selector
        live_data = live_path.read_bytes()
        v22_image = path.read_bytes()
        with contextlib.closing(sqlite3.connect(path)) as connection:
            database._verify_v22_schema(connection)
        plan = self.run_json_cli(*fixture.common, "migrate-schema")
        bound = self.json_object(plan["plan"])
        self.assertEqual("pinboard-schema-plan/v17", bound["schema"])
        self.assertEqual(1, bound["purged_artifact_count"])
        self.assertEqual(hashlib.sha256(v22_image).hexdigest(), bound["source_sha256"])
        plan_id = str(plan["plan_id"])
        self.assertEqual(v22_image, path.read_bytes())

        live_path.write_bytes(b"bad")
        status, _, _ = self.run_cli(*fixture.common, "migrate-schema", "--apply", plan_id, "--json")
        self.assertNotEqual(0, status)
        self.assertEqual(v22_image, path.read_bytes())
        live_path.write_bytes(live_data)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self.assertEqual(v22_image, (fixture.work / "migration" / f"{plan_id}.v22").read_bytes())
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self._assert_reversal_refuses_legacy_failure(fixture, ("--reverse", plan_id), closed_path)
        closed_path.write_bytes(closed_data)
        reverse = self.run_json_cli(*fixture.common, "migrate-schema", "--reverse", plan_id)
        self._assert_imported_payloads(fixture, roots, live_id, shared_id, note_ids, refs, live_data)
        self._assert_reversal_guards_and_exact_restore(
            fixture, plan_id, str(reverse["plan_id"]), refs[live_id], live_data, v22_image
        )

    def _assert_reversal_guards_and_exact_restore(
        self,
        fixture: CheckpointFixture,
        plan_id: str,
        reverse_id: str,
        live_reference: stored_state.ArtifactReference,
        live_data: bytes,
        v22_image: bytes,
    ) -> None:
        path = fixture.work / "state.sqlite3"
        apply_reverse = ("--apply", reverse_id)
        self._assert_reversal_refuses_legacy_failure(fixture, ("--reverse", plan_id), fixture.work / "artifacts")
        self._assert_reversal_refuses_legacy_failure(fixture, apply_reverse, fixture.work / "artifacts")
        (fixture.work / "legacy-artifacts").rename(fixture.work / "artifacts")
        live_path = fixture.work / live_reference.selector
        live_path.write_bytes(b"!" + live_data[1:])
        self._assert_reversal_refuses_legacy_failure(fixture, ("--reverse", plan_id), live_path)
        self._assert_reversal_refuses_legacy_failure(fixture, apply_reverse, live_path)
        self.assertEqual(live_data, read_artifact_bytes(fixture.work, live_reference.selector))
        live_path.write_bytes(live_data)
        self.assertEqual("reversed", self.run_json_cli(*fixture.common, "migrate-schema", *apply_reverse)["status"])
        self.assertEqual(v22_image, path.read_bytes())
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        live_path.unlink()
        self._assert_reversal_refuses_legacy_failure(fixture, apply_reverse, live_path)
        live_path.write_bytes(live_data)
        self._accept(fixture, "accepted-after-migration", b"new accepted bytes")
        later_image = path.read_bytes()
        status, _, _ = self.run_cli(*fixture.common, "migrate-schema", "--reverse", plan_id, "--json")
        self.assertNotEqual(0, status)
        self.assertEqual(later_image, path.read_bytes())

    def _assert_reversal_refuses_legacy_failure(
        self, fixture: CheckpointFixture, arguments: tuple[str, str], resource: Path
    ) -> None:
        path = fixture.work / "state.sqlite3"
        v23_image = path.read_bytes()
        status, stdout, stderr = self.run_cli(*fixture.common, "migrate-schema", *arguments, "--json")
        self.assertNotEqual(0, status, stdout + stderr)
        refusal = self.json_object(json.loads(stdout))
        self.assertEqual("SCHEMA_MIGRATION_INVALID", refusal["code"], refusal)
        self.assertEqual([], refusal["changed_surfaces"], refusal)
        self.assertIn(str(resource), str(refusal["message"]))
        self.assertEqual(v23_image, path.read_bytes())

    def test_terminal_attempt_and_live_preparation_with_the_same_id_have_distinct_ownership(self) -> None:
        fixture = self.checkpoint_fixture()
        shared_id = self._accept(fixture, "shared-by-proposal", b"source for another item")
        with terminal_payloads_as_in_v22():
            self.complete(fixture, "Completed with an independently reviewed candidate.")
        terminal = fixture.store.validated_snapshot()
        brief = next(
            reference
            for reference in terminal.artifact_references
            if reference.artifact_ref_id == terminal.lifecycle.attempts[0].brief_artifact_ref_id
        )
        shared = next(reference for reference in terminal.artifact_references if reference.artifact_ref_id == shared_id)
        same_name = fixture.brief.attempt_id
        self._create_proposal(fixture, same_name, (shared.selector,))
        expect_success(
            authority_operations.start_preparation_authority(
                fixture.store,
                work_item_id=WorkItemId(same_name),
                task_id=TaskId("preparer"),
                host_id=HostId("local"),
                lease_id=LeaseId("preparation"),
                acquired_at=SQLITE_NOW,
                expires_at=SQLITE_NOW + timedelta(minutes=5),
            )
        )
        prompt = "Prepare the work selected by the new item."
        staged = dispatch_models.publish_agent_prompt(
            fixture.store,
            ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work)),
            subject=dispatch_models.WorkerPromptSubject(f"{same_name}-1"),
            prompt=prompt,
            accepted_at=SQLITE_NOW,
        )
        assert isinstance(staged, dispatch_models.PublishedAgentPrompt), staged
        before = fixture.store.validated_snapshot()
        path = fixture.work / "state.sqlite3"
        downgrade_to_v22(path)
        (fixture.work / brief.selector).unlink()

        planned = self.run_json_cli(*fixture.common, "migrate-schema")
        bound = self.json_object(planned["plan"])
        self.assertGreater(int(str(bound["purged_artifact_count"])), 1)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(planned["plan_id"]))
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")

        self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        exported = self.run_json_cli(*fixture.common, "export")
        states = {
            reference["artifact_ref_id"]: reference["availability"]
            for row in self.json_array(exported["artifact_references"])
            if (reference := self.json_object(row))
        }
        self.assertEqual("purged", states[brief.artifact_ref_id])
        self.assertEqual("purged", states[shared_id])
        self.assertEqual(prompt.encode(), read_artifact_bytes(fixture.work, staged.reference.selector))
        self.assert_purge_reads_available_candidates(path)
        self.assert_purged_brief_reads_selected(fixture, brief)

    def assert_purged_brief_reads_selected(
        self, fixture: CheckpointFixture, brief: stored_state.ArtifactReference
    ) -> None:
        statements: list[str] = []
        open_database = artifact_repository.open_database

        def traced_exact_open(path: Path, mode: database.OpenMode) -> sqlite3.Connection:
            connection = open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        roots = self.roots(fixture)
        reference: JsonObject = {
            "artifact_ref_id": brief.artifact_ref_id,
            "selector": brief.selector,
            "sha256": brief.content_sha256,
            "size_bytes": brief.size_bytes,
        }
        with patch.object(artifact_repository, "open_database", traced_exact_open):
            selected = self.json_object(artifact_read_arguments(roots, reference)["request"])
            artifact = self.json_object(selected["source"])
            publication = {key: value for key, value in artifact.items() if key != "artifact_ref_id"} | {
                "kind": "publication"
            }
            for source in (artifact, publication):
                for budget in (8000, 420, 1):
                    with self.subTest(budget=budget, source=source["kind"]):
                        selected.update(source=source, max_batch_bytes=budget)
                        absent = fixture.call_advertised_tool(tool_names.EVIDENCE_READ_TOOL, {"request": selected})
                        self.assertEqual(
                            ("ARTIFACT_PURGED", "do-not-retry", "unchanged"),
                            (absent["code"], absent["retry"], absent["effect"]),
                        )
                        self.assertIn("permanently unavailable", str(absent["recovery"]))
                        self.assertNotIn("restart", str(absent["recovery"]))
            accepted_brief = fixture.call_advertised_tool(
                tool_names.BRIEF_LOOKUP_TOOL,
                roots | {"attempt_id": brief.key, "artifact_revision": brief.revision},
            )
            self.assertEqual(("ARTIFACT_PURGED", "do-not-retry"), (accepted_brief["code"], accepted_brief["retry"]))
        self.assertTrue(any("LEFT JOIN artifact_blobs" in statement for statement in statements))
        self.assertFalse(any("json_tree(" in statement for statement in statements))

    def assert_purge_reads_available_candidates(self, path: Path) -> None:
        with contextlib.closing(sqlite3.connect(path)) as connection:
            purge_plan = tuple(
                str(row[3])
                for row in connection.execute("EXPLAIN QUERY PLAN " + artifact_blobs.PURGE_CLOSED_PAYLOADS_SQL)
            )
        self.assertTrue(any("USING COVERING INDEX artifact_blobs_available" in detail for detail in purge_plan))
        self.assertEqual(
            [],
            [
                detail
                for detail in purge_plan
                if detail.startswith(("SCAN", "MATERIALIZE", "USE TEMP B-TREE"))
                and "USING COVERING INDEX artifact_blobs_available" not in detail
            ],
            purge_plan,
        )

    def assert_live_note_projection(
        self, fixture: CheckpointFixture, reference: stored_state.ArtifactReference
    ) -> None:
        item_view = fixture.work / "views" / "items" / "work-c.md"
        line = next(line for line in item_view.read_text().splitlines() if "[Revision 1]" in line)
        link = line.split("](", 1)[1].split(")", 1)[0]
        projection = item_view.parent / link
        self.assertEqual(fixture.work / "views" / "design-notes" / "work-c.json", projection.resolve())
        self.assertEqual(read_artifact_bytes(fixture.work, reference.selector), projection.read_bytes())
        validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        self.assertNotIn("design-notes/work-c.json", str(validation["diagnostics"]))

    def assert_note_projection_rebuilds(
        self, fixture: CheckpointFixture, reference: stored_state.ArtifactReference
    ) -> None:
        self.assert_live_note_projection(fixture, reference)
        (fixture.work / "views" / "design-notes" / "work-c.json").unlink()
        self.assertIn("design-notes/work-c.json", self.run_cli(*fixture.common, "validate", "--json")[1])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assert_live_note_projection(fixture, reference)

    def _assert_imported_payloads(
        self,
        fixture: CheckpointFixture,
        roots: JsonObject,
        live_id: ArtifactRefId,
        shared_id: ArtifactRefId,
        note_ids: dict[str, ArtifactRefId],
        refs: dict[ArtifactRefId, stored_state.ArtifactReference],
        live_data: bytes,
    ) -> None:
        legacy = fixture.work / "legacy-artifacts"
        (fixture.work / "artifacts").rename(legacy)
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        exported = self.run_json_cli(*fixture.common, "export")
        self.assertIsInstance(
            msgspec.json.decode(msgspec.json.encode(exported), type=project_export.ProjectExportV13),
            project_export.ProjectExportV13,
        )
        availability = {
            row["artifact_ref_id"]: row["availability"]
            for value in self.json_array(exported["artifact_references"])
            if (row := self.json_object(value))
        }
        self.assertEqual("purged", availability[note_ids["work-b"]])
        self.assertEqual("available", availability[shared_id])
        self.assertEqual("available", availability[note_ids["work-c"]])
        self.assert_live_note_projection(fixture, refs[note_ids["work-c"]])
        closed_item_view = (fixture.work / "views" / "items" / "work-b.md").read_text()
        self.assertIn("Revision 1 for definition revision", closed_item_view)
        self.assertIn("The accepted body was purged.", closed_item_view)
        self.assertNotIn("[Revision 1]", closed_item_view)
        self.assertFalse((fixture.work / "views" / "design-notes" / "work-b.json").exists())
        self.assertEqual(live_data, read_artifact_bytes(fixture.work, refs[live_id].selector))
        unavailable = fixture.call_advertised_tool(
            tool_names.DESIGN_NOTE_TOOL, {"request": roots | {"operation": "read", "item_id": "work-b"}}
        )
        self.assertEqual("artifact-purged", unavailable["code"], unavailable)

    def test_native_launch_projection_can_be_recreated_without_legacy_files(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")
        request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        job = self.review_result(fixture, request)
        self.assertEqual("ready", job["status"], job)
        reference = self.json_object(job["prompt_reference"])
        path = fixture.work / "views" / "artifact-inputs" / f"{reference['sha256']}.txt"
        launch = self.json_object(self.json_object(job["native_launch"])["arguments"])
        self.assertIn(str(path), str(launch["message"]))
        prompt = path.read_bytes()
        self.assertEqual(hashlib.sha256(prompt).hexdigest(), reference["sha256"])
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        identity: JsonObject = {
            "artifact_ref_id": reference["accepted_artifact_reference_id"],
            "selector": reference["selector"],
            "sha256": reference["sha256"],
            "size_bytes": reference["size_bytes"],
        }
        page = fixture.call_advertised_tool(
            tool_names.EVIDENCE_READ_TOOL,
            {
                "request": roots
                | {
                    "operation": "artifact-start",
                    "source": {"kind": "artifact", **identity},
                    "max_batch_bytes": 8000,
                }
            },
        )
        self.assertEqual("ok", page["status"], page)
        self.assertTrue(prompt.decode().startswith(str(page["text"])))
        path.unlink()
        repeated = self.review_result(fixture, request)
        self.assertEqual(reference["selector"], self.json_object(repeated["prompt_reference"])["selector"])
        self.assertEqual(prompt, path.read_bytes())

    def test_review_projects_exact_historical_return_and_reads_report_its_later_purge(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        history_id = self.return_for_review(fixture, "Correct the selected candidate.")
        candidates = self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id}
        selection: JsonObject = {"kind": "historical", "return_history_id": history_id}
        request = candidates | {"selection": selection}
        historical = fixture.call_advertised_tool(tool_names.RETURN_CONTEXT_TOOL, request)
        self.assertEqual("ready", historical["status"], historical)
        context = self.json_object(historical["context"])
        reference = self.json_object(context["starting_candidate_reference"])
        evidence = self.json_object(context["starting_candidate_read"])
        accepted = read_artifact_bytes(fixture.work, str(reference["selector"]))
        snapshot = candidate_snapshots.decode_candidate_snapshot(accepted)
        current_candidate = self.submit_candidate(fixture, "corrected-candidate")
        self.assertNotEqual(snapshot.candidate, current_candidate)
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")

        job = self.review_result(
            fixture,
            {"kind": "correction", "candidate_revision": current_candidate, "correction_history_id": history_id},
        )
        self.assertEqual("ready", job["status"], job)
        snapshot_path = fixture.work / "views" / "artifact-inputs" / f"{reference['sha256']}.json"
        self.assertEqual(accepted, snapshot_path.read_bytes())
        prompt = self.json_object(job["prompt_reference"])
        prompt_bytes = read_artifact_bytes(fixture.work, str(prompt["selector"]))
        self.assertIn(str(snapshot_path).encode(), prompt_bytes)
        self.assertFalse((fixture.work / "artifacts").exists())

        self.complete(replace(fixture, candidate_revision=current_candidate), "Completed the correction.")
        before = fixture.store.validated_snapshot()
        selected = fixture.call_advertised_tool(tool_names.RETURN_CONTEXT_TOOL, request)
        paged = fixture.call_advertised_tool(str(evidence["tool"]), self.json_object(evidence["arguments"]))
        for result in (selected, paged):
            self.assertEqual(
                ("ARTIFACT_PURGED", "do-not-retry", "unchanged"), (result["code"], result["retry"], result["effect"])
            )
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_attempt_inspection_reports_missing_brief_projection_with_a_read_only_recovery(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        arguments = self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "reconciliation": None}
        before = fixture.store.validated_snapshot()
        present = fixture.call_advertised_tool(tool_names.ATTEMPT_INSPECT_TOOL, arguments)
        self.assertEqual(("pinboard-mcp-attempt-inspection-result/v3", "ok"), (present["schema"], present["status"]))
        accepted = self.json_object(present["accepted_brief"])
        native_path = accepted["path"]
        assert isinstance(native_path, str), accepted
        projection = Path(native_path)
        expected = projection.read_bytes()
        self.assertEqual(read_artifact_bytes(fixture.work, str(accepted["selector"])), expected)
        projection.unlink()

        missing = fixture.call_advertised_tool(tool_names.ATTEMPT_INSPECT_TOOL, arguments)
        self.assertEqual(("pinboard-mcp-attempt-inspection-result/v3", "ok"), (missing["schema"], missing["status"]))
        self.assertEqual([], missing["changed_surfaces"], missing)
        self.assertEqual(accepted | {"path": None}, missing["accepted_brief"])
        recovery = self.json_object(self.json_object(missing["accepted_brief"])["evidence_read"])
        self.assertEqual(tool_names.EVIDENCE_READ_TOOL, recovery["tool"])
        page = fixture.call_advertised_tool(str(recovery["tool"]), self.json_object(recovery["arguments"]))
        self.assertEqual("ok", page["status"], page)
        self.assertTrue(page["text"], page)
        self.assertTrue(expected.decode().startswith(str(page["text"])))
        self.assertFalse(projection.exists())
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_attempt_inspection_reports_purged_terminal_candidate_recovery(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.complete(fixture, "Completed with an independently reviewed candidate.")
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")
        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId(fixture.brief.attempt_id))
        assert snapshot is not None
        self.assertFalse((fixture.work / "artifacts").exists())

        before = fixture.store.validated_snapshot()
        inspection = fixture.call_advertised_tool(
            tool_names.ATTEMPT_INSPECT_TOOL,
            self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "reconciliation": None},
        )
        self.assertEqual("pinboard-mcp-attempt-inspection-result/v3", inspection["schema"])
        self.assertEqual("ok", inspection["status"], inspection)
        self.assertEqual(
            {
                "kind": "purged",
                "artifact_ref_id": int(snapshot.reference.artifact_ref_id),
                "selector": snapshot.reference.selector,
            },
            inspection["candidate_recovery"],
        )
        self.assertEqual([], inspection["changed_surfaces"])
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_advertised_review_job_recovers_after_a_prerequisite_projection_fails(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        before = fixture.store.validated_snapshot()
        projections = fixture.work / "views" / "artifact-inputs"
        projections.parent.mkdir(exist_ok=True)
        projections.write_text("Blocks native JSON input projection.")
        try:
            refused = self.review_result(fixture, request)
            self.assertEqual("rejected", refused["status"], refused)
            self.assertEqual("ACTION_NOT_AVAILABLE", refused["code"])
            self.assertEqual("unchanged", refused["effect"])
            self.assertEqual("retry-same-input", refused["retry"])
            self.assertEqual([], refused["changed_surfaces"])
            self.assertIn(str(projections), str(refused["message"]))
            self.assertIn("Restore access", str(refused["message"]))
            self.assertEqual(before, fixture.store.validated_snapshot())
        finally:
            projections.unlink()
        self.assertEqual("ready", self.review_result(fixture, request)["status"])

    def test_advertised_review_job_recovers_a_committed_prompt_after_projection_fails(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        before = fixture.store.validated_snapshot()
        materialize = native_inputs.materialize

        def deny_prompt(work_root: Path, content: bytes, suffix: str) -> Path:
            if suffix == ".txt":
                raise FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "Native prompt projection sync denied.")
            return materialize(work_root, content, suffix)

        with patch.object(native_inputs, "materialize", deny_prompt):
            failed = self.review_result(fixture, request)
        self.assertEqual("failed-after-publication", failed["status"], failed)
        self.assertEqual("NATIVE_PROJECTION_FAILED", failed["code"], failed)
        self.assertEqual("do-not-retry", failed["retry"])
        self.assertEqual("committed", failed["effect"])
        self.assertEqual(["accepted-artifact-reference", "ledger"], failed["changed_surfaces"])
        after = fixture.store.validated_snapshot()
        self.assertEqual(len(before.artifact_references) + 1, len(after.artifact_references))
        facts = {
            str(fact["field"]): fact["value"]
            for row in self.json_array(failed["observed"])
            if (fact := self.json_object(row))
        }
        reference_from_warning: JsonObject = {
            "artifact_ref_id": facts["artifact_ref_id"],
            "selector": facts["artifact_selector"],
            "sha256": facts["sha256"],
            "size_bytes": facts["size_bytes"],
        }
        page = fixture.call_advertised_tool(
            tool_names.EVIDENCE_READ_TOOL, artifact_read_arguments(self.roots(fixture), reference_from_warning)
        )
        self.assertEqual("ok", page["status"], page)
        self.assertTrue(
            read_artifact_bytes(fixture.work, str(facts["artifact_selector"])).decode().startswith(str(page["text"]))
        )
        resumed = self.review_result(fixture, request)
        self.assertEqual(("ready", "unchanged"), (resumed["status"], resumed["effect"]), resumed)
        reference = self.json_object(resumed["prompt_reference"])
        projection = fixture.work / "views" / "artifact-inputs" / f"{reference['sha256']}.txt"
        self.assertEqual(read_artifact_bytes(fixture.work, str(reference["selector"])), projection.read_bytes())
        self.assertEqual(after, fixture.store.validated_snapshot())

    def test_aggregate_keeps_board_membership_and_ready_review_on_the_same_snapshot(self) -> None:
        for scope in hotspot_map.AggregateViewScope:
            with self.subTest(scope=scope):
                self.assert_aggregate_snapshot_interleaving(scope)

    def assert_aggregate_snapshot_interleaving(self, scope: hotspot_map.AggregateViewScope) -> None:
        fixture = self.checkpoint_fixture()
        self.return_for_review(fixture, "Rework.")
        candidate = self.submit_candidate(fixture, "reviewed")
        reader = board_reader(fixture.work, fixture.store)
        read_records = sqlite_store._read_live_board_records
        advanced = False

        def interleave(
            connection: sqlite3.Connection, now: datetime, read_brief_payloads: SelectedBriefReader
        ) -> query_models.LiveBoardRecords:
            nonlocal advanced
            captured = read_records(connection, now, read_brief_payloads)
            if advanced:
                return captured
            advanced = True
            created = fixture.call_advertised_tool(
                tool_names.PROPOSAL_CREATE_TOOL,
                {
                    **self.roots(fixture),
                    "proposal": {**proposal_input(), "proposal_id": "arriving-item"},
                    "actor_task_id": "proposal-author",
                    "actor_host_id": "local",
                },
            )
            self.assertEqual("committed", created["status"], created)
            self.record_ready(fixture, candidate)
            return captured

        with patch.object(sqlite_store, "_read_live_board_records", interleave):
            captured = reader.read_aggregate_snapshot(scope, SQLITE_NOW)
        fresh = reader.read_aggregate_snapshot(scope, SQLITE_NOW)

        old_items = {item.overview.item_id: item for item in captured.board.items}
        new_items = {item.overview.item_id: item for item in fresh.board.items}
        self.assertNotIn("arriving-item", old_items)
        self.assertIn("arriving-item", new_items)
        old_attempt, new_attempt = old_items["work-a"].attempt, new_items["work-a"].attempt
        assert old_attempt is not None and new_attempt is not None
        self.assertIsInstance(old_attempt.condition, query_models.SubmittedForReviewCondition)
        self.assertIsInstance(new_attempt.condition, query_models.ReviewedReadyCondition)

    def _add_selected_attempt(
        self, fixture: CheckpointFixture, item: str, state: work_models.AttemptState, *, damaged: bool
    ) -> tuple[AttemptId, ArtifactRefId]:
        """Seed additional decision inputs with exact brief identities and the requested review state."""
        self._create_proposal(fixture, item, ("source:board-evidence",))
        item_id, attempt_id = WorkItemId(item), AttemptId(f"{item}-1")
        definition = fixture.store.read_item_definition(item_id).definition
        assert definition is not None
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authorization = work_brief_models.AcceptedScopeAuthorization(item_id, definition.revision)
        brief = replace_struct(
            fixture.brief,
            item_id=item_id,
            attempt_id=attempt_id,
            accepted_scope=work_brief_models.AcceptedScope(definition.revision, definition.digest),
            checkpoint=replace_struct(
                checkpoint,
                contracts=tuple(replace_struct(row, authorization_basis=authorization) for row in checkpoint.contracts),
                verification=tuple(
                    replace_struct(row, authorization_basis=authorization) for row in checkpoint.verification
                ),
            ),
        )
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        published = repository.prepare(
            NewArtifact(
                work_models.ArtifactKind.BRIEF, attempt_id, 1, ".json", work_briefs.canonical_work_brief_bytes(brief)
            )
        )
        accepted = expect_success(
            fixture.store.accept_artifact_reference(
                published,
                SQLITE_NOW,
                artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
            )
        ).reference
        with fixture.store.write() as transaction:
            connection = transaction.connection
            connection.execute("UPDATE work_items SET state = ? WHERE item_id = ?", (state.value, item_id))
            connection.execute(
                """INSERT INTO attempts (
                       attempt_id, item_id, state, branch, base_revision, provenance, brief_artifact_ref_id,
                       brief_artifact_kind, result_artifact_ref_id, result_artifact_kind, candidate_revision,
                       candidate_recorded_at, accepted_scope_revision, accepted_scope_digest, subject_revision,
                       recorded_at, updated_at
                   )
                   SELECT ?, w.item_id, w.state, a.branch, a.base_revision, a.provenance, ?, 'brief',
                          a.result_artifact_ref_id, a.result_artifact_kind,
                          CASE w.state WHEN 'review' THEN ? END,
                          CASE w.state WHEN 'review' THEN w.updated_at END,
                          ?, ?, w.subject_revision, w.recorded_at, w.updated_at
                   FROM attempts a, work_items w WHERE a.attempt_id = 'work-a-1' AND w.item_id = ?""",
                (
                    attempt_id,
                    accepted.artifact_ref_id,
                    fixture.candidate_revision,
                    definition.revision,
                    definition.digest,
                    item_id,
                ),
            )
            if state == work_models.AttemptState.ACTIVE:
                connection.execute(
                    """INSERT INTO transition_history (
                           project_revision, action_id, action_kind, subject_id, authorization_kind,
                           input_schema, input_json, outcome_schema, outcome_json, committed_at
                       )
                       SELECT (SELECT revision + 1 FROM project_meta), ?, h.action_kind, ?, h.authorization_kind,
                              h.input_schema, h.input_json, h.outcome_schema, h.outcome_json, h.committed_at
                       FROM transition_history h, work_items w
                       WHERE h.subject_id = 'work-a-1' AND h.outcome_schema = 'checkpoint-acceptance/v2'
                         AND w.item_id = ?""",
                    (f"accept-checkpoint:{attempt_id}", attempt_id, item_id),
                )
                connection.execute("UPDATE project_meta SET revision = revision + 1")
            if damaged:
                connection.execute(
                    "UPDATE artifact_blobs SET content_encoding = 'raw', payload = ? WHERE artifact_ref_id = ?",
                    (b"incorrect bytes", accepted.artifact_ref_id),
                )
        return attempt_id, accepted.artifact_ref_id

    def _board_blob_queries(self, fixture: CheckpointFixture) -> list[str]:
        statements: list[str] = []
        open_database = sqlite_store.open_database

        def traced_open(path: Path, mode: database.OpenMode) -> sqlite3.Connection:
            connection = open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(sqlite_store, "open_database", traced_open):
            board_reader(fixture.work, fixture.store).read_aggregate_snapshot(
                hotspot_map.AggregateViewScope.BOARD_ONLY, SQLITE_NOW
            )
        return [
            statement
            for statement in statements
            if "FROM artifact_blobs" in statement or "JOIN artifact_blobs" in statement
        ]

    def test_board_batches_both_selected_brief_decisions_once_and_isolates_failed_payloads(self) -> None:
        fixture = self.accepted_package_fixture()
        baseline = self._board_blob_queries(fixture)
        self.assertEqual(1, len(baseline), baseline)
        expected: dict[AttemptId, tuple[bool, bool]] = {AttemptId("work-a-1"): (True, False)}
        selected_ids: set[ArtifactRefId] = set()
        for state in (work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW):
            for index in range(3):
                damaged = index == 2
                attempt_id, identity = self._add_selected_attempt(
                    fixture, f"selected-{state.value}-{index}", state, damaged=damaged
                )
                selected_ids.add(identity)
                expected[attempt_id] = (
                    state == work_models.AttemptState.ACTIVE and damaged,
                    state == work_models.AttemptState.REVIEW and not damaged,
                )
        scaled = self._board_blob_queries(fixture)
        self.assertEqual(len(baseline), len(scaled), scaled)
        self.assertEqual(
            expected,
            {
                attempt.attempt: (attempt.checkpoint_requires_rebind, attempt.requires_brief_review)
                for attempt in fixture.store.read_current_action_snapshot(SQLITE_NOW).attempts
            },
        )
        keys = scaled[0].split(" IN (", 1)[1].split(")", 1)[0].split(", ")
        self.assertEqual(len(selected_ids) + 1, len(keys))
        self.assertTrue(selected_ids <= {ArtifactRefId(int(key)) for key in keys})
        with fixture.store.write() as transaction:
            connection = transaction.connection
            revision = connection.execute("SELECT max(project_revision) FROM transition_history").fetchone()[0]
            connection.executemany(
                """INSERT INTO transition_history (
                       project_revision, action_id, action_kind, subject_id, authorization_kind,
                       input_schema, input_json, outcome_schema, outcome_json, committed_at
                   )
                   VALUES (?, 'inspect:unrelated', 'inspect', 'unrelated', 'project', 'decision/v1', '{}',
                           'transition-receipt/v1', '{"evidence":"Unrelated","outcome":"inspect"}', ?)""",
                ((value, SQLITE_NOW.isoformat()) for value in range(revision + 1, revision + 31)),
            )
            connection.execute("UPDATE project_meta SET revision = ?", (revision + 30,))
        self.assertEqual(scaled, self._board_blob_queries(fixture))

    def test_whole_board_verifies_selected_blobs_with_one_query_for_a_small_batch(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        statements: list[str] = []
        open_database = sqlite_store.open_database

        def traced_validation_open(path: Path, mode: database.OpenMode) -> sqlite3.Connection:
            connection = open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(sqlite_store, "open_database", traced_validation_open):
            state, contents = fixture.store.read_validation_snapshot()
        self.assertIsInstance(contents, VerifiedArtifactContents)
        self.assertGreater(len(state.artifact_references), 1)
        selected = [statement for statement in statements if "FROM artifact_blobs WHERE" in statement]
        self.assertEqual(1, len(selected), selected)
        self.assertIn("WHERE artifact_ref_id IN (", selected[0])

    def test_validation_uses_only_its_snapshot_across_a_disjoint_commit(self) -> None:
        fixture = self.accepted_package_fixture()
        original_snapshot = SQLiteWorkStore.read_validation_snapshot
        snapshot_reads = 0

        def observed_snapshot(
            store: SQLiteWorkStore,
        ) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure]:
            nonlocal snapshot_reads
            snapshot_reads += 1
            state = original_snapshot(store)
            connection = sqlite3.connect(fixture.work / "state.sqlite3")
            try:
                connection.execute("UPDATE project_meta SET revision = revision + 1")
                connection.commit()
            finally:
                connection.close()
            return state

        with patch.object(SQLiteWorkStore, "read_validation_snapshot", observed_snapshot):
            validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        self.assertEqual(1, snapshot_reads)

    def test_missing_live_payload_rejects_validate_and_export(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        artifact_id = self._accept(fixture, "live-integrity", b"verified")
        path = fixture.work / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DELETE FROM artifact_blobs WHERE artifact_ref_id = ?", (artifact_id,))
        for operation in ("validate", "export"):
            with self.subTest(operation=operation):
                code, output, error = self.run_cli(*fixture.common, operation, "--json")
                self.assertNotEqual(0, code)
                self.assertIn("no stored SQLite payload", output + error)
