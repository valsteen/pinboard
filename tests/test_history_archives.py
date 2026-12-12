import contextlib
import hashlib
import json
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifact_ownership
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite.database import initialize_database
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
from pinboard.application.project_export import ProjectExport
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import write_revision
from tests.checkpoint_support import AcceptedPackageFixture
from tests.native_support import call_native_tool
from tests.sqlite_support import _insert_artifacts
from tests.support import SQLITE_NOW, JsonObject, complete_sqlite_state, initialize_store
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
                        accepted = fixture.store.accept_artifact_reference(
                            fixture.work, reference, SQLITE_NOW, ownership=None
                        )
                        assert not isinstance(accepted, DecisionFailure), accepted
                    before = fixture.store.validated_snapshot()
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
                    for _step in range(9):
                        next_step = self.run_json_cli(*fixture.common, "migrate-schema")
                        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(next_step["plan_id"]))
                    after = SQLiteWorkStore(path).validated_snapshot()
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
        accepted = fixture.store.accept_artifact_reference(fixture.work, original, SQLITE_NOW, ownership=None)
        assert not isinstance(accepted, DecisionFailure)
        sibling = replace_struct(fixture.brief, attempt_id=sibling_id, artifact_revision=1)
        publication = work_briefs.publish_work_brief(fixture.store, artifacts, sibling, SQLITE_NOW)
        assert isinstance(publication, AcceptedArtifactPublication)
        before = fixture.store.validated_snapshot()
        contents = {value.artifact_ref_id: artifacts.read(value) for value in before.artifact_references}
        path = fixture.work / "state.sqlite3"
        StorageMigrationTests().downgrade_v8(path)
        preview = schema_procedure.preview_schema(path)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        applied = schema_procedure.apply_schema(path, preview.plan_id)
        self.assertIsInstance(applied, schema_procedure.AppliedSchema, applied)
        dependencies = schema_procedure.preview_schema(path)
        assert isinstance(dependencies, schema_procedure.PlannedSchema), dependencies
        self.assertIsInstance(schema_procedure.apply_schema(path, dependencies.plan_id), schema_procedure.AppliedSchema)
        decisions = schema_procedure.preview_schema(path)
        assert isinstance(decisions, schema_procedure.PlannedSchema), decisions
        self.assertIsInstance(schema_procedure.apply_schema(path, decisions.plan_id), schema_procedure.AppliedSchema)
        membership = schema_procedure.preview_schema(path)
        assert isinstance(membership, schema_procedure.PlannedSchema), membership
        self.assertIsInstance(schema_procedure.apply_schema(path, membership.plan_id), schema_procedure.AppliedSchema)
        unblockers = schema_procedure.preview_schema(path)
        assert isinstance(unblockers, schema_procedure.PlannedSchema), unblockers
        self.assertIsInstance(schema_procedure.apply_schema(path, unblockers.plan_id), schema_procedure.AppliedSchema)
        amendments = schema_procedure.preview_schema(path)
        assert isinstance(amendments, schema_procedure.PlannedSchema), amendments
        self.assertIsInstance(schema_procedure.apply_schema(path, amendments.plan_id), schema_procedure.AppliedSchema)
        holds = schema_procedure.preview_schema(path)
        assert isinstance(holds, schema_procedure.PlannedSchema), holds
        self.assertIsInstance(schema_procedure.apply_schema(path, holds.plan_id), schema_procedure.AppliedSchema)
        lifetime = schema_procedure.preview_schema(path)
        assert isinstance(lifetime, schema_procedure.PlannedSchema), lifetime
        self.assertIsInstance(schema_procedure.apply_schema(path, lifetime.plan_id), schema_procedure.AppliedSchema)
        behavioral = schema_procedure.preview_schema(path)
        assert isinstance(behavioral, schema_procedure.PlannedSchema), behavioral
        self.assertIsInstance(schema_procedure.apply_schema(path, behavioral.plan_id), schema_procedure.AppliedSchema)
        progression = schema_procedure.preview_schema(path)
        assert isinstance(progression, schema_procedure.PlannedSchema)
        self.assertIsInstance(schema_procedure.apply_schema(path, progression.plan_id), schema_procedure.AppliedSchema)
        after = SQLiteWorkStore(path).validated_snapshot()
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
        state = fixture.store.validated_snapshot()
        attempt = state.lifecycle.attempts[0]
        arguments = ((attempt.item_id,), (attempt.attempt_id,), (), SQLITE_NOW)
        with patch.object(artifact_ownership, "decode_row", wraps=artifact_ownership.decode_row) as decoded:
            before = fixture.store.read_generated_view_facts(*arguments)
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
                _insert_artifacts(connection, unrelated)
            try:
                with patch.object(artifact_ownership, "decode_row", wraps=artifact_ownership.decode_row) as decoded:
                    after = SQLiteWorkStore(fixture.work / "state.sqlite3").read_generated_view_facts(*arguments)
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
        state = fixture.store.validated_snapshot()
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

    def create_proposal(self, fixture: AcceptedPackageFixture, item_id: str) -> None:
        sibling_proposal = self.json_object(json.loads(json.dumps(proposal())))
        sibling_proposal.update(
            proposal_id=item_id,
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
            subject=dispatch_models.WorkerPromptSubject(sibling.attempt_id),
            prompt="Perform this independent sibling task.",
            accepted_at=SQLITE_NOW,
        )
        self.assertIsInstance(prompt, dispatch_models.PublishedAgentPrompt, prompt)
        for kind, suffix in (
            (work_models.ArtifactKind.RESULT, "terminal-result"),
            (work_models.ArtifactKind.EVIDENCE, "terminal-review"),
        ):
            roots = resolve_durable_roots(fixture.project, fixture.work)
            sibling_artifact = write_revision(
                roots, NewArtifact(kind, f"{sibling.attempt_id}-{suffix}", 1, ".md", b"Sibling evidence.\n")
            )
            self.assertNotIsInstance(
                fixture.store.accept_artifact_reference(
                    fixture.work,
                    sibling_artifact,
                    SQLITE_NOW,
                    ownership=artifact_identity.AttemptMembership(
                        AttemptId(sibling.attempt_id), artifact_identity.AttemptRole.SOURCE
                    ),
                ),
                DecisionFailure,
            )

    def assert_archive_readable(
        self, fixture: AcceptedPackageFixture, archive: history_archives.HistoryArchive
    ) -> None:
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual(0, self.run_cli(*fixture.common, "export", "--json")[0])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(
            work_brief_views.render_archive(archive), (fixture.work / "views/attempts/work-a-1.md").read_bytes()
        )

    def assert_same_name_work_preserves_archive(
        self,
        fixture: AcceptedPackageFixture,
        archive: history_archives.HistoryArchive,
        facts: stored_state.ArchiveHistoryFacts,
    ) -> None:
        self.create_proposal(fixture, archive.attempt_id)
        self.assert_archive_readable(fixture, archive)
        prepared = call_native_tool(
            mcp_server.PREPARATION_AUTHORITY_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "start",
                    "item_id": archive.attempt_id,
                    "task_id": "same-name-preparer",
                    "host_id": "local",
                    "ttl_seconds": 300,
                }
            },
        )
        self.assertEqual("committed", prepared["status"], prepared)
        self.assert_archive_readable(fixture, archive)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        selected = history_archives.select_archive_facts(
            facts.attempt,
            reloaded.artifact_references,
            reloaded.transition_receipts,
            reloaded.lifecycle.definition_revisions,
        )
        self.assertEqual(facts.transition_receipts, selected.transition_receipts)
        self.assertIn("attempt-authority/v1", {value.input_schema for value in selected.transition_receipts})
        self.assertIn("submit-review", {value.action_kind.value for value in selected.transition_receipts})

    def test_retired_snapshot_requires_verified_terminal_closure_and_remains_exact_exported_bytes(self) -> None:
        fixture = self.completed_fixture()
        state = fixture.store.validated_snapshot()
        receipt = next(
            value
            for value in state.transition_receipts
            if value.action_kind == decision_models.ActionKind.SUBMIT_REVIEW
        )
        reference = next(
            value for value in state.artifact_references if value.artifact_ref_id == receipt.artifact_ref_id
        )
        payload = json.loads((fixture.work / reference.selector).read_bytes())
        payload["schema"] = "pinboard-candidate-snapshot/v1"
        payload["candidate_kind"] = "working-tree"
        diff = msgspec.json.decode(msgspec.json.encode(payload["diff"]), type=bytes)
        payload["candidate"] = "working-tree-sha256:" + hashlib.sha256(diff).hexdigest()
        encoded = msgspec.json.encode(payload, order="sorted")
        self.replace_artifact_bytes(fixture, reference, encoded)
        receipt_input = json.loads(bytes(receipt.input_payload))
        receipt_input["candidate"] = payload["candidate"]
        outcome = json.loads(bytes(receipt.outcome_payload))
        outcome["candidate"] = payload["candidate"]
        with sqlite3.connect(fixture.work / "state.sqlite3") as connection:
            connection.execute(
                "UPDATE transition_history SET input_schema = ?, input_json = ?, outcome_json = ? WHERE history_id = ?",
                (
                    "pinboard-candidate-snapshot/v1",
                    msgspec.json.encode(receipt_input, order="sorted").decode(),
                    msgspec.json.encode(outcome, order="sorted").decode(),
                    int(receipt.history_id),
                ),
            )
        original = fixture.store.validated_snapshot()
        self.assertEqual(10, self.run_cli(*fixture.common, "validate", "--json")[0])
        self.assertNotEqual(0, self.run_cli(*fixture.common, "export", "--json")[0])
        facts = history_archives.select_archive_facts(
            original.lifecycle.attempts[0],
            original.artifact_references,
            original.transition_receipts,
            original.lifecycle.definition_revisions,
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        artifacts = ArtifactRepository(roots)
        source_bytes = {value.artifact_ref_id: artifacts.read(value) for value in facts.artifact_references}
        archive = history_archives.derive_archive(facts, source_bytes, ())
        assert isinstance(archive, history_archives.HistoryArchive)
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                history_archives.archive_key(archive.attempt_id),
                1,
                ".json",
                history_archives.canonical_archive_bytes(archive),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            fixture.work,
            published,
            SQLITE_NOW,
            ownership=artifact_identity.AttemptMembership(
                AttemptId(archive.attempt_id), artifact_identity.AttemptRole.ARCHIVE
            ),
        )
        assert not isinstance(accepted, DecisionFailure)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        all_bytes = {value.artifact_ref_id: artifacts.read(value) for value in fresh.artifact_references}
        verified = history_archives.verify_archives(fresh, all_bytes)
        assert not isinstance(verified, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure))
        candidate_snapshots.validate_candidate_snapshot_history(fresh, all_bytes, verified)
        self.assert_archive_readable(fixture, archive)
        self.assertEqual(
            encoded,
            artifacts.read(
                next(value for value in fresh.artifact_references if value.artifact_ref_id == reference.artifact_ref_id)
            ),
        )
        self.assertEqual(original.transition_receipts, fresh.transition_receipts)
        self.assertEqual(original.lifecycle.attempts, fresh.lifecycle.attempts)
        self.assertEqual(original.lifecycle.work_items, fresh.lifecycle.work_items)
        self.assertEqual(original.lifecycle.definition_revisions, fresh.lifecycle.definition_revisions)
        with self.assertRaises(msgspec.DecodeError):
            candidate_snapshots.decode_candidate_snapshot(encoded)
        for changed in (
            replace_struct(
                archive,
                sources=tuple(
                    value for value in archive.sources if value.artifact_ref_id != int(reference.artifact_ref_id)
                ),
            ),
            replace_struct(
                archive,
                receipts=tuple(value for value in archive.receipts if value.history_id != int(receipt.history_id)),
            ),
        ):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "exact verified terminal archive"):
                candidate_snapshots.validate_candidate_snapshot_history(
                    fresh, all_bytes, {facts.attempt.attempt_id: changed}
                )
        nonterminal = replace(
            fresh,
            lifecycle=replace(
                fresh.lifecycle, attempts=(replace(fresh.lifecycle.attempts[0], state=work_models.AttemptState.ACTIVE),)
            ),
        )
        with self.assertRaisesRegex(ValueError, "exact verified terminal archive"):
            candidate_snapshots.validate_candidate_snapshot_history(nonterminal, all_bytes, verified)

    def accept_archive(
        self, fixture: AcceptedPackageFixture, facts: stored_state.ArchiveHistoryFacts
    ) -> tuple[history_archives.HistoryArchive, stored_state.ArtifactReference]:
        roots = resolve_durable_roots(fixture.project, fixture.work)
        artifacts = ArtifactRepository(roots)
        source_bytes = {value.artifact_ref_id: artifacts.read(value) for value in facts.artifact_references}
        archive = history_archives.derive_archive(facts, source_bytes, ())
        assert isinstance(archive, history_archives.HistoryArchive)
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                history_archives.archive_key(archive.attempt_id),
                1,
                ".json",
                history_archives.canonical_archive_bytes(archive),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            fixture.work,
            published,
            SQLITE_NOW,
            ownership=artifact_identity.AttemptMembership(
                AttemptId(archive.attempt_id), artifact_identity.AttemptRole.ARCHIVE
            ),
        )
        assert not isinstance(accepted, DecisionFailure)
        return archive, accepted.reference

    def test_archived_attempt_revoke_preserves_the_original_closure_and_views(self) -> None:
        fixture = self.completed_fixture()
        completed = fixture.store.validated_snapshot()
        facts = history_archives.select_archive_facts(
            completed.lifecycle.attempts[0],
            completed.artifact_references,
            completed.transition_receipts,
            completed.lifecycle.definition_revisions,
        )
        archive, reference = self.accept_archive(fixture, facts)
        self.assert_archive_readable(fixture, archive)
        archive_path = fixture.work / reference.selector
        certificate = archive_path.read_bytes()
        view_root = fixture.work / "views"
        views = {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()}
        before = fixture.store.validated_snapshot()
        subject = {**self.roots(fixture), "attempt_id": archive.attempt_id}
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
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        self.assertEqual(certificate, archive_path.read_bytes())
        self.assertEqual(views, {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()})
        self.assert_archive_readable(fixture, archive)
        self.assertEqual(certificate, archive_path.read_bytes())
        self.assertEqual(views, {path: path.read_bytes() for path in view_root.rglob("*") if path.is_file()})

    def test_archive_membership_preserves_independent_current_snapshot_validation(self) -> None:
        fixture = self.completed_fixture()
        state = fixture.store.validated_snapshot()
        facts = history_archives.select_archive_facts(
            state.lifecycle.attempts[0],
            state.artifact_references,
            state.transition_receipts,
            state.lifecycle.definition_revisions,
        )
        archive, _reference = self.accept_archive(fixture, facts)
        self.assert_archive_readable(fixture, archive)
        artifacts = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        snapshot_reference = next(value for value in facts.artifact_references if "-candidate-snapshot-" in value.key)
        snapshot_payload = json.loads(artifacts.read(snapshot_reference))
        snapshot_payload["recorded_at"] = "2000-01-01T00:00:00+00:00"
        self.replace_artifact_bytes(fixture, snapshot_reference, msgspec.json.encode(snapshot_payload, order="sorted"))
        code, stdout, stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(10, code, stderr)
        mixed = self.json_object(json.loads(stdout))
        diagnostics = self.json_array(mixed["diagnostics"])
        self.assertIn("CANDIDATE_SNAPSHOT_INVALID", [self.json_object(value)["code"] for value in diagnostics])
        self.assertNotEqual(0, self.run_cli(*fixture.common, "export", "--json")[0])

    def test_archive_preserves_exact_history_through_sibling_and_same_name_proposal_publication(self) -> None:  # noqa: PLR0915 - one complete archive preservation journey
        fixture = self.completed_fixture()
        original = fixture.store.validated_snapshot()
        attempt = original.lifecycle.attempts[0]
        facts = history_archives.select_archive_facts(
            attempt, original.artifact_references, original.transition_receipts, original.lifecycle.definition_revisions
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        artifacts = ArtifactRepository(roots)
        source_bytes = {value.artifact_ref_id: artifacts.read(value) for value in facts.artifact_references}
        archive = history_archives.derive_archive(facts, source_bytes, ())
        assert isinstance(archive, history_archives.HistoryArchive)
        self.assertIsInstance(archive.checkpoints[0].candidate, history_archives.CompleteCandidate)
        self.assertEqual((archive.checkpoints[0].history_id,), archive.completions[0].checkpoint_history_ids)
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                history_archives.archive_key(archive.attempt_id),
                1,
                ".json",
                history_archives.canonical_archive_bytes(archive),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            fixture.work,
            published,
            SQLITE_NOW,
            ownership=artifact_identity.AttemptMembership(
                AttemptId(archive.attempt_id), artifact_identity.AttemptRole.ARCHIVE
            ),
        )
        assert not isinstance(accepted, DecisionFailure)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(original.lifecycle.work_items, fresh.lifecycle.work_items)
        self.assertEqual(original.lifecycle.attempts, fresh.lifecycle.attempts)
        self.assertEqual(original.lifecycle.definition_revisions, fresh.lifecycle.definition_revisions)
        self.assertEqual(original.transition_receipts, fresh.transition_receipts)
        self.assertEqual(original.artifact_references, fresh.artifact_references[:-1])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        code, exported, errors = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, code, errors)
        portable = msgspec.json.decode(exported, type=ProjectExport)
        self.assertEqual(1, len(portable.checkpoint_packages))
        self.assertEqual(1, len(portable.completion_packages))
        self.assertEqual(
            work_brief_views.render_archive(archive), (fixture.work / "views/attempts/work-a-1.md").read_bytes()
        )
        self.assertEqual(
            source_bytes, {value.artifact_ref_id: artifacts.read(value) for value in facts.artifact_references}
        )
        self.assert_selected_archive_reads_exclude_unrelated_ownership(fixture)
        self.publish_sibling(fixture, artifacts)
        self.assert_archive_readable(fixture, archive)
        self.assert_same_name_work_preserves_archive(fixture, archive, facts)
        with patch(
            "pinboard.application.work_briefs.validate_executable_work_brief",
            side_effect=AssertionError("archive selected execution"),
        ):
            self.assertIsInstance(
                history_archives.derive_archive(
                    replace(facts, attempt=replace(attempt, state=work_models.AttemptState.ACTIVE)), source_bytes, ()
                ),
                work_brief_models.ReviewEvidenceFailure,
            )
        for changed in (
            replace_struct(archive, attempt_sha256="0" * 64),
            replace_struct(
                archive,
                briefs=(replace_struct(archive.briefs[0], markdown="Invented accepted meaning"), *archive.briefs[1:]),
            ),
        ):
            with self.subTest(changed=changed.attempt_sha256):
                encoded = history_archives.canonical_archive_bytes(changed)
                reference = replace(
                    accepted.reference, content_sha256=hashlib.sha256(encoded).hexdigest(), size_bytes=len(encoded)
                )
                self.assertIsInstance(
                    history_archives.verify_archive(reference, encoded, facts, source_bytes),
                    work_brief_models.ReviewEvidenceFailure,
                )
        for wrong_reference in (
            replace(accepted.reference, kind=work_models.ArtifactKind.RESULT),
            replace(accepted.reference, selector="artifacts/evidence/wrong/1.json"),
        ):
            self.assertIsInstance(
                history_archives.verify_archive(
                    wrong_reference, artifacts.read(accepted.reference), facts, source_bytes
                ),
                work_brief_models.ReviewEvidenceFailure,
            )
        missing = dict(source_bytes)
        del missing[facts.artifact_references[0].artifact_ref_id]
        self.assertIsInstance(
            history_archives.verify_archive(accepted.reference, artifacts.read(accepted.reference), facts, missing),
            work_brief_models.ReviewEvidenceFailure,
        )
        payload = json.loads(history_archives.canonical_archive_bytes(archive))
        for malformed in (
            payload | {"unknown": True},
            payload | {"sources": [payload["sources"][0], payload["sources"][0]]},
        ):
            self.assertIsInstance(
                history_archives.decode_archive(msgspec.json.encode(malformed, order="sorted") + b"\n"),
                work_brief_models.ReviewEvidenceFailure,
            )
        self.assertIsInstance(history_archives.decode_archive(b"{}"), work_brief_models.ReviewEvidenceFailure)
        self.assertIsInstance(
            history_archives.decode_archive(history_archives.canonical_archive_bytes(archive).rstrip()),
            work_brief_models.ReviewEvidenceFailure,
        )
        self.replace_artifact_bytes(
            fixture,
            accepted.reference,
            history_archives.canonical_archive_bytes(replace_struct(archive, attempt_sha256="0" * 64)),
        )
        self.assertEqual(10, self.run_cli(*fixture.common, "validate", "--json")[0])
        self.assertNotEqual(0, self.run_cli(*fixture.common, "export", "--json")[0])
        self.assertNotEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])

    def test_retired_checkpoint_uses_captured_facts_and_rejects_broken_bindings(self) -> None:
        for schema, label in (
            ("pinboard-checkpoint-review-package/v1", "working-tree"),
            ("pinboard-checkpoint-review-package/v2", "working-tree"),
            ("pinboard-checkpoint-review-package/v2", "commit"),
        ):
            with self.subTest(schema=schema, label=label):
                fixture = self.completed_fixture()
                state = fixture.store.validated_snapshot()
                facts = history_archives.select_archive_facts(
                    state.lifecycle.attempts[0],
                    state.artifact_references,
                    state.transition_receipts,
                    state.lifecycle.definition_revisions,
                )
                artifacts = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
                source_bytes = {value.artifact_ref_id: artifacts.read(value) for value in facts.artifact_references}
                archive = history_archives.derive_archive(facts, source_bytes, ())
                assert isinstance(archive, history_archives.HistoryArchive)
                checkpoint = archive.checkpoints[0]
                package_reference = next(
                    value
                    for value in facts.artifact_references
                    if int(value.artifact_ref_id) == checkpoint.package_artifact_ref_id
                )
                assert isinstance(checkpoint.candidate, history_archives.CompleteCandidate)
                candidate_reference = next(
                    value
                    for value in facts.artifact_references
                    if value.artifact_ref_id == checkpoint.candidate.artifact_ref_id
                )
                patch_bytes = b"historical patch bytes"
                patch_sha256 = hashlib.sha256(patch_bytes).hexdigest()
                candidate = f"working-tree-sha256:{patch_sha256}" if label == "working-tree" else "a" * 40
                package = json.loads(source_bytes[package_reference.artifact_ref_id])
                package.update(schema=schema, candidate=candidate)
                if schema == "pinboard-checkpoint-review-package/v1":
                    package.pop("candidate_snapshot")
                package_bytes = msgspec.json.encode(package, order="sorted") + b"\n"
                references = tuple(
                    replace(
                        value, content_sha256=hashlib.sha256(package_bytes).hexdigest(), size_bytes=len(package_bytes)
                    )
                    if value == package_reference
                    else replace(value, content_sha256=patch_sha256, size_bytes=len(patch_bytes))
                    if value == candidate_reference
                    else value
                    for value in facts.artifact_references
                )
                source_bytes[package_reference.artifact_ref_id] = package_bytes
                source_bytes[candidate_reference.artifact_ref_id] = patch_bytes
                receipts = []
                for receipt in facts.transition_receipts:
                    if int(receipt.history_id) == checkpoint.history_id:
                        outcome = json.loads(bytes(receipt.outcome_payload))
                        outcome["candidate"] = candidate
                        receipt = replace(
                            receipt,
                            outcome_payload=work_models.CanonicalJson(msgspec.json.encode(outcome, order="sorted")),
                        )
                    receipts.append(receipt)
                facts = replace(facts, artifact_references=references, transition_receipts=tuple(receipts))
                captured = replace_struct(
                    checkpoint,
                    candidate=history_archives.PatchCandidate(candidate, int(candidate_reference.artifact_ref_id)),
                )
                derived = history_archives.derive_archive(facts, source_bytes, (captured,))
                assert isinstance(derived, history_archives.HistoryArchive)
                self.assertEqual(captured, derived.checkpoints[0])
                for captured_checkpoints in (
                    (),
                    (replace_struct(captured, package_artifact_ref_id=999999),),
                    (replace_struct(captured, checkpoint_id="foreign"),),
                    (replace_struct(captured, accepted_scope_digest="0" * 64),),
                    (replace_struct(captured, candidate=history_archives.UnavailableCandidate(candidate)),),
                    (replace_struct(captured, candidate=replace_struct(captured.candidate, artifact_ref_id=999999)),),
                    (checkpoint,),
                ):
                    with self.subTest(captured=captured_checkpoints):
                        self.assertIsInstance(
                            history_archives.derive_archive(facts, source_bytes, captured_checkpoints),
                            work_brief_models.ReviewEvidenceFailure,
                        )
                missing_candidate_facts = replace(
                    facts,
                    artifact_references=tuple(
                        value
                        for value in references
                        if value
                        != next(
                            value
                            for value in references
                            if value.artifact_ref_id == candidate_reference.artifact_ref_id
                        )
                    ),
                )
                unavailable = replace_struct(captured, candidate=history_archives.UnavailableCandidate(candidate))
                self.assertIsInstance(
                    history_archives.derive_archive(missing_candidate_facts, source_bytes, (unavailable,)),
                    history_archives.HistoryArchive
                    if schema == "pinboard-checkpoint-review-package/v1"
                    else work_brief_models.ReviewEvidenceFailure,
                )
                self.assertIsInstance(
                    history_archives.derive_archive(missing_candidate_facts, source_bytes, (captured,)),
                    work_brief_models.ReviewEvidenceFailure,
                )
                invalid_receipts = tuple(
                    replace(value, outcome_payload=work_models.CanonicalJson(b"{}"))
                    if int(value.history_id) == captured.history_id
                    else value
                    for value in receipts
                )
                self.assertIsInstance(
                    history_archives.derive_archive(
                        replace(facts, transition_receipts=invalid_receipts), source_bytes, (captured,)
                    ),
                    work_brief_models.ReviewEvidenceFailure,
                )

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
                package = msgspec.json.decode(exported[1], type=ProjectExport)
                self.assertEqual(originals, [row.content.encode() for row in package.artifact_contents])
                self.assertEqual(originals, [(roots.work_root / ref.selector).read_bytes() for ref in references])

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
