import contextlib
import hashlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifact_ownership
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    dispatch_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifact_publication import AcceptedArtifactPublication
from pinboard.application.artifacts import NewArtifact
from pinboard.application.project_export import ArtifactAvailability, ProjectExportV13
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import AcceptedPackageFixture
from tests.native_support import call_native_tool
from tests.sqlite_support import (
    _insert_artifacts,
    inspect_generated_view_facts,
    inspect_state,
)
from tests.support import SQLITE_NOW, JsonObject, JsonValue
from tests.test_close_and_completion_enforcement import SubmittedCandidateSupport
from tests.test_proposals import proposal
from tests.work_brief_support import work_a_brief


class PurgedHistoryTest(SubmittedCandidateSupport):
    def assert_selected_history_reads_exclude_unrelated_ownership(self, fixture: AcceptedPackageFixture) -> None:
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

    def test_available_old_archive_is_refused_without_decoding_its_payload(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        published = repository.prepare(
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "old-history-certificate", 1, ".json", b"legacy archive")
        )
        accepted = fixture.store.accept_artifact_reference(
            published,
            SQLITE_NOW,
            artifact_identity.ItemArtifactOwner(
                WorkItemId(fixture.brief.item_id),
                artifact_identity.AttemptMembership(
                    AttemptId(fixture.brief.attempt_id), artifact_identity.AttemptRole.ARCHIVE
                ),
            ),
        )
        assert not isinstance(accepted, DecisionFailure), accepted
        before = inspect_state(fixture.store)
        for operation in (("validate", "--json"), ("export", "--json"), ("views", "rebuild")):
            with self.subTest(operation=operation):
                code, stdout, stderr = self.run_cli(*fixture.common, *operation)
                self.assertNotEqual(0, code, (stdout, stderr))
                self.assertIn(f"Available historical archive '{accepted.reference.selector}'", stdout + stderr)
                self.assertEqual(before, inspect_state(fixture.store))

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
        path = fixture.work / "views" / "attempts" / "work-a-1.md"
        view = path.read_bytes()
        self.assertIn(b"## Acceptance receipts", view)
        self.assert_selected_history_reads_exclude_unrelated_ownership(fixture)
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
        self.assert_purged_citations(fixture, (fixture.package_reference,))
