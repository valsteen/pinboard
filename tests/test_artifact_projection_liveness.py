"""Artifact ownership and generated-file lifetime through the native entry points."""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from pinboard.adapters import native_inputs, review_operations
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.artifact_projections import materialize
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.application import dispatch_models, stored_state, work_briefs
from pinboard.application.artifact_publication import AcceptedArtifactPublication
from pinboard.application.artifacts import PreparedArtifactIdentity
from pinboard.domain import work_models
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture
from tests.sqlite_support import downgrade_to_v22
from tests.support import SQLITE_NOW, JsonObject
from tests.test_item_status_facts import ItemLifecycleSupport
from tests.work_brief_support import work_c_brief


class ArtifactProjectionLivenessTest(ItemLifecycleSupport):
    def _stage(
        self, fixture: CheckpointFixture, text: str, item: str, attempt: str
    ) -> dispatch_models.PublishedAgentPrompt:
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        published = dispatch_models.publish_agent_prompt(
            fixture.store,
            repository,
            subject=dispatch_models.WorkerPromptSubject(attempt),
            item_id=WorkItemId(item),
            prompt=text,
            accepted_at=SQLITE_NOW,
        )
        assert isinstance(published, dispatch_models.PublishedAgentPrompt), published
        return published

    def _close_work_c(self, fixture: CheckpointFixture) -> None:
        action = self.project_action(fixture, "close:work-c")
        closed = fixture.call_advertised_tool(
            tool_names.CLOSE_TOOL,
            self.roots(fixture)
            | {
                "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                "payload": {"outcome": "done", "reason": "Delivered.", "human_decision": "Close the delivered work."},
                "actor_task_id": "coordinator",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", closed["status"], closed)

    def test_terminal_prune_checks_for_newly_committed_digest_siblings_and_never_recreates_purged_input(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        cold = self._stage(fixture, "Cold after close.", "work-c", "staged-cold")
        shared = self._stage(fixture, "The active attempt also uses these bytes.", "work-c", "staged-shared")
        native = tuple(native_inputs.project_native_prompt(fixture.work, published) for published in (cold, shared))
        cold_path, shared_path = native
        assert isinstance(cold_path, Path) and isinstance(shared_path, Path)
        cold_json = materialize(fixture.work, cold.encode(), ".json")
        actual = sqlite_store.SQLiteWorkStore.read_available_sibling_digests

        def publish_sibling_after_commit(
            store: sqlite_store.SQLiteWorkStore, digests: frozenset[str]
        ) -> frozenset[str]:
            self.assertEqual({cold.reference.sha256, shared.reference.sha256}, digests)
            self._stage(fixture, shared.encode().decode(), "work-a", fixture.brief.attempt_id)
            return actual(store, digests)

        with patch.object(sqlite_store.SQLiteWorkStore, "read_available_sibling_digests", publish_sibling_after_commit):
            self._close_work_c(fixture)
        self.assertFalse(cold_path.exists())
        self.assertFalse(cold_json.exists())
        self.assertEqual(shared.encode(), shared_path.read_bytes())
        late = native_inputs.project_native_prompt(fixture.work, cold)
        self.assertIsInstance(late, native_inputs.NativeLaunchProjectionWarning)
        self.assertFalse(cold_path.exists())

    def test_rebuild_and_init_prune_both_extensions_using_available_digest_set(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        active = self._stage(fixture, "Available SQLite payload.", "work-a", fixture.brief.attempt_id)
        for command in (("views", "rebuild"), ("init",)):
            with self.subTest(command=command):
                live_files = tuple(materialize(fixture.work, active.encode(), suffix) for suffix in (".json", ".txt"))
                stale_files = tuple(
                    materialize(fixture.work, b"stale native bytes", suffix) for suffix in (".json", ".txt")
                )
                result, stdout, stderr = self.run_cli(*fixture.common, *command)
                self.assertEqual(0, result, stdout + stderr)
                self.assertTrue(all(path.read_bytes() == active.encode() for path in live_files))
                self.assertFalse(any(path.exists() for path in stale_files))

    def test_migration_uses_one_verified_staged_brief_for_its_non_brief_sibling(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        staged = work_c_brief()
        accepted = work_briefs.publish_work_brief(fixture.store, repository, staged, SQLITE_NOW)
        assert isinstance(accepted, AcceptedArtifactPublication), accepted
        prompt = self._stage(fixture, "Staged artifact with no item ID in its body.", "work-c", staged.attempt_id)
        path = fixture.work / "state.sqlite3"
        downgrade_to_v22(path)
        # Reproduce a v22 close of an item with immutable, unactivated preparations.
        with closing(sqlite3.connect(path)) as predecessor, predecessor:
            predecessor.execute(
                "UPDATE work_items SET state = 'done', outcome_evidence = 'Closed', queue_position = NULL WHERE item_id = 'work-c'"
            )
            predecessor.execute("UPDATE work_item_state_counts SET item_count = item_count + 1 WHERE state = 'done'")
            predecessor.execute("UPDATE work_item_state_counts SET item_count = item_count - 1 WHERE state = 'ready'")
        before = path.read_bytes()
        plan = self.run_json_cli(*fixture.common, "migrate-schema")
        plan_id = str(plan["plan_id"])
        self.assertEqual(before, path.read_bytes())
        applied = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self.assertEqual("migrated", applied["status"], applied)
        self.assertEqual(before, (fixture.work / "migration" / f"{plan_id}.v22").read_bytes())
        with closing(sqlite3.connect(path)) as current:
            actual = current.execute(
                """SELECT artifact_ref_id, item_id, availability
                   FROM artifact_ownership JOIN artifact_blobs USING (artifact_ref_id)
                   WHERE attempt_id = ? ORDER BY artifact_ref_id""",
                (staged.attempt_id,),
            ).fetchall()
        self.assertEqual(
            [
                (accepted.reference.artifact_ref_id, "work-c", "purged"),
                (prompt.reference.accepted_artifact_reference_id, "work-c", "purged"),
            ],
            actual,
        )

    def test_launch_reports_the_exact_path_prepared_for_the_review_brief(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        alternate = fixture.work / "views" / "exact-prepared-brief.json"
        project = review_operations._project_review_inputs

        def prepare(
            work_root: Path,
            brief: review_operations.BriefArtifactRef,
            brief_bytes: bytes,
            candidate: review_operations.candidate_snapshots.CandidateSnapshotEvidence,
            returned: review_operations.candidate_snapshots.CandidateSnapshotEvidence | None,
        ) -> review_operations.DecisionResult[
            tuple[Path, Path, str],
            review_operations.Literal[review_operations.DecisionFailureCode.ACTION_NOT_AVAILABLE],
        ]:
            prepared = project(work_root, brief, brief_bytes, candidate, returned)
            if isinstance(prepared, tuple):
                alternate.write_bytes(brief_bytes)
                return alternate, prepared[1], prepared[2]
            return prepared

        request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        with patch.object(review_operations, "_project_review_inputs", prepare):
            ready = self.review_result(fixture, request)
        self.assertEqual("ready", ready["status"], ready)
        self.assertEqual(str(alternate), ready["brief_path"])
        self.assertEqual(sha256(alternate.read_bytes()).hexdigest(), ready["brief_sha256"])
        prompt = self.json_object(ready["prompt_reference"])
        self.assertIn(
            f"Canonical accepted brief: {alternate}".encode(),
            read_artifact_bytes(fixture.work, str(prompt["selector"])),
        )

    def test_brief_lookup_uses_the_same_sqlite_snapshot_when_close_purges_after_selection(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        brief = work_c_brief()
        accepted = work_briefs.publish_work_brief(fixture.store, repository, brief, SQLITE_NOW)
        assert isinstance(accepted, AcceptedArtifactPublication), accepted
        select = sqlite_store.SQLiteEvidenceSnapshot.read_artifact_reference
        read = sqlite_store.SQLiteEvidenceSnapshot.read
        connections: list[sqlite3.Connection] = []

        def close_after_selection(
            snapshot: sqlite_store.SQLiteEvidenceSnapshot,
            kind: work_models.ArtifactKind,
            key: str,
            revision: int,
        ) -> stored_state.ArtifactReference | None:
            reference = select(snapshot, kind, key, revision)
            if (kind, key, revision) == (work_models.ArtifactKind.BRIEF, brief.attempt_id, brief.artifact_revision):
                connections.append(snapshot.connection)
                status, stdout, stderr = self.run_cli(
                    *fixture.common,
                    "close",
                    "work-c",
                    "--outcome",
                    "done",
                    "--reason",
                    "Close during the selected read.",
                    "--task-id",
                    "coordinator",
                    "--host-id",
                    "local",
                )
                self.assertEqual(0, status, stdout + stderr)
            return reference

        def observe_read(snapshot: sqlite_store.SQLiteEvidenceSnapshot, reference: ArtifactIdentity) -> bytes:
            if reference.selector == accepted.reference.selector:
                connections.append(snapshot.connection)
            return read(snapshot, reference)

        request = self.roots(fixture) | {"attempt_id": brief.attempt_id, "artifact_revision": brief.artifact_revision}
        with (
            patch.object(sqlite_store.SQLiteEvidenceSnapshot, "read_artifact_reference", close_after_selection),
            patch.object(sqlite_store.SQLiteEvidenceSnapshot, "read", observe_read),
        ):
            verified = fixture.call_advertised_tool(tool_names.BRIEF_LOOKUP_TOOL, request)
        self.assertTrue(verified["verified"], verified)
        self.assertEqual(2, len(connections))
        self.assertIs(connections[0], connections[1])
        fresh = fixture.call_advertised_tool(tool_names.BRIEF_LOOKUP_TOOL, request)
        self.assertEqual(("ARTIFACT_PURGED", "unchanged"), (fresh["code"], fresh["effect"]))

    def test_native_launch_reports_the_committed_prompt_when_projection_availability_read_fails(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        select = native_inputs.available_projection_inputs

        def fail_prompt_selection(work_root: Path, selectors: tuple[str, ...]) -> frozenset[PreparedArtifactIdentity]:
            if any(selector.endswith(".txt") for selector in selectors):
                raise StorageError(
                    StorageErrorCode.BUSY, "SQLite projection availability read blocked.", retryable=True
                )
            return select(work_root, selectors)

        request: JsonObject = {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        with patch.object(native_inputs, "available_projection_inputs", fail_prompt_selection):
            failure = self.review_result(fixture, request)
        self.assertEqual("NATIVE_PROJECTION_FAILED", failure["code"], failure)
        self.assertEqual(("committed", "do-not-retry"), (failure["effect"], failure["retry"]))
        self.assertIn("SQLite", str(failure["message"]))
        accepted = {
            fact["field"]: fact["value"]
            for row in self.json_array(failure["observed"])
            if (fact := self.json_object(row))
        }
        self.assertTrue(read_artifact_bytes(fixture.work, str(accepted["artifact_selector"])))
        recovered = self.review_result(fixture, request)
        self.assertEqual(("ready", "unchanged"), (recovered["status"], recovered["effect"]))
