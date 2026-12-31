"""Exercise the advertised structured pause requests through resume and canonical export."""

from dataclasses import replace
from importlib import import_module
from typing import Protocol, runtime_checkable

import msgspec

from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import decision_batches, query_models
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import contract_schemas, server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import call_advertised_tool
from tests.support import JsonObject
from tests.test_pause_decisions import pause_payload


@runtime_checkable
class _PayloadValidator(Protocol):
    def validate(self, instance: JsonObject) -> None: ...
    def is_valid(self, instance: JsonObject) -> bool: ...


def _schema_validator(schema: JsonObject) -> _PayloadValidator:
    # Validate advertised inputs with the JSON Schema validator already installed by the MCP SDK.
    validator = import_module("jsonschema").Draft202012Validator(schema)
    assert isinstance(validator, _PayloadValidator)
    return validator


class StructuredPauseMatrixTest(CheckpointPackageSupport):
    def test_each_pause_kind_crosses_the_advertised_producers_and_resumes(self) -> None:
        request_validator = _schema_validator(contract_schemas.transition_request_schema())
        for start, role in (("active", "project"), ("active", "worker"), ("review", "project")):
            fixture = replace(
                self.active_fixture() if start == "active" else self.checkpoint_fixture(),
                call_native_tool=call_advertised_tool,
            )
            root: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
            self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "Done.",
                "--task-id",
                "review-owner",
                "--host-id",
                "local",
            )
            db = fixture.work / "state.sqlite3"
            before = fixture.store.read_attempt_context(AttemptId("work-a-1"))
            assert isinstance(before, query_models.NonterminalAttemptContextFacts)
            candidate = before.candidate_revision
            lease = self.native_attempt_acquire(fixture, "matrix-worker") if role == "worker" else None
            expected_receipts: dict[int, tuple[str, bytes]] = {}
            for kind in work_models.PauseStopKind:
                with self.subTest(start=start, role=role, kind=kind):
                    selected = self.native_actions(fixture, "pause", "work-a-1", role=role, lease=lease)
                    input_contract = self.json_object(selected["input_contract"])
                    exact = self.json_object(input_contract["payload_schema"])
                    payload_validator = _schema_validator(exact)
                    payload = pause_payload()
                    first = self.json_object(self.json_array(payload["decisions"])[0])
                    first["stop_kind"] = kind.value
                    if kind is work_models.PauseStopKind.REVIEW_LOOP_CIRCUIT_BREAKER:
                        payload["schema"] = "pinboard-pause-decisions/v3"
                        payload["reason"] = (
                            "Correction return #4 requires human approval because the checkpoint ceiling starts at return #4."
                        )
                        first["conflicting_authorities"] = ["Selected return #4 and protected review revision"]
                        without_circuit_breaker = pause_payload() | {"schema": payload["schema"]}
                        self.assertFalse(payload_validator.is_valid(without_circuit_breaker))
                        self.assertFalse(
                            payload_validator.is_valid(payload | {"schema": "pinboard-pause-decisions/v2"})
                        )
                    request = self.native_transition_request(fixture, selected, payload)
                    payload_validator.validate(payload)
                    request_validator.validate(request)

                    paused = self.transition_result(fixture, selected, payload)
                    self.assertEqual("committed", paused["status"], paused)
                    context = SQLiteWorkStore(db).read_attempt_context(AttemptId("work-a-1"))
                    assert (
                        isinstance(context, query_models.NonterminalAttemptContextFacts)
                        and context.decision_batch is not None
                    )
                    batch = context.decision_batch
                    self.assertEqual(("paused", candidate), (context.state.value, context.candidate_revision))
                    self.assertEqual(payload["reason"], batch.reason)
                    projected = batch.decisions[0]
                    assert isinstance(projected, decision_batches.CurrentDecisionView)
                    self.assertEqual(kind, projected.stop_kind)
                    self.assertIsNone(batch.resolution)
                    schema = str(payload["schema"])
                    content = msgspec.json.encode(payload, order="sorted")
                    expected_receipts[batch.pause_history_id] = (schema, content)

                    self._assert_pause_handoff(fixture, root, batch, kind)

                    resumed = self.transition_result(
                        fixture,
                        self.project_action(fixture, "resume:work-a"),
                        {
                            "schema": "pinboard-resolve-pause-decisions/v1",
                            "brief_artifact_ref_id": None,
                            "resolutions": [
                                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                                {"kind": "answer", "decision_id": "queue-placement", "human_decision": "Back."},
                            ],
                        },
                    )
                    self.assertEqual("committed", resumed["status"], resumed)
                    after = SQLiteWorkStore(db).read_attempt_context(AttemptId("work-a-1"))
                    assert isinstance(after, query_models.NonterminalAttemptContextFacts)
                    self.assertEqual((start, candidate), (after.state.value, after.candidate_revision))

            self._assert_exported_pause_receipts(fixture, expected_receipts)

    def _assert_exported_pause_receipts(
        self, fixture: CheckpointFixture, expected_receipts: dict[int, tuple[str, bytes]]
    ) -> None:
        exported = self.run_json_cli(*fixture.common, "export")
        actual = {
            int(str(row["history_id"])): (str(row["input_schema"]), msgspec.json.encode(row["input"], order="sorted"))
            for item in self.json_array(exported["transitions"])
            if (row := self.json_object(item))["input_schema"]
            in ("pinboard-pause-decisions/v2", "pinboard-pause-decisions/v3")
        }
        self.assertEqual(expected_receipts, actual)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def _assert_pause_handoff(
        self,
        fixture: CheckpointFixture,
        root: JsonObject,
        batch: decision_batches.DecisionBatchView,
        kind: work_models.PauseStopKind,
    ) -> None:
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL, root | {"attempt_id": "work-a-1", "reconciliation": None}
        )
        continuation = self.json_object(inspected["continuation"])
        step = self.json_object(continuation["next_operation"])
        self.assertEqual("resume", self.json_object(step["action"])["action_kind"])
        self.assertEqual("paused", continuation["state"])
        text = (fixture.work / "views" / "history" / f"{batch.pause_history_id}.md").read_text()
        self.assertIn(batch.reason, text)
        self.assertIn(kind.value, text)
        self.assertNotIn("its reason was not recorded", text)
