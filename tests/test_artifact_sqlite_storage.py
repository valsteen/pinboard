"""Normal v23 artifact effects and the guarded v22 migration."""

import contextlib
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters import artifact_repository, native_inputs
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifacts, database
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    authority_operations,
    hotspot_map,
    project_export,
    query_models,
    stored_state,
)
from pinboard.application.artifacts import ArtifactPayloadFailure, NewArtifact, VerifiedArtifactContents
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HostId, LeaseId, TaskId, WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture
from tests.domain_support import expect_success
from tests.sqlite_support import downgrade_to_v21, downgrade_to_v22
from tests.support import SQLITE_NOW, JsonObject, board_reader
from tests.test_item_status_facts import ItemLifecycleSupport
from tests.test_proposals import proposal as proposal_input


class ArtifactSQLiteStorageTest(ItemLifecycleSupport):
    def _accept(self, fixture: CheckpointFixture, key: str, data: bytes) -> ArtifactRefId:
        repository = ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work))
        artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, key, 1, ".txt", data)
        prepared = repository.publish(artifact).reference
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

    def _publish_design_note(self, fixture: CheckpointFixture, roots: JsonObject, item_id: str) -> None:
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
        path = fixture.work / "state.sqlite3"
        downgrade_to_v21(path)
        step = schema_procedure.preview_schema(path)
        assert isinstance(step, schema_procedure.PlannedSchema), step
        self.assertIsInstance(step.plan, schema_procedure.ReviewPauseAdvancePlan)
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
        (fixture.work / refs[note_ids["work-b"]].selector).unlink()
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
        self._assert_imported_payloads(fixture, roots, live_id, shared_id, note_ids, refs, live_data)
        reverse = self.run_json_cli(*fixture.common, "migrate-schema", "--reverse", plan_id)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(reverse["plan_id"]))
        self.assertEqual(v22_image, path.read_bytes())
        (fixture.work / "legacy-artifacts").rename(fixture.work / "artifacts")
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self._accept(fixture, "accepted-after-migration", b"new accepted bytes")
        later_image = path.read_bytes()
        status, _, _ = self.run_cli(*fixture.common, "migrate-schema", "--reverse", plan_id, "--json")
        self.assertNotEqual(0, status)
        self.assertEqual(later_image, path.read_bytes())

    def test_terminal_attempt_and_live_preparation_with_the_same_id_have_distinct_ownership(self) -> None:
        fixture = self.checkpoint_fixture()
        shared_id = self._accept(fixture, "shared-by-proposal", b"source for another item")
        self.complete(fixture, "Completed with an independently reviewed candidate.")
        terminal = fixture.store.validated_snapshot()
        brief = next(
            reference
            for reference in terminal.artifact_references
            if reference.artifact_ref_id == terminal.lifecycle.attempts[0].brief_artifact_ref_id
        )
        shared = next(reference for reference in terminal.artifact_references if reference.artifact_ref_id == shared_id)
        same_name = fixture.brief.attempt_id
        created = fixture.call_advertised_tool(
            tool_names.PROPOSAL_CREATE_TOOL,
            {
                **self.roots(fixture),
                "proposal": {**proposal_input(), "proposal_id": same_name, "evidence": [shared.selector]},
                "actor_task_id": "proposal-author",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", created["status"], created)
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
        self.assertEqual("available", states[shared_id])
        self.assertEqual(b"source for another item", read_artifact_bytes(fixture.work, shared.selector))

        statements: list[str] = []
        open_database = artifact_repository.open_database

        def traced_exact_open(path: Path, mode: database.OpenMode) -> sqlite3.Connection:
            connection = open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(artifact_repository, "open_database", traced_exact_open):
            absent = fixture.call_advertised_tool(
                tool_names.ARTIFACT_VERIFY_TOOL,
                {
                    **self.roots(fixture),
                    "artifact_ref_id": brief.artifact_ref_id,
                    "selector": brief.selector,
                    "sha256": brief.content_sha256,
                    "size_bytes": brief.size_bytes,
                },
            )
        self.assertEqual("ARTIFACT_PURGED", absent["code"], absent)
        self.assertTrue(any("LEFT JOIN artifact_blobs" in statement for statement in statements))
        self.assertFalse(any("json_tree(" in statement for statement in statements))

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
        self.assertEqual("do-not-retry", failed["retry"])
        self.assertEqual("committed", failed["effect"])
        self.assertEqual(["accepted-artifact-reference", "ledger"], failed["changed_surfaces"])
        after = fixture.store.validated_snapshot()
        self.assertEqual(len(before.artifact_references) + 1, len(after.artifact_references))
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

        def interleave(connection: sqlite3.Connection, now: datetime) -> query_models.LiveBoardRecords:
            nonlocal advanced
            captured = read_records(connection, now)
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

    def test_wrongly_purged_live_payload_rejects_validate_and_export(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        artifact_id = self._accept(fixture, "live-integrity", b"verified")
        path = fixture.work / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "UPDATE artifact_blobs SET availability = 'purged', content_encoding = NULL, payload = NULL WHERE artifact_ref_id = ?",
                (artifact_id,),
            )
        for operation in ("validate", "export"):
            with self.subTest(operation=operation):
                code, output, error = self.run_cli(*fixture.common, operation, "--json")
                self.assertNotEqual(0, code)
                self.assertIn("cannot be purged", output + error)
