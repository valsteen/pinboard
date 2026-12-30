"""Normal v23 artifact effects and the guarded v22 migration."""

import contextlib
import hashlib
import json
import sqlite3
from unittest.mock import patch

import msgspec

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import artifacts, database
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import artifact_identity, project_export, stored_state
from pinboard.application.artifacts import ArtifactPayloadFailure, NewArtifact, VerifiedArtifactContents
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId
from pinboard.mcp import tool_names
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.domain_support import expect_success
from tests.sqlite_support import downgrade_to_v21
from tests.support import SQLITE_NOW, JsonObject


class ArtifactSQLiteStorageTest(CheckpointPackageSupport):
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
                "UPDATE artifact_blobs SET encoding = 'purged', payload = NULL WHERE artifact_ref_id = ?",
                (artifact_id,),
            )
        for operation in ("validate", "export"):
            with self.subTest(operation=operation):
                code, output, error = self.run_cli(*fixture.common, operation, "--json")
                self.assertNotEqual(0, code)
                self.assertIn("cannot be purged", output + error)
