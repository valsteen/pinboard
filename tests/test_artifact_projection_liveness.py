"""Artifact ownership and generated-file lifetime through the native entry points."""

import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters import native_inputs, review_operations
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files import artifact_projections
from pinboard.adapters.files.artifact_projections import materialize
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.application import artifact_identity, dispatch_models, stored_state, work_briefs
from pinboard.application.artifact_publication import AcceptedArtifactPublication
from pinboard.application.artifacts import ArtifactRef, PreparedArtifactIdentity
from pinboard.application.ports import ArtifactReferenceAcceptance, StaleWriteCode
from pinboard.domain import work_models
from pinboard.domain.errors import DecisionFailure, DecisionResult
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture
from tests.sqlite_support import downgrade_to_v22, trace_evidence_read
from tests.support import SQLITE_NOW, JsonObject
from tests.test_item_status_facts import ItemLifecycleSupport
from tests.test_proposals import proposal as proposal_input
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

    def _close_work_c(self, fixture: CheckpointFixture) -> JsonObject:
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
        self.assertEqual("committed", closed["effect"], closed)
        return closed

    def test_closed_item_cannot_publish_new_staged_brief(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self._close_work_c(fixture)
        self._assert_staged_brief_refused(fixture)
        refused = dispatch_models.publish_agent_prompt(
            fixture.store,
            ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work)),
            subject=dispatch_models.WorkerPromptSubject("staged-after-close"),
            item_id=WorkItemId("work-c"),
            prompt="A staged prompt after closure.",
            accepted_at=SQLITE_NOW,
        )
        self.assertIsInstance(refused, DecisionFailure)

    def test_closure_between_brief_preflight_and_acceptance_wins(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        accept = sqlite_store.SQLiteWorkStore.accept_artifact_reference
        attempted = False

        def close_then_accept(
            store: sqlite_store.SQLiteWorkStore,
            published: ArtifactRef,
            accepted_at: datetime,
            ownership: artifact_identity.ItemArtifactOwner | None,
        ) -> DecisionResult[ArtifactReferenceAcceptance, StaleWriteCode]:
            nonlocal attempted
            attempted = True
            status, stdout, stderr = self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "Close before artifact acceptance.",
                "--task-id",
                "coordinator",
                "--host-id",
                "local",
            )
            self.assertEqual(0, status, stdout + stderr)
            return accept(store, published, accepted_at, ownership)

        with patch.object(sqlite_store.SQLiteWorkStore, "accept_artifact_reference", close_then_accept):
            self._assert_staged_brief_refused(fixture)
        self.assertTrue(attempted)

    def _assert_staged_brief_refused(self, fixture: CheckpointFixture) -> None:
        brief = work_c_brief()
        published = fixture.call_advertised_tool(
            tool_names.BRIEF_PUBLISH_TOOL, self.roots(fixture) | {"brief": msgspec.to_builtins(brief)}
        )
        self.assertEqual(("rejected", "unchanged"), (published["status"], published["effect"]), published)
        self.assertIn("no longer a live owner", str(published["message"]))
        self.assertIsNone(
            fixture.store.read_artifact_reference(
                work_models.ArtifactKind.BRIEF, brief.attempt_id, brief.artifact_revision
            )
        )

    def test_staged_attempt_rejects_a_competing_item_and_activates_for_its_owner(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        brief = msgspec.structs.replace(
            work_c_brief(),
            attempt_id="work-c-9",
            artifact_revision=1,
            branch=fixture.brief.branch,
            base_revision=fixture.brief.base_revision,
        )
        roots = self.roots(fixture)
        prepared = fixture.call_advertised_tool(
            tool_names.PREPARATION_AUTHORITY_TOOL,
            {
                "request": roots
                | {
                    "operation": "start",
                    "item_id": brief.item_id,
                    "task_id": brief.owner_task_id,
                    "host_id": "local",
                    "ttl_seconds": 300,
                }
            },
        )
        self.assertEqual("committed", prepared["status"], prepared)
        original = fixture.call_advertised_tool(
            tool_names.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(brief)}
        )
        revised = fixture.call_advertised_tool(
            tool_names.BRIEF_PUBLISH_TOOL,
            roots | {"brief": msgspec.to_builtins(msgspec.structs.replace(brief, artifact_revision=2))},
        )
        self.assertEqual("committed", original["status"], original)
        self.assertEqual("committed", revised["status"], revised)

        prior = self.item_leaf(fixture, brief.item_id)
        competing = msgspec.structs.replace(fixture.brief, attempt_id=brief.attempt_id, artifact_revision=3)
        refused = fixture.call_advertised_tool(
            tool_names.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(competing)}
        )
        self.assertEqual(
            ("rejected", "unchanged", False), (refused["status"], refused["effect"], refused["state_changed"]), refused
        )
        self.assertEqual("ACTION_NOT_AVAILABLE", refused["code"])
        self.assertEqual([], refused["changed_surfaces"])
        self.assertIn(brief.attempt_id, str(refused["message"]))
        self.assertIn(brief.item_id, str(refused["message"]))
        self.assertIsNone(fixture.store.read_artifact_reference(work_models.ArtifactKind.BRIEF, brief.attempt_id, 3))
        self.assertEqual(prior["revision"], self.item_leaf(fixture, brief.item_id)["revision"])

        action = self.native_actions(fixture, "activate", brief.item_id, role="preparer", lease=prepared)
        invocation = self.json_object(action["invocation"])
        request = self.json_object(self.json_object(invocation["arguments"])["request"])
        brief_id = self.json_object(revised["reference"])["artifact_ref_id"]
        activated = fixture.call_advertised_tool(
            tool_names.TRANSITION_TOOL, {"request": request | {"payload": {"brief_artifact_ref_id": brief_id}}}
        )
        self.assertEqual("committed", activated["status"], activated)
        current = self.item_leaf(fixture, brief.item_id)
        self.assertEqual("active", current["state"], current)
        (attempt,) = self.json_array(current["attempts"])
        self.assertEqual(brief.attempt_id, self.json_object(attempt)["attempt_id"])

    def test_terminal_prune_checks_for_newly_committed_digest_siblings_and_never_recreates_purged_input(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        cold = self._stage(fixture, "Cold after close.", "work-c", "staged-cold")
        shared = self._stage(fixture, "The active attempt also uses these bytes.", "work-c", "staged-shared")
        native = tuple(native_inputs.project_native_prompt(fixture.work, published) for published in (cold, shared))
        cold_path, shared_path = native
        assert isinstance(cold_path, Path) and isinstance(shared_path, Path)
        cold_json = materialize(fixture.work, cold.encode(), ".json")
        actual = sqlite_store.SQLiteWorkStore.read_available_sibling_digests
        checks = 0

        def publish_sibling_after_commit(
            store: sqlite_store.SQLiteWorkStore, digests: frozenset[str]
        ) -> frozenset[str]:
            nonlocal checks
            self.assertEqual({cold.reference.sha256, shared.reference.sha256}, digests)
            checks += 1
            available = actual(store, digests)
            if checks == 1:
                self._stage(fixture, shared.encode().decode(), "work-a", fixture.brief.attempt_id)
            return available

        with patch.object(sqlite_store.SQLiteWorkStore, "read_available_sibling_digests", publish_sibling_after_commit):
            self._close_work_c(fixture)
        self.assertEqual(2, checks)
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
                notes = stale_files[0].parent / "notes.txt"
                notes.write_text("Personal notes.")
                result, stdout, stderr = self.run_cli(*fixture.common, *command)
                self.assertEqual(0, result, stdout + stderr)
                self.assertTrue(all(path.read_bytes() == active.encode() for path in live_files))
                self.assertFalse(any(path.exists() for path in stale_files))
                self.assertEqual("Personal notes.", notes.read_text())

    def test_pruning_refuses_an_artifact_input_directory_outside_the_selected_work_root(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        staged = self._stage(fixture, "Staged bytes now outside the work root.", "work-c", "staged-cold")
        materialize(fixture.work, staged.encode(), ".txt")
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        notes = outside / "notes.txt"
        notes.write_text("Personal notes.")
        expected_digest = outside / f"{staged.reference.sha256}.txt"
        expected_digest.write_bytes(staged.encode())
        projection_dir = fixture.work / "views" / "artifact-inputs"
        projection_dir.rename(fixture.work / "former-inputs")
        projection_dir.symlink_to(outside, target_is_directory=True)

        closed = self._close_work_c(fixture)
        self.assertEqual("committed-with-warning", closed["status"], closed)
        self.assertIn(str(outside), str(closed["warning"]))
        for command in (("views", "rebuild"), ("init",)):
            with self.subTest(command=command):
                result, stdout, stderr = self.run_cli(*fixture.common, *command)
                self.assertNotEqual(0, result, stdout + stderr)
                self.assertIn(str(outside), stdout + stderr)
        self.assertEqual("Personal notes.", notes.read_text())
        self.assertEqual(staged.encode(), expected_digest.read_bytes())

    def test_rebuild_and_init_recheck_siblings_committed_after_the_inventory(self) -> None:
        for command in (("views", "rebuild"), ("init",)):
            with self.subTest(command=command):
                self._assert_sibling_survives_inventory(command)

    def _assert_sibling_survives_inventory(self, command: tuple[str, ...]) -> None:
        fixture = self.checkpoint_fixture(local=True)
        content = b"Bytes that gain a new available sibling."
        projected = materialize(fixture.work, content, ".txt")
        inventory = sqlite_store.SQLiteWorkStore.read_available_artifact_digests

        def inventory_then_publish(store: sqlite_store.SQLiteWorkStore) -> frozenset[str]:
            available = inventory(store)
            self._stage(fixture, content.decode(), "work-a", fixture.brief.attempt_id)
            return available

        with patch.object(sqlite_store.SQLiteWorkStore, "read_available_artifact_digests", inventory_then_publish):
            result, stdout, stderr = self.run_cli(*fixture.common, *command)
        self.assertEqual(0, result, stdout + stderr)
        self.assertEqual(content, projected.read_bytes())

    def test_publication_after_the_final_check_can_recreate_a_pruned_projection(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        content = b"Publication commits while cleanup is about to unlink."
        projected = materialize(fixture.work, content, ".txt")
        remove = artifact_projections.remove_replaceable_file
        published: list[dispatch_models.PublishedAgentPrompt] = []
        with ThreadPoolExecutor(max_workers=1) as writer:

            def start_publication_at_unlink(path: Path) -> None:
                if path == projected:
                    pending = writer.submit(self._stage, fixture, content.decode(), "work-a", fixture.brief.attempt_id)
                    published.append(pending.result(timeout=5))
                    self.assertEqual(content, path.read_bytes())
                remove(path)

            with patch.object(artifact_projections, "remove_replaceable_file", start_publication_at_unlink):
                result, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
            self.assertEqual(0, result, stdout + stderr)
        self.assertFalse(projected.exists())
        (prompt,) = published
        self.assertEqual(projected, native_inputs.project_native_prompt(fixture.work, prompt))
        self.assertEqual(content, projected.read_bytes())

    def test_candidate_observe_and_submit_share_context_brief_and_comparison_reads(self) -> None:
        fixture = self.checkpoint_fixture(local=True, submitted=False)
        lease = self.native_attempt_acquire(fixture, "snapshot-worker")
        action = self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease)
        observed: list[tuple[str, sqlite3.Connection]] = []
        reader = sqlite_store.SQLiteEvidenceSnapshot
        with (
            patch.object(
                reader, "read_attempt_context", trace_evidence_read(reader.read_attempt_context, "attempt", observed)
            ),
            patch.object(reader, "read", trace_evidence_read(reader.read, "brief", observed)),
            patch.object(
                reader,
                "read_early_continuation",
                trace_evidence_read(reader.read_early_continuation, "early", observed),
            ),
            patch.object(
                reader, "read_bound_base_commit", trace_evidence_read(reader.read_bound_base_commit, "base", observed)
            ),
        ):
            candidate = fixture.call_advertised_tool(
                tool_names.CANDIDATE_OBSERVE_TOOL, self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id}
            )
            self.assertEqual("observed", candidate["status"], candidate)
            self._assert_single_candidate_selection(observed)
            self.assertEqual(4, len(observed))
            observed.clear()
            submitted = fixture.call_advertised_tool(
                tool_names.TRANSITION_TOOL,
                self.native_transition_request(fixture, action, {"candidate": candidate["candidate"]}),
            )
            self.assertEqual("committed", submitted["status"], submitted)
            self._assert_single_candidate_selection(observed)

    def _assert_single_candidate_selection(self, observed: list[tuple[str, sqlite3.Connection]]) -> None:
        index = [label for label, _ in observed].index("base")
        preceding = observed[index - 3 : index + 1]
        self.assertEqual(["attempt", "brief", "early", "base"], [label for label, _ in preceding])
        self.assertEqual(1, len({connection for _, connection in preceding}))

    def test_focused_completion_selects_context_and_accepted_bytes_together(self) -> None:
        fixture = self.terminalize_brief(self.checkpoint_fixture(local=True))
        observed: list[tuple[str, sqlite3.Connection]] = []
        reader = sqlite_store.SQLiteEvidenceSnapshot
        with (
            patch.object(
                reader,
                "read_completion_context",
                trace_evidence_read(reader.read_completion_context, "completion", observed),
            ),
            patch.object(reader, "read", trace_evidence_read(reader.read, "brief", observed)),
        ):
            result = self.actions_result(
                fixture, {"role": "project", "action_id": {"kind": "complete", "subject": fixture.brief.attempt_id}}
            )
        self.assertEqual("ok", result["status"], result)
        context, brief = observed
        self.assertEqual(("completion", "brief"), (context[0], brief[0]))
        self.assertIs(context[1], brief[1])

    def test_existing_ready_review_readback_uses_the_revalidated_evidence_snapshot(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        candidate = fixture.candidate_revision
        prompt = self.commission_review(fixture, candidate)
        request = self.roots(fixture) | {
            "review": self.ready_review_request(fixture, candidate, "snapshot-reviewer", prompt)
        }
        first = fixture.call_advertised_tool(tool_names.REVIEW_JOB_TOOL, request)
        self.assertEqual("recorded", first["status"], first)
        observed: list[tuple[str, sqlite3.Connection]] = []
        reader = sqlite_store.SQLiteEvidenceSnapshot
        with (
            patch.object(
                reader,
                "read_review_job_context",
                trace_evidence_read(reader.read_review_job_context, "candidate", observed),
            ),
            patch.object(
                reader,
                "read_artifact_reference",
                trace_evidence_read(reader.read_artifact_reference, "reference", observed),
            ),
            patch.object(reader, "read", trace_evidence_read(reader.read, "payload", observed)),
        ):
            repeated = fixture.call_advertised_tool(tool_names.REVIEW_JOB_TOOL, request)
        self.assertEqual(("recorded", "unchanged"), (repeated["status"], repeated["effect"]), repeated)
        self.assertEqual(first["candidate_review"], repeated["candidate_review"])
        self.assertEqual(["reference", "payload"], [label for label, _ in observed[-2:]])
        last_candidate = next(connection for label, connection in reversed(observed) if label == "candidate")
        self.assertEqual({last_candidate}, {connection for _, connection in observed[-2:]})

    def test_proposal_actor_fallback_reads_attempt_brief_and_lease_in_one_snapshot(self) -> None:
        fixture = self.checkpoint_fixture(local=True, submitted=False)
        self.native_attempt_acquire(fixture, "nested-worker")
        observed: list[tuple[str, sqlite3.Connection]] = []
        reader = sqlite_store.SQLiteEvidenceSnapshot
        with (
            patch(
                "pinboard.mcp.mutation_operations.git_root.observe_checkout_identity",
                return_value=("proposal-branch", "head"),
            ),
            patch.object(
                reader,
                "read_proposal_continuation_attempts",
                trace_evidence_read(reader.read_proposal_continuation_attempts, "attempts", observed),
            ),
            patch.object(reader, "read", trace_evidence_read(reader.read, "brief", observed)),
            patch.object(
                reader,
                "read_attempt_authority_status",
                trace_evidence_read(reader.read_attempt_authority_status, "lease", observed),
            ),
        ):
            result = fixture.call_advertised_tool(
                tool_names.PROPOSAL_CREATE_TOOL,
                self.roots(fixture)
                | {
                    "proposal": proposal_input() | {"proposal_id": "nested-proposal"},
                    "actor_task_id": "nested-worker",
                    "actor_host_id": "local",
                },
            )
        self.assertEqual("committed", result["status"], result)
        self.assertIn(f"Return to live attempt '{fixture.brief.attempt_id}'", str(result["continuation"]))
        self.assertEqual(["attempts", "brief", "lease"], [label for label, _ in observed[-3:]])
        self.assertEqual(1, len({connection for _, connection in observed[-3:]}))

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
