import contextlib
import hashlib
import json
import shutil
import sqlite3
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifact_ownership
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.database import SCHEMA_VERSION, initialize_database
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    candidate_snapshots,
    dispatch_models,
    history_archives,
    stored_state,
    work_brief_models,
    work_brief_views,
    work_briefs,
)
from pinboard.application.artifact_publication import AcceptedArtifactPublication
from pinboard.application.artifacts import NewArtifact
from pinboard.application.project_export import ArtifactAvailability, ProjectExportV13
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes, write_revision
from tests.checkpoint_support import AcceptedPackageFixture
from tests.native_support import call_native_tool
from tests.sqlite_support import (
    _insert_artifacts,
    inspect_generated_view_facts,
    inspect_state,
)
from tests.support import SQLITE_NOW, JsonObject, JsonValue, complete_sqlite_state, initialize_store
from tests.test_close_and_completion_enforcement import SubmittedCandidateSupport
from tests.test_proposals import proposal
from tests.test_storage_migration import StorageMigrationTests
from tests.work_brief_support import work_a_brief


class HistoryArchiveTest(SubmittedCandidateSupport):
    def test_v8_migration_distinguishes_unbound_briefs_from_orphan_evidence(self) -> None:
        for suffix in ("review-package", "history-archive"):
            for kind in (work_models.ArtifactKind.BRIEF, work_models.ArtifactKind.EVIDENCE):
                with self.subTest(suffix=suffix, kind=kind):
                    fixture = self.checkpoint_fixture(local=True)
                    roots = resolve_durable_roots(fixture.project, fixture.work)
                    artifacts = ArtifactRepository(roots)
                    key = f"unbound-{suffix}"
                    if kind == work_models.ArtifactKind.BRIEF:
                        brief = replace_struct(fixture.brief, attempt_id=key, artifact_revision=1)
                        publication = work_briefs.publish_work_brief(fixture.store, artifacts, brief, SQLITE_NOW)
                        assert isinstance(publication, AcceptedArtifactPublication), publication
                        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
                    else:
                        reference = write_revision(roots, NewArtifact(kind, key, 1, ".txt", b"orphan evidence\n"))
                        accepted = fixture.store.accept_artifact_reference(reference, SQLITE_NOW, ownership=None)
                        assert not isinstance(accepted, DecisionFailure), accepted
                    before = inspect_state(fixture.store)
                    contents = {value.artifact_ref_id: artifacts.read(value) for value in before.artifact_references}
                    path = roots.database_path
                    StorageMigrationTests().downgrade_v8(path)
                    predecessor = path.read_bytes()
                    code, stdout, stderr = self.run_cli(*fixture.common, "migrate-schema", "--json")
                    preview = self.json_object(json.loads(stdout))
                    self.assertEqual(predecessor, path.read_bytes())
                    if kind == work_models.ArtifactKind.EVIDENCE:
                        self.assertEqual(11, code, stderr)
                        self.assertEqual("SCHEMA_MIGRATION_INVALID", preview["code"])
                        self.assertEqual([], preview["changed_surfaces"])
                        expected = (
                            "no authoritative acceptance receipt"
                            if suffix == "review-package"
                            else "no exact terminal attempt"
                        )
                        self.assertIn(expected, str(preview["message"]))
                        continue
                    self.assertEqual(0, code, preview)
                    self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(preview["plan_id"]))
                    for _step in range(SCHEMA_VERSION - 9):
                        next_step = self.run_json_cli(*fixture.common, "migrate-schema")
                        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(next_step["plan_id"]))
                    after = inspect_state(SQLiteWorkStore(path))
                    self.assertEqual(before.artifact_references, after.artifact_references)
                    self.assertEqual(
                        contents, {value.artifact_ref_id: artifacts.read(value) for value in after.artifact_references}
                    )
                    self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
                    self.run_json_cli(*fixture.common, "export")

    def test_v8_migration_preserves_unlinked_overlapping_membership(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        roots = resolve_durable_roots(fixture.project, fixture.work)
        artifacts = ArtifactRepository(roots)
        sibling_id = f"{fixture.brief.attempt_id}-sibling-1"
        original = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"{sibling_id}-unlinked",
                1,
                ".txt",
                b"Original evidence preceding the sibling brief.\n",
            ),
        )
        accepted = fixture.store.accept_artifact_reference(original, SQLITE_NOW, ownership=None)
        assert not isinstance(accepted, DecisionFailure)
        sibling = replace_struct(fixture.brief, attempt_id=sibling_id, artifact_revision=1)
        publication = work_briefs.publish_work_brief(fixture.store, artifacts, sibling, SQLITE_NOW)
        assert isinstance(publication, AcceptedArtifactPublication)
        before = inspect_state(fixture.store)
        contents = {value.artifact_ref_id: artifacts.read(value) for value in before.artifact_references}
        path = fixture.work / "state.sqlite3"
        StorageMigrationTests().downgrade_v8(path)
        for _step in range(SCHEMA_VERSION - 8):
            step = schema_procedure.preview_schema(path)
            assert isinstance(step, schema_procedure.PlannedSchema), step
            self.assertIsInstance(schema_procedure.apply_schema(path, step.plan_id), schema_procedure.AppliedSchema)
        after = inspect_state(SQLiteWorkStore(path))
        shared = next(
            value for value in after.artifact_references if value.artifact_ref_id == accepted.reference.artifact_ref_id
        )
        self.assertEqual(
            {fixture.brief.attempt_id, sibling_id},
            {
                str(value.attempt_id)
                for value in shared.owners
                if isinstance(value, artifact_identity.AttemptMembership)
                and value.role == artifact_identity.AttemptRole.SOURCE
            },
        )
        self.assertEqual(
            tuple(replace(value, owners=()) for value in before.artifact_references),
            tuple(replace(value, owners=()) for value in after.artifact_references),
        )
        self.assertEqual(
            contents, {value.artifact_ref_id: artifacts.read(value) for value in after.artifact_references}
        )

    def assert_selected_archive_reads_exclude_unrelated_ownership(self, fixture: AcceptedPackageFixture) -> None:
        state = inspect_state(fixture.store)
        attempt = state.lifecycle.attempts[0]
        arguments = ((attempt.item_id,), (attempt.attempt_id,), (), SQLITE_NOW)
        with patch.object(artifact_ownership, "decode_row", wraps=artifact_ownership.decode_row) as decoded:
            before = inspect_generated_view_facts(fixture.store, *arguments)
            before_reads = decoded.call_count
        first_id = max(value.artifact_ref_id for value in state.artifact_references) + 1
        unrelated = tuple(
            replace(
                state.artifact_references[0],
                artifact_ref_id=ArtifactRefId(first_id + index),
                key=f"unrelated-{index}",
                selector=f"artifacts/evidence/unrelated-{index}/1.txt",
                owners=(
                    artifact_identity.AttemptMembership(
                        AttemptId(f"other-{index}"), artifact_identity.AttemptRole.SOURCE
                    ),
                ),
            )
            for index in range(1000)
        )
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection:
            with connection:
                _insert_artifacts(
                    connection,
                    unrelated,
                    {owner.attempt_id: WorkItemId("work-c") for value in unrelated for owner in value.owners},
                )
            try:
                with patch.object(artifact_ownership, "decode_row", wraps=artifact_ownership.decode_row) as decoded:
                    after = inspect_generated_view_facts(SQLiteWorkStore(fixture.work / "state.sqlite3"), *arguments)
                    self.assertEqual(before_reads, decoded.call_count)
                self.assertEqual(before, after)
                plans = connection.execute(
                    "EXPLAIN QUERY PLAN SELECT artifact_ref_id FROM artifact_ownership WHERE attempt_id = ?",
                    (attempt.attempt_id,),
                ).fetchall()
                self.assertTrue(any("SEARCH" in str(row[3]) and "INDEX" in str(row[3]) for row in plans), plans)
                self.assertFalse(any("SCAN" in str(row[3]) for row in plans), plans)
            finally:
                with connection:
                    connection.execute("DELETE FROM artifact_ownership WHERE artifact_ref_id >= ?", (first_id,))
                    connection.execute("DELETE FROM artifact_refs WHERE artifact_ref_id >= ?", (first_id,))

    def completed_fixture(self) -> AcceptedPackageFixture:
        local_brief = self.local_brief

        def overlapping_brief(project: Path) -> work_brief_models.WorkBrief:
            brief = local_brief(project)
            return replace_struct(
                brief, checkpoint=replace_struct(brief.checkpoint, checkpoint_id="sibling-1-completion")
            )

        with patch.object(self, "local_brief", side_effect=overlapping_brief):
            fixture, candidate = self.review_fixture()
        fixture = self.terminalize_brief(fixture)
        self.record_commissioned_review(fixture, candidate, "archive-reviewer")
        state = inspect_state(fixture.store)
        checkpoint = next(
            value for value in state.transition_receipts if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        attempt_root = fixture.work / "attempts" / "work-a-1"
        payload: JsonObject = {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Complete this item with its reviewed outcome.",
            "candidate": candidate,
            "evidence": "The original accepted closure is complete.",
            "reviewer_task_id": "archive-reviewer",
            "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
            "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
            "packages": [
                {
                    "history_id": int(checkpoint.history_id),
                    "package_sha256": fixture.package_reference.content_sha256,
                    "disposition": "revalidated",
                    "evidence": "Current snapshot and historical relationship verified.",
                }
            ],
        }
        result = self.transition_result(fixture, self.project_action(fixture, "complete:work-a-1"), payload)
        self.assertEqual("committed", result["status"], result)
        return fixture

    def create_proposal(self, fixture: AcceptedPackageFixture, item_id: str, *, evidence: tuple[str, ...] = ()) -> None:
        sibling_proposal = self.json_object(json.loads(json.dumps(proposal())))
        selected_evidence: list[JsonValue] = [*evidence]
        sibling_proposal.update(
            proposal_id=item_id,
            evidence=selected_evidence,
            obligations=[
                {
                    "obligation_id": "next-decision",
                    "statement": "Preserve current sibling work.",
                    "deferral_policy": "forbidden",
                }
            ],
        )
        created = call_native_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "actor_task_id": "sibling-coordinator",
                "actor_host_id": "local",
                "proposal": sibling_proposal,
            },
        )
        self.assertEqual("committed", created["status"], created)

    def publish_sibling(self, fixture: AcceptedPackageFixture, artifacts: ArtifactRepository) -> None:
        sibling_item = "work-a-1-sibling"
        self.create_proposal(fixture, sibling_item)
        definition = fixture.store.read_item_definition(WorkItemId(sibling_item)).definition
        assert definition is not None
        brief = work_a_brief(fixture.project)
        checkpoint = brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authorization = work_brief_models.AcceptedScopeAuthorization(sibling_item, definition.revision)
        sibling = replace_struct(
            brief,
            attempt_id=f"{sibling_item}-1",
            item_id=sibling_item,
            accepted_scope=work_brief_models.AcceptedScope(definition.revision, definition.digest),
            checkpoint=replace_struct(
                checkpoint,
                contracts=tuple(
                    replace_struct(value, authorization_basis=authorization) for value in checkpoint.contracts
                ),
                verification=tuple(
                    replace_struct(value, authorization_basis=authorization) for value in checkpoint.verification
                ),
            ),
        )
        published_brief = work_briefs.publish_work_brief(fixture.store, artifacts, sibling, SQLITE_NOW)
        self.assertIsInstance(published_brief, AcceptedArtifactPublication, published_brief)
        prompt = dispatch_models.publish_agent_prompt(
            fixture.store,
            artifacts,
            item_id=WorkItemId(sibling.item_id),
            subject=dispatch_models.WorkerPromptSubject(sibling.attempt_id),
            prompt="Perform this independent sibling task.",
            accepted_at=SQLITE_NOW,
        )
        self.assertIsInstance(prompt, dispatch_models.PublishedAgentPrompt, prompt)
        for kind, suffix in (
            (work_models.ArtifactKind.RESULT, "terminal-result"),
            (work_models.ArtifactKind.EVIDENCE, "terminal-review"),
        ):
            sibling_artifact = artifacts.prepare(
                NewArtifact(kind, f"{sibling.attempt_id}-{suffix}", 1, ".md", b"Sibling evidence.\n")
            )
            self.assertNotIsInstance(
                fixture.store.accept_artifact_reference(
                    sibling_artifact,
                    SQLITE_NOW,
                    ownership=artifact_identity.source_artifact_owner(
                        WorkItemId(sibling.item_id), AttemptId(sibling.attempt_id)
                    ),
                ),
                DecisionFailure,
            )

    def assert_purged_citations(
        self, fixture: AcceptedPackageFixture, references: tuple[stored_state.ArtifactReference, ...]
    ) -> None:
        selectors = tuple(reference.selector for reference in references)
        self.create_proposal(fixture, "live-history-citations", evidence=selectors)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        portable = msgspec.json.decode(
            msgspec.json.encode(self.run_json_cli(*fixture.common, "export")), type=ProjectExportV13
        )
        self.assertEqual(((), ()), (portable.checkpoint_packages, portable.completion_packages))
        proposal = next(row for row in portable.proposals if row.proposal_id == "live-history-citations")
        self.assertEqual(selectors, proposal.evidence)
        exported = {row.artifact_ref_id: row for row in portable.artifact_references}
        body_ids = {row.artifact_ref_id for row in portable.artifact_contents}
        for reference in references:
            with self.subTest(selector=reference.selector):
                row = exported[reference.artifact_ref_id]
                self.assertEqual(
                    (reference.selector, reference.content_sha256, reference.size_bytes, ArtifactAvailability.PURGED),
                    (row.selector, row.content_sha256, row.size_bytes, row.availability),
                )
                self.assertNotIn(reference.artifact_ref_id, body_ids)
                read = fixture.call_advertised_tool(
                    mcp_server.EVIDENCE_READ_TOOL,
                    {
                        "request": {
                            "operation": "artifact-start",
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "source": {
                                "kind": "artifact",
                                "artifact_ref_id": reference.artifact_ref_id,
                                "selector": reference.selector,
                                "sha256": reference.content_sha256,
                                "size_bytes": reference.size_bytes,
                            },
                            "max_batch_bytes": 8000,
                        }
                    },
                )
                self.assertEqual("ARTIFACT_PURGED", read["code"], read)

    def test_completed_attempt_keeps_package_and_brief_citations_after_purge(self) -> None:
        fixture = self.completed_fixture()
        state = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        attempt = state.lifecycle.attempts[0]
        self.assertEqual(work_models.AttemptState.DONE, attempt.state)
        receipt = state.transition_receipts[-1]
        self.assertEqual("completion-acceptance/v2", receipt.outcome_schema)
        refs = {ref.artifact_ref_id: ref for ref in state.artifact_references}
        assert receipt.artifact_ref_id is not None
        self.assert_purged_citations(
            fixture, (fixture.package_reference, refs[receipt.artifact_ref_id], refs[attempt.brief_artifact_ref_id])
        )

    def test_cancelled_attempt_keeps_checkpoint_receipt_and_citation_after_purge(self) -> None:
        fixture = self.accepted_package_fixture(local=True, candidate_form="current-head")
        before = inspect_state(fixture.store)
        checkpoint = next(row for row in before.transition_receipts if row.outcome_schema == "checkpoint-acceptance/v2")
        self.assertEqual(checkpoint.artifact_ref_id, fixture.package_reference.artifact_ref_id)
        self.assertTrue(read_artifact_bytes(fixture.work, fixture.package_reference.selector))
        request = self.roots(fixture) | {"item_id": fixture.brief.item_id}
        preview = fixture.call_advertised_tool(mcp_server.CANCEL_TOOL, {"request": request | {"operation": "preview"}})
        cancelled = fixture.call_advertised_tool(
            mcp_server.CANCEL_TOOL,
            {
                "request": request
                | {
                    "operation": "confirm",
                    "binding": preview["binding"],
                    "human_confirmation": "Cancel the remaining work and preserve its accepted history.",
                    "actor_task_id": "archive-coordinator",
                    "actor_host_id": "local",
                },
            },
        )
        self.assertEqual("committed", cancelled["status"], cancelled)
        after = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        self.assertIn(checkpoint, after.transition_receipts)
        self.assertEqual(decision_models.ActionKind.CANCEL, after.transition_receipts[-1].action_kind)
        self.assert_purged_citations(fixture, (fixture.package_reference,))

    def test_closed_attempt_revoke_preserves_the_original_closure_and_views(self) -> None:
        fixture = self.completed_fixture()
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        view_root = fixture.work / "views"
        views = {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()}
        before = inspect_state(fixture.store)
        subject = {**self.roots(fixture), "attempt_id": fixture.brief.attempt_id}
        authority = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_AUTHORITY_TOOL, {"request": {**subject, "operation": "status"}}
        )
        self.assertEqual("present", authority["status"], authority)
        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            result = fixture.call_advertised_tool(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                {
                    "request": {
                        **subject,
                        "operation": "revoke",
                        "lease_id": authority["lease_id"],
                        "generation": authority["generation"],
                        "actor_task_id": "archive-owner",
                        "actor_host_id": "local",
                    }
                },
            )
            self.assertEqual("ACTION_NOT_AVAILABLE", result.get("code"), result)
            map_reads.assert_not_called()
        self.assertEqual("rejected", result["status"])
        self.assertEqual("do-not-retry", result["retry"])
        self.assertEqual("unchanged", result["effect"])
        self.assertEqual([], result["changed_surfaces"])
        self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
        self.assertEqual(views, {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()})
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(views, {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()})

    def test_closed_history_survives_sibling_and_same_name_proposal_publication(self) -> None:
        fixture = self.completed_fixture()
        original = inspect_state(fixture.store)
        attempt = original.lifecycle.attempts[0]
        facts = history_archives.select_archive_facts(
            attempt, original.artifact_references, original.transition_receipts, original.lifecycle.definition_revisions
        )
        path = fixture.work / "views" / "attempts" / "work-a-1.md"
        view = path.read_bytes()
        self.assertIn(b"## Acceptance receipts", view)
        self.assert_selected_archive_reads_exclude_unrelated_ownership(fixture)
        artifacts = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        self.publish_sibling(fixture, artifacts)
        self.create_proposal(fixture, str(attempt.attempt_id))
        prepared = call_native_tool(
            mcp_server.PREPARATION_AUTHORITY_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "start",
                    "item_id": attempt.attempt_id,
                    "task_id": "same-name-preparer",
                    "host_id": "local",
                    "ttl_seconds": 300,
                }
            },
        )
        self.assertEqual("committed", prepared["status"], prepared)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(view, path.read_bytes())
        reloaded = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        selected = history_archives.select_archive_facts(
            attempt, reloaded.artifact_references, reloaded.transition_receipts, reloaded.lifecycle.definition_revisions
        )
        self.assertEqual(facts, selected)
        self.assertIn("attempt-authority/v1", {value.input_schema for value in selected.transition_receipts})
        self.assertIn("submit-review", {value.action_kind.value for value in selected.transition_receipts})
        self.assert_purged_citations(fixture, (fixture.package_reference,))

    def test_released_archive_checks_original_sources_and_current_snapshot_bindings(self) -> None:
        corpus = Path(__file__).parent / "fixtures" / "predecessor_corpus"
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ".pinboard"
        shutil.copytree(corpus / "sqlite_v18_board", work)
        shutil.copytree(corpus / "sqlite_v19_board", work, dirs_exist_ok=True)
        database = work / "state.sqlite3"
        for predecessor in range(19, 22):
            preview = schema_procedure.preview_schema(database)
            assert isinstance(preview, schema_procedure.PlannedSchema), preview
            applied = schema_procedure.apply_schema(database, preview.plan_id)
            assert isinstance(applied, schema_procedure.AppliedSchema), applied
            self.assertEqual(predecessor + 1, applied.resulting_version)
        with contextlib.closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            released = sqlite_state.read_compatibility_state(connection)

        source_bytes = {ref.artifact_ref_id: (work / ref.selector).read_bytes() for ref in released.artifact_references}
        archives = history_archives.verify_archives(released, source_bytes, frozenset())
        assert not isinstance(archives, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure))
        (archive,) = archives.values()
        self.assertEqual(archive.attempt_id, released.lifecycle.attempts[0].attempt_id)
        candidate_snapshots.validate_candidate_snapshot_history(released, source_bytes, archives, frozenset())

        submission = next(
            row for row in released.transition_receipts if row.action_kind == decision_models.ActionKind.SUBMIT_REVIEW
        )
        altered_receipt = replace(submission, committed_at=submission.committed_at + timedelta(seconds=1))
        invalid = replace(
            released,
            transition_receipts=tuple(
                altered_receipt if row.history_id == submission.history_id else row
                for row in released.transition_receipts
            ),
        )
        self.assertIsInstance(
            history_archives.verify_archives(invalid, source_bytes, frozenset()),
            work_brief_models.ReviewEvidenceFailure,
        )
        with self.assertRaisesRegex(ValueError, "does not match its attempt and receipt"):
            candidate_snapshots.validate_candidate_snapshot_history(invalid, source_bytes, archives, frozenset())

    def test_predecessor_archives(self) -> None:
        fixtures = Path(__file__).parent / "fixtures/history_archive_v1"
        for version in (2, 3, 4):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                project = Path(directory).resolve()
                roots = resolve_durable_roots(project)
                initialize_database(roots, SQLITE_NOW)
                state = complete_sqlite_state()
                attempt = replace(
                    state.lifecycle.attempts[0],
                    state=work_models.AttemptState.DONE,
                    candidate_revision="a" * 40,
                    candidate_recorded_at=SQLITE_NOW,
                )
                receipt = replace(state.transition_receipts[0], artifact_ref_id=None)
                references: list[stored_state.ArtifactReference] = []
                originals: list[bytes] = []
                for index, (name, kind, key, role) in enumerate(
                    (
                        ("brief", work_models.ArtifactKind.BRIEF, "work-a-1", artifact_identity.AttemptRole.SOURCE),
                        (
                            "archive",
                            work_models.ArtifactKind.EVIDENCE,
                            "work-a-1-history-archive",
                            artifact_identity.AttemptRole.ARCHIVE,
                        ),
                    )
                ):
                    data = (fixtures / f"{name}-v{version}.json").read_bytes()
                    originals.append(data)
                    published = write_revision(roots, NewArtifact(kind, key, 1, ".json", data))
                    references.append(
                        replace(
                            state.artifact_references[index],
                            key=key,
                            kind=kind,
                            selector=published.selector,
                            content_sha256=published.content_sha256,
                            size_bytes=len(data),
                            owners=(artifact_identity.AttemptMembership(attempt.attempt_id, role),),
                        )
                    )
                initialize_store(
                    SQLiteWorkStore(roots.database_path),
                    replace(
                        state,
                        lifecycle=replace(
                            state.lifecycle,
                            attempts=(attempt,),
                            work_items=tuple(
                                replace(item, state=stored_state.StoredWorkItemState.READY)
                                if item.item_id == attempt.item_id
                                else item
                                for item in state.lifecycle.work_items
                            ),
                        ),
                        authority=stored_state.AuthorityRecords((), (), (), (), (), ()),
                        transition_receipts=(receipt,),
                        artifact_references=tuple(references),
                    ),
                )
                common = ("--project-root", str(project), "--work-root", str(roots.work_root))
                brief = work_briefs.decode_canonical_historical_work_brief(originals[0])
                assert not isinstance(brief, work_brief_models.WorkBriefFailure)
                self.assertIn(
                    b"Historical non-goals (provenance unknown)",
                    work_brief_views.render_historical_work_brief_markdown(brief),
                )
                with patch.object(work_brief_views, "brief_limits", return_value="New display heading"):
                    self.assertIn(b"New display heading", work_brief_views.render_historical_work_brief_markdown(brief))
                    valid = self.run_cli(*common, "validate", "--json")
                    exported = self.run_cli(*common, "export", "--json")
                self.assertEqual((0, 0), (valid[0], exported[0]), (valid, exported[1][:500], exported[2]))
                self.assertTrue(json.loads(valid[1])["valid"])
                package = msgspec.json.decode(exported[1], type=ProjectExportV13)
                self.assertEqual(originals, [row.content.encode() for row in package.artifact_contents])
                self.assertEqual(originals, [read_artifact_bytes(roots.work_root, ref.selector) for ref in references])

                facts = history_archives.select_archive_facts(
                    attempt, tuple(references), (receipt,), state.lifecycle.definition_revisions
                )
                sources = {references[0].artifact_ref_id: originals[0]}
                altered = originals[1].replace(b"## Non-goals", b"## Different heading")
                self.assertNotEqual(altered, originals[1])
                rebound = replace(
                    references[1], size_bytes=len(altered), content_sha256=hashlib.sha256(altered).hexdigest()
                )
                self.assertIsInstance(
                    history_archives.verify_archive(rebound, altered, facts, sources),
                    work_brief_models.ReviewEvidenceFailure,
                )
                for changed in (
                    replace(facts, attempt=replace(attempt, provenance="different")),
                    replace(
                        facts,
                        transition_receipts=(
                            replace(receipt, input_payload=work_models.CanonicalJson(b'{"changed":true}')),
                        ),
                    ),
                    replace(facts, definition_revisions=(replace(facts.definition_revisions[0], digest="a" * 64),)),
                ):
                    self.assertIsInstance(
                        history_archives.verify_archive(references[1], originals[1], changed, sources),
                        work_brief_models.ReviewEvidenceFailure,
                    )
                self.assertIsInstance(
                    history_archives.verify_archive(
                        references[1], originals[1], facts, {references[0].artifact_ref_id: originals[0] + b" "}
                    ),
                    work_brief_models.ReviewEvidenceFailure,
                )
