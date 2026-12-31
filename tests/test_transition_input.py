import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.adapters.transition_input import (
    ParsedTransitionInput,
    PendingActivation,
    PendingAmendment,
    PendingReturnForCorrection,
    TransitionInputFailure,
    parse_transition_input,
)
from pinboard.application import action_models, decision_batches, pause_decisions_compatibility
from pinboard.application.actions import encoded_action_input_schema
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailureCode, RetryDisposition
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CandidateId, ProposalId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.domain_support import action
from tests.native_support import call_advertised_tool
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import HOLD_UNBLOCKER, SQLITE_NOW, JsonObject, JsonValue, complete_sqlite_state, initialize_store


def expect_transition_command(
    value: ParsedTransitionInput | TransitionInputFailure,
) -> decision_models.TransitionCommand:
    if isinstance(value, TransitionInputFailure):
        raise AssertionError(str(value))
    if isinstance(value, PendingActivation):
        raise AssertionError("Expected a domain command, received an unresolved activation request.")
    if isinstance(value, PendingAmendment):
        raise AssertionError("Expected a domain command, received an unobserved amendment request.")
    if isinstance(value, PendingReturnForCorrection):
        raise AssertionError("Expected a domain command, received an unresolved return-for-correction request.")
    return value


def revise_item_payload() -> JsonObject:
    return {
        "schema": "pinboard-item-revision/v1",
        "expected_revision": 1,
        "expected_digest": "a" * 64,
        "source_task": "owner-task",
        "reason": "Clarify the accepted outcome.",
        "definition": {
            "schema": "pinboard-work-item-definition/v2",
            "title": "Work A",
            "objective": "Make the outcome explicit.",
            "hypothesis": "Explicit outcomes reduce coordination mistakes.",
            "evidence": [],
            "scope": ["Record the outcome."],
            "non_scope": [],
            "acceptance_criteria": ["The outcome is queryable."],
            "dependencies": [],
            "effect": "The outcome is explicit.",
            "unlock": "Work can continue.",
            "checkout_policy": "coordinator-selected",
            "obligations": [
                {
                    "obligation_id": "continue-work",
                    "statement": "Work can continue.",
                    "deferral_policy": "forbidden",
                }
            ],
        },
    }


def revise_item_payload_with_definition(*, omit_schema: bool = False, **changes: JsonValue) -> JsonObject:
    payload = revise_item_payload()
    definition = payload["definition"]
    assert isinstance(definition, dict)
    changed_definition: JsonObject = {**definition, **changes}
    if omit_schema:
        del changed_definition["schema"]
    payload["definition"] = changed_definition
    return payload


class TransitionInputTest(unittest.TestCase):
    def test_raw_structured_pause_requires_v2_provenance(self) -> None:
        pause = action(decision_models.PauseAction, AttemptId("attempt-1"))
        decision = {
            "decision_id": "input-policy",
            "question": "Which input policy applies?",
            "options": ["Approve", "Keep current"],
            "recommendation": "Approve",
            "unblocks": "Resuming delivery.",
            "deferral_cost": "Work waits.",
            "stop_kind": "brief-or-contract-amendment",
            "conflicting_authorities": ["Brief Contract 3", "tests/test_input.py:81"],
        }
        payload = {
            "schema": "pinboard-pause-decisions/v2",
            "reason": "Input policy needs approval.",
            "decisions": [decision],
        }
        encoded = msgspec.json.encode(payload)
        typed = msgspec.json.decode(encoded, type=decision_batches.PauseDecisionsV2Input)
        selected = expect_transition_command(parse_transition_input(pause, encoded))
        self.assertEqual(selected, expect_transition_command(parse_transition_input(pause, typed)))
        assert isinstance(selected, decision_models.PauseCommand) and isinstance(
            selected.value, work_models.DecisionBatchInput
        )
        (question,) = selected.value.decisions
        self.assertEqual(work_models.PauseStopKind.BRIEF_OR_CONTRACT_AMENDMENT, question.stop_kind)
        self.assertEqual(("Brief Contract 3", "tests/test_input.py:81"), question.conflicting_authorities)
        decision.pop("conflicting_authorities")
        rejected = parse_transition_input(pause, msgspec.json.encode(payload))
        assert isinstance(rejected, TransitionInputFailure)
        self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, rejected.code)
        self.assertIn("conflicting_authorities", rejected.message)

        minima = (
            (work_models.PauseStopKind.PRODUCT_TRADEOFF, 2, 2),
            (work_models.PauseStopKind.BRIEF_OR_CONTRACT_AMENDMENT, 2, 1),
            (work_models.PauseStopKind.SCOPE_EXPANSION, 2, 1),
            (work_models.PauseStopKind.EXTERNAL_CEILING, 1, 1),
        )
        self.assertCountEqual(
            [kind.value for kind, _, _ in minima], [kind.value for kind in pause_decisions_compatibility.PauseStopKind]
        )
        for kind, locator_count, option_count in minima:
            minimum_locators = ["Brief Contract 3", "tests/test_input.py:81"][:locator_count]
            minimum_options = ["Approve", "Keep current"][:option_count]
            for locators, options, diagnostic in (
                (minimum_locators, minimum_options, None),
                (["Brief Contract 3", "Brief Contract 3"], minimum_options, "conflicting_authorities must be unique"),
                (["Brief Contract 3"], minimum_options, "conflicting_authorities must contain at least 2 locators"),
                (minimum_locators, ["Approve"], "options must contain at least 2 choices"),
            ):
                if (diagnostic is not None) and (locators, options) == (minimum_locators, minimum_options):
                    continue
                with self.subTest(kind=kind, locators=locators, options=options):
                    variant = decision | {
                        "stop_kind": kind.value,
                        "conflicting_authorities": locators,
                        "options": options,
                    }
                    decoded = parse_transition_input(pause, msgspec.json.encode(payload | {"decisions": [variant]}))
                    if diagnostic is not None:
                        assert isinstance(decoded, TransitionInputFailure)
                        self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, decoded.code)
                        self.assertIn(f"Decision 'input-policy' {diagnostic}", decoded.message)
                        continue
                    accepted = expect_transition_command(decoded)
                    assert isinstance(accepted, decision_models.PauseCommand) and isinstance(
                        accepted.value, work_models.DecisionBatchInput
                    )
                    (choice,) = accepted.value.decisions
                    self.assertEqual(
                        (kind, tuple(locators), tuple(options)),
                        (choice.stop_kind, choice.conflicting_authorities, choice.options),
                    )

    def test_raw_circuit_breaker_requires_v3_and_preserves_a_mixed_batch(self) -> None:
        pause = action(decision_models.PauseAction, AttemptId("attempt-1"))
        ordinary = {
            "decision_id": "input-policy",
            "question": "Which input policy applies?",
            "options": ["Approve"],
            "recommendation": "Approve",
            "unblocks": "Resuming delivery.",
            "deferral_cost": "Work waits.",
            "stop_kind": "external-ceiling",
            "conflicting_authorities": ["Brief Contract 3"],
        }
        circuit_breaker = ordinary | {
            "decision_id": "review-loop",
            "stop_kind": "review-loop-circuit-breaker",
            "question": "Continue this return?",
            "conflicting_authorities": ["Return #4, protected review revision 18"],
        }
        payload = {
            "schema": "pinboard-pause-decisions/v3",
            "reason": "Correction return #4 needs human approval.",
            "decisions": [ordinary, circuit_breaker],
        }
        encoded = msgspec.json.encode(payload)
        typed = msgspec.json.decode(encoded, type=decision_batches.PauseDecisionsV3Input)
        command = expect_transition_command(parse_transition_input(pause, encoded))
        self.assertEqual(command, expect_transition_command(parse_transition_input(pause, typed)))
        assert isinstance(command, decision_models.PauseCommand) and isinstance(
            command.value, work_models.DecisionBatchInput
        )
        self.assertEqual(
            [work_models.PauseStopKind.EXTERNAL_CEILING, work_models.PauseStopKind.REVIEW_LOOP_CIRCUIT_BREAKER],
            [decision.stop_kind for decision in command.value.decisions],
        )
        for malformed, diagnostic in (
            (payload | {"schema": "pinboard-pause-decisions/v2"}, "stop_kind"),
            (payload | {"decisions": [ordinary]}, "requires a review-loop-circuit-breaker decision"),
            (payload | {"decisions": [circuit_breaker | {"extra": True}]}, "extra"),
        ):
            with self.subTest(diagnostic=diagnostic):
                rejected = parse_transition_input(pause, msgspec.json.encode(malformed))
                assert isinstance(rejected, TransitionInputFailure)
                self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, rejected.code)
                self.assertIn(diagnostic, rejected.message)

    def test_declared_submission_preserves_exact_paths_and_rejects_noncanonical_input(self) -> None:
        submit = action(decision_models.SubmitReviewAction, AttemptId("attempt-1"))
        payload = {
            "schema": "pinboard-candidate-declaration/v1",
            "candidate": "candidate-1",
            "excluded_untracked_paths": [".DS_Store", ".idea/workspace.xml"],
        }
        expected = decision_models.SubmitReviewCommand(
            submit,
            work_models.DeclaredSubmitReviewInput(CandidateId("candidate-1"), (".DS_Store", ".idea/workspace.xml")),
        )
        self.assertEqual(expected, parse_transition_input(submit, json.dumps(payload)))
        typed = msgspec.json.decode(json.dumps(payload), type=action_models.DeclaredSubmitReviewInputPayload)
        self.assertEqual(expected, parse_transition_input(submit, typed))
        invalid_paths = (
            "",
            ".",
            "..",
            "/local",
            "./local",
            "a/../local",
            "a//local",
            "a/",
            "a\\local",
            "*.txt",
            "a?",
            "a[0]",
            "a\x00",
            "a\n",
            "a\u2028",
        )
        invalid_payloads = (
            *(payload | {"excluded_untracked_paths": [path]} for path in invalid_paths),
            payload | {"excluded_untracked_paths": ["same", "same"]},
            payload | {"excluded_untracked_paths": ["z", "a"]},
            payload | {"schema": "unknown"},
            payload | {"unknown": True},
        )
        for invalid in invalid_payloads:
            with self.subTest(payload=invalid):
                self.assertIsInstance(parse_transition_input(submit, json.dumps(invalid)), TransitionInputFailure)

    def test_selected_action_decodes_directly_to_its_exact_command(self) -> None:
        submit = action(decision_models.SubmitReviewAction, AttemptId("attempt-1"))

        command = parse_transition_input(submit, '{"candidate":"candidate-1"}')

        self.assertEqual(
            decision_models.SubmitReviewCommand(
                submit,
                work_models.SubmitReviewInput(CandidateId("candidate-1")),
            ),
            command,
        )

    def test_complete_decodes_exact_direct_and_reviewed_leaves(self) -> None:
        complete = action(decision_models.CompleteAction, AttemptId("attempt-1"))
        direct = expect_transition_command(parse_transition_input(complete, '{"evidence":"accepted"}'))
        covered_payload = {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Complete this item with its reviewed outcome.",
            "candidate": "candidate-1",
            "evidence": "all checkpoints remain covered",
            "reviewer_task_id": "reviewer-task",
            "result_sha256": "a" * 64,
            "review_sha256": "b" * 64,
            "packages": [
                {
                    "history_id": 7,
                    "package_sha256": "c" * 64,
                    "disposition": "revalidated",
                    "evidence": "shared assumptions were rechecked",
                }
            ],
        }
        covered = expect_transition_command(parse_transition_input(complete, json.dumps(covered_payload)))
        typed_covered = msgspec.json.decode(
            json.dumps(covered_payload), type=action_models.ReviewedCompleteInputPayload
        )
        with patch(
            "pinboard.adapters.transition_input.msgspec.json.decode", side_effect=AssertionError("typed re-decode")
        ):
            self.assertEqual(direct, parse_transition_input(complete, action_models.EvidenceInputPayload("accepted")))
            self.assertEqual(covered, parse_transition_input(complete, typed_covered))

        self.assertIsInstance(direct, decision_models.DirectCompleteCommand)
        self.assertIsInstance(covered, decision_models.CoveredCompleteCommand)

        invalid_payloads = (
            covered_payload | {"unknown": True},
            covered_payload | {"schema": "unknown"},
            covered_payload | {"schema": "pinboard-reviewed-completion/v2"},
            covered_payload | {"human_decision": ""},
            covered_payload | {"schema": "pinboard-covered-completion/v1"},
            covered_payload | {"packages": [covered_payload["packages"][0], covered_payload["packages"][0]]},
            {"candidate": "candidate-1", "evidence": "accepted"},
            {"evidence": "accepted", "schema": "pinboard-covered-completion/v1"},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                rejected = parse_transition_input(complete, json.dumps(payload))
                self.assertIsInstance(rejected, TransitionInputFailure)

        empty_coverage = expect_transition_command(
            parse_transition_input(complete, json.dumps(covered_payload | {"packages": []}))
        )
        self.assertIsInstance(empty_coverage, decision_models.CoveredCompleteCommand)

    def test_current_inputs_decode_exact_models(self) -> None:
        activation_action = action(decision_models.ActivateAction, WorkItemId("item-1"))
        activation = parse_transition_input(activation_action, '{"brief_artifact_ref_id":7}')
        self.assertEqual(
            PendingActivation(activation_action, action_models.ActivateInputPayload(ArtifactRefId(7))),
            activation,
        )
        resume_action = action(decision_models.ResumeAction, WorkItemId("item-1"))
        self.assertEqual(
            decision_models.ResumeCommand(resume_action, work_models.ResumeInput(None, ())),
            expect_transition_command(parse_transition_input(resume_action, "{}")),
        )
        self.assertEqual(
            decision_models.ResumeCommand(resume_action, work_models.ResumeInput(ArtifactRefId(8), ())),
            expect_transition_command(parse_transition_input(resume_action, '{"brief_artifact_ref_id":8}')),
        )
        rebind_action = action(decision_models.RebindAttemptAction, AttemptId("attempt-1"))
        self.assertEqual(
            decision_models.RebindAttemptCommand(
                rebind_action,
                work_models.RebindAttemptInput("codex/corrected", "correct-base", ArtifactRefId(9), (), None),
                None,
                None,
                None,
            ),
            expect_transition_command(
                parse_transition_input(
                    rebind_action,
                    '{"branch":"codex/corrected","base_revision":"correct-base","brief_artifact_ref_id":9}',
                )
            ),
        )

        checkpoint_action = action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1"))
        checkpoint = expect_transition_command(
            parse_transition_input(
                checkpoint_action,
                '{"checkpoint":"design-accepted","candidate":"sha256:candidate","evidence":"accepted"}',
            )
        )
        self.assertIsInstance(checkpoint, decision_models.AcceptCheckpointCommand)

        continuation_action = action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1"))
        continuation = expect_transition_command(
            parse_transition_input(
                continuation_action,
                '{"candidate":"sha256:candidate","evidence":"review accepted"}',
            )
        )
        self.assertEqual(
            decision_models.AcceptReviewAndContinueCommand(
                continuation_action,
                work_models.AcceptReviewAndContinueInput(CandidateId("sha256:candidate"), "review accepted"),
            ),
            continuation,
        )

    def test_invalid_closed_choices_report_native_paths(self) -> None:
        revise = action(decision_models.ReviseWorkItemAction, WorkItemId("work-a"))
        cases: tuple[tuple[decision_models.Action, JsonObject], ...] = (
            (
                action(decision_models.ActivateAction, WorkItemId("item-1")),
                {
                    "attempt": "bad\nvalue",
                    "branch": "branch",
                    "base_revision": "base",
                    "owner": "task",
                    "brief_artifact_ref_id": 1,
                },
            ),
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {"checkpoint": "Bad Checkpoint", "candidate": "candidate", "evidence": "accepted"},
            ),
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {"checkpoint": "checkpoint-a\n", "candidate": "candidate", "evidence": "accepted"},
            ),
            (
                action(decision_models.SubmitReviewAction, AttemptId("attempt-1")),
                {"candidate": "candidate\n"},
            ),
            (
                action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1")),
                {"candidate": "candidate", "evidence": ""},
            ),
            (
                action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1")),
                {"candidate": "candidate", "evidence": "accepted", "unexpected": True},
            ),
            (
                action(decision_models.RebindAttemptAction, AttemptId("attempt-1")),
                {
                    "branch": "codex/corrected",
                    "base_revision": "correct-base",
                    "brief_artifact_ref_id": 1,
                    "unexpected": True,
                },
            ),
            (
                action(decision_models.RebindAttemptAction, AttemptId("attempt-1")),
                {
                    "branch": "bad\nbranch",
                    "base_revision": "correct-base",
                    "brief_artifact_ref_id": 1,
                },
            ),
            (action(decision_models.SubmitReviewAction, AttemptId("attempt-1")), {"candidate": 1}),
            (revise, revise_item_payload() | {"source_task": ""}),
            (revise, revise_item_payload() | {"reason": ""}),
            (revise, revise_item_payload() | {"expected_digest": "a" * 64 + "\n"}),
            (revise, revise_item_payload_with_definition(omit_schema=True)),
            (revise, revise_item_payload_with_definition(title="Work A\n")),
            (revise, revise_item_payload_with_definition(scope=[])),
            (
                revise,
                revise_item_payload_with_definition(evidence=["same", "same"]),
            ),
            (
                revise,
                revise_item_payload_with_definition(dependencies=["Bad Identity"]),
            ),
            (
                action(decision_models.BlockWorkItemAction, WorkItemId("work-a")),
                {"unblocker": {"kind": "items", "items": ["work-b", "work-b"]}},
            ),
            (
                action(decision_models.BlockWorkItemAction, WorkItemId("work-a")),
                {"unblocker": {"kind": "items", "items": []}},
            ),
            (
                action(decision_models.BlockAttemptAction, AttemptId("attempt-1")),
                {"reason": "A free reason without a kind."},
            ),
            (
                action(decision_models.PauseAction, AttemptId("attempt-1")),
                {"reason": "A plain pause must name what it waits for."},
            ),
        )
        for selected_action, value in cases:
            with self.subTest(kind=selected_action.kind):
                rejected = parse_transition_input(selected_action, json.dumps(value))
                self.assertIsInstance(rejected, TransitionInputFailure)
                assert isinstance(rejected, TransitionInputFailure)
                self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, rejected.code)

        advisory = parse_transition_input(action(decision_models.ReportBlockerAction, AttemptId("attempt-1")), "{}")
        self.assertIsInstance(advisory, TransitionInputFailure)
        assert isinstance(advisory, TransitionInputFailure)
        self.assertEqual(DecisionFailureCode.ACTION_NOT_MUTATING, advisory.code)

    def test_every_current_kind_decodes_and_has_a_schema(self) -> None:
        cases: tuple[tuple[decision_models.Action, JsonObject], ...] = (
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {
                    "checkpoint": "checkpoint-a",
                    "candidate": "candidate",
                    "evidence": "accepted",
                },
            ),
            (
                action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1")),
                {"candidate": "candidate", "evidence": "accepted"},
            ),
            (
                action(decision_models.ActivateAction, WorkItemId("work-a")),
                {"brief_artifact_ref_id": 1},
            ),
            (
                action(decision_models.BlockAttemptAction, AttemptId("attempt-1")),
                {"unblocker": {"kind": "items", "items": ["work-b"]}},
            ),
            (
                action(decision_models.BlockWorkItemAction, WorkItemId("work-a")),
                {"unblocker": {"kind": "outside-condition", "condition": "The vendor publishes its v2 API."}},
            ),
            (
                action(decision_models.CloseAction, WorkItemId("work-a")),
                {"outcome": "done", "reason": "complete", "human_decision": "Close it."},
            ),
            (action(decision_models.CompleteAction, AttemptId("attempt-1")), {"evidence": "complete"}),
            (action(decision_models.MergeProposalAction, ProposalId("proposal-1")), {"target": "work-a"}),
            (
                action(decision_models.PauseAction, AttemptId("attempt-1")),
                {"reason": "pause", "unblocker": HOLD_UNBLOCKER},
            ),
            (
                action(decision_models.RejectProposalAction, ProposalId("proposal-1")),
                {"reason": "reject"},
            ),
            (
                action(decision_models.RebindAttemptAction, AttemptId("attempt-1")),
                {
                    "branch": "codex/corrected",
                    "base_revision": "correct-base",
                    "brief_artifact_ref_id": 2,
                },
            ),
            (action(decision_models.ResumeAction, WorkItemId("work-a")), {}),
            (action(decision_models.ReturnForCorrectionAction, AttemptId("attempt-1")), {"reason": "correct"}),
            (
                action(decision_models.ReviseWorkItemAction, WorkItemId("work-a")),
                revise_item_payload(),
            ),
            (action(decision_models.SubmitReviewAction, AttemptId("attempt-1")), {"candidate": "candidate"}),
        )
        for selected_action, payload in cases:
            with self.subTest(kind=selected_action.kind):
                decoded = parse_transition_input(selected_action, json.dumps(payload))
                model = action_models.action_input_model(selected_action.kind)
                if model is None:
                    model = action_models.EvidenceInputPayload
                typed_payload = msgspec.json.decode(json.dumps(payload), type=model)
                with patch(
                    "pinboard.adapters.transition_input.msgspec.json.decode",
                    side_effect=AssertionError("typed re-decode"),
                ):
                    self.assertEqual(decoded, parse_transition_input(selected_action, typed_payload))
                if isinstance(selected_action, decision_models.ActivateAction):
                    self.assertIsInstance(decoded, PendingActivation)
                elif isinstance(selected_action, decision_models.ReturnForCorrectionAction):
                    self.assertIsInstance(decoded, PendingReturnForCorrection)
                else:
                    expect_transition_command(decoded)
                schema = encoded_action_input_schema(selected_action.kind)
                assert schema is not None
                self.assertIn(b'"type":"object"', schema)

    def test_activate_rejects_repeated_brief_owned_identity(self) -> None:
        repeated_fields: tuple[tuple[str, JsonValue], ...] = (
            ("attempt", "attempt-1"),
            ("branch", "codex/reveal-core"),
            ("base_revision", "abc123"),
            ("owner", "worker"),
        )
        for field, value in repeated_fields:
            with self.subTest(field=field):
                rejected = parse_transition_input(
                    action(decision_models.ActivateAction, WorkItemId("item-1")),
                    json.dumps({"brief_artifact_ref_id": 1, field: value}),
                )
                self.assertIsInstance(rejected, TransitionInputFailure)
                assert isinstance(rejected, TransitionInputFailure)
                assert rejected.details is not None
                self.assertEqual(RetryDisposition.CORRECT_INPUT, rejected.details.retry)

    def test_transition_payload_rejects_subject_repeated_from_action(self) -> None:
        cases: tuple[tuple[decision_models.Action, JsonObject], ...] = (
            (
                action(decision_models.RebindAttemptAction, AttemptId("attempt-1")),
                {
                    "attempt": "attempt-1",
                    "branch": "codex/corrected",
                    "base_revision": "base",
                    "brief_artifact_ref_id": 1,
                },
            ),
            (
                action(decision_models.ReviseWorkItemAction, WorkItemId("work-a")),
                revise_item_payload() | {"item_id": "work-a"},
            ),
            (
                action(decision_models.RecordReplacementAction, WorkItemId("work-a")),
                {
                    "schema": "pinboard-planned-replacement/v1",
                    "affected_item": "work-a",
                    "expected_relation_revision": 0,
                    "replacement_item": "work-b",
                    "replacement_cost": "Replace the old path.",
                    "status": "current",
                    "recorded_by": "owner",
                },
            ),
            (
                action(decision_models.RetainTemporarilyAction, WorkItemId("work-a")),
                {
                    "schema": "pinboard-replacement-disposition/v1",
                    "affected_item": "work-a",
                    "relation_revision": 1,
                    "rationale": "Finish current work.",
                    "accepted_cost": "One review.",
                    "recorded_by": "owner",
                },
            ),
        )
        for selected_action, payload in cases:
            with self.subTest(kind=selected_action.kind):
                self.assertIsInstance(
                    parse_transition_input(selected_action, json.dumps(payload)), TransitionInputFailure
                )


if __name__ == "__main__":
    unittest.main()


RECORD_TEXT = (
    "Two defects remain in how reasons render.\n\n"
    "Problem:\n- `views` drops the second line.\n"
    "Fix:\n1. Indent continuation lines.\n2. Add a regression.\n\n"
    "References: review.md finding 1."
)


def _record_text(command: decision_models.TransitionCommand) -> str:
    match command:
        case decision_models.PauseCommand(value=value) | decision_models.ReturnForCorrectionCommand(value=value):
            return value.reason
        case (
            decision_models.AcceptCheckpointCommand(value=value)
            | decision_models.AcceptReviewAndContinueCommand(value=value)
        ):
            return value.evidence
        case decision_models.ReviseWorkItemCommand(value=value):
            return value.reason
        case _:
            raise AssertionError(f"{type(command).__name__} carries no record text")


class RecordTextInputTest(unittest.TestCase):
    def record_payloads(self, text: str) -> tuple[tuple[decision_models.Action, JsonObject], ...]:
        return (
            (
                action(decision_models.PauseAction, AttemptId("attempt-1")),
                {"reason": text, "unblocker": HOLD_UNBLOCKER},
            ),
            (action(decision_models.ReturnForCorrectionAction, AttemptId("attempt-1")), {"reason": text}),
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {"checkpoint": "checkpoint-a", "candidate": "candidate", "evidence": text},
            ),
            (
                action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1")),
                {"candidate": "candidate", "evidence": text},
            ),
            (
                action(decision_models.ReviseWorkItemAction, WorkItemId("work-a")),
                revise_item_payload() | {"reason": text},
            ),
        )

    def test_record_fields_keep_line_breaks_and_every_value_accepted_before(self) -> None:
        for text in (RECORD_TEXT, "x", "  surrounding whitespace  ", "carriage\rreturn", "\n\nleading lines\n"):
            for selected_action, payload in self.record_payloads(text):
                with self.subTest(kind=selected_action.kind, text=text):
                    parsed = parse_transition_input(selected_action, json.dumps(payload))
                    if isinstance(parsed, PendingReturnForCorrection):
                        self.assertEqual(text, parsed.payload.reason)
                    else:
                        command = expect_transition_command(parsed)
                        self.assertEqual(text, _record_text(command))
        for selected_action, payload in self.record_payloads(""):
            with self.subTest(kind=selected_action.kind, text=""):
                rejected = parse_transition_input(selected_action, json.dumps(payload))
                assert isinstance(rejected, TransitionInputFailure)
                self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, rejected.code)

    def test_every_other_text_field_still_rejects_a_line_break(self) -> None:
        reviewed_complete: JsonObject = {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Complete this item with its reviewed outcome.",
            "candidate": "candidate",
            "evidence": "complete",
            "reviewer_task_id": "reviewer",
            "result_sha256": "a" * 64,
            "review_sha256": "b" * 64,
            "packages": [],
        }
        definition = revise_item_payload()["definition"]
        assert isinstance(definition, dict)
        cases: tuple[tuple[decision_models.Action, JsonObject], ...] = (
            (action(decision_models.RejectProposalAction, ProposalId("proposal-1")), {"reason": RECORD_TEXT}),
            (
                action(decision_models.BlockAttemptAction, AttemptId("attempt-1")),
                {"unblocker": {"kind": "human-decision", "question": RECORD_TEXT}},
            ),
            (
                action(decision_models.CloseAction, WorkItemId("work-a")),
                {"outcome": "done", "reason": RECORD_TEXT, "human_decision": "Close it."},
            ),
            (
                action(decision_models.CloseAction, WorkItemId("work-a")),
                {"outcome": "done", "reason": "complete", "human_decision": RECORD_TEXT},
            ),
            (action(decision_models.CompleteAction, AttemptId("attempt-1")), {"evidence": RECORD_TEXT}),
            (
                action(decision_models.CompleteAction, AttemptId("attempt-1")),
                reviewed_complete | {"evidence": RECORD_TEXT},
            ),
            (
                action(decision_models.BlockWorkItemAction, WorkItemId("work-a")),
                {"unblocker": {"kind": "outside-condition", "condition": RECORD_TEXT}},
            ),
            (
                action(decision_models.PauseAction, AttemptId("attempt-1")),
                {"reason": "pause", "unblocker": {"kind": "human-decision", "question": RECORD_TEXT}},
            ),
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {"checkpoint": "checkpoint-a", "candidate": "candidate\nother", "evidence": "accepted"},
            ),
            (
                action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                {"checkpoint": "checkpoint-a\nother", "candidate": "candidate", "evidence": "accepted"},
            ),
            (
                action(decision_models.AcceptReviewAndContinueAction, AttemptId("attempt-1")),
                {"candidate": "candidate\nother", "evidence": "accepted"},
            ),
            (
                action(decision_models.ReviseWorkItemAction, WorkItemId("work-a")),
                revise_item_payload() | {"source_task": "owner\ntask"},
            ),
            (
                action(decision_models.ReviseWorkItemAction, WorkItemId("work-a")),
                revise_item_payload() | {"definition": {**definition, "title": RECORD_TEXT}},
            ),
            (action(decision_models.SubmitReviewAction, AttemptId("attempt-1")), {"candidate": "candidate\nother"}),
        )
        for selected_action, payload in cases:
            with self.subTest(kind=selected_action.kind, payload=payload):
                rejected = parse_transition_input(selected_action, json.dumps(payload))
                assert isinstance(rejected, TransitionInputFailure)
                self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, rejected.code)

    def test_advertised_transition_receipt_shape_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-q"], cwd=project, check=True)
            roots = resolve_durable_roots(project)
            initialize_database(roots, SQLITE_NOW)
            store = SQLiteWorkStore(roots.database_path)
            initialize_store(store, complete_sqlite_state())

            discovered = call_advertised_tool(
                mcp_server.ACTIONS_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "action_id": {"kind": "pause", "subject": "work-a-1"},
                    }
                },
            )
            self.assertEqual("ok", discovered["status"], discovered)
            actions_list = discovered["actions"]
            assert isinstance(actions_list, list) and len(actions_list) == 1
            pause_action = actions_list[0]
            assert isinstance(pause_action, dict)

            before = inspect_state(store)
            expected_shape = '{"action_id":{"kind":"<action>","subject":"<id>"},"subject_revision":"<revision>"}'
            misplaced_cases: tuple[tuple[str, JsonObject, str], ...] = (
                (
                    "whole-action",
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "action": pause_action,
                        "payload": {"reason": "Wait for human input.", "unblocker": HOLD_UNBLOCKER},
                        "actor_task_id": "coordinator-task",
                        "actor_host_id": "local",
                    },
                    "request.action",
                ),
                (
                    "flat-receipt-fields",
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "action_id": pause_action["action_id"],
                        "subject_revision": pause_action["subject_revision"],
                        "payload": {"reason": "Wait for human input.", "unblocker": HOLD_UNBLOCKER},
                        "actor_task_id": "coordinator-task",
                        "actor_host_id": "local",
                    },
                    "request.action_id, request.subject_revision",
                ),
                (
                    "missing-receipt",
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "payload": {"reason": "Wait for human input."},
                        "actor_task_id": "coordinator-task",
                        "actor_host_id": "local",
                    },
                    "request.receipt",
                ),
            )
            for label, request_body, misplaced_key in misplaced_cases:
                with self.subTest(case=label):
                    rejected = call_advertised_tool(
                        mcp_server.TRANSITION_TOOL,
                        {"request": request_body},
                    )
                    self.assertEqual("rejected", rejected["status"], rejected)
                    self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
                    self.assertEqual("unchanged", rejected["effect"], rejected)
                    self.assertEqual("correct-input", rejected["retry"], rejected)
                    self.assertFalse(rejected["state_changed"], rejected)
                    self.assertEqual({"kind": "inspect", "subject": "invalid"}, rejected["action_id"], rejected)
                    observed = rejected["observed"]
                    assert isinstance(observed, list)
                    observed_by_field = {fact["field"]: fact["value"] for fact in observed if isinstance(fact, dict)}
                    self.assertIsNone(observed_by_field["decoded_action_id"])
                    self.assertEqual(misplaced_key, observed_by_field["misplaced_key"])
                    self.assertEqual("request.receipt", observed_by_field["required_receipt_field"])
                    self.assertEqual("action_id, subject_revision", observed_by_field["required_receipt_keys"])
                    self.assertEqual(expected_shape, observed_by_field["required_receipt_shape"])
                    self.assertEqual(
                        [
                            {
                                "field": "request.receipt",
                                "expected": expected_shape,
                                "observed": misplaced_key,
                            }
                        ],
                        rejected["mismatches"],
                    )
                    message = str(rejected["message"])
                    self.assertIn(misplaced_key, message)
                    self.assertIn("request.receipt", message)
                    self.assertIn("action_id", message)
                    self.assertIn("subject_revision", message)
                    self.assertIn("no action identity was decoded", message)
                    self.assertEqual(before, inspect_state(SQLiteWorkStore(roots.database_path)))

            close_rejected = call_advertised_tool(
                mcp_server.TRANSITION_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "receipt": {
                            "action_id": {"kind": "close", "subject": "work-b"},
                            "subject_revision": "1",
                        },
                        "payload": {
                            "outcome": "done",
                            "reason": "Done.",
                            "human_decision": "Close work-b as done.",
                        },
                        "actor_task_id": "coordinator-task",
                        "actor_host_id": "local",
                    }
                },
            )
            self.assertEqual("TRANSITION_INPUT_INVALID", close_rejected["code"], close_rejected)
            self.assertEqual({"kind": "close", "subject": "work-b"}, close_rejected["action_id"])
            self.assertEqual([{"field": "close_tool", "value": "pinboard_close"}], close_rejected["observed"])
            self.assertEqual([], close_rejected["mismatches"])
            self.assertEqual(before, inspect_state(SQLiteWorkStore(roots.database_path)))

            committed = call_advertised_tool(
                mcp_server.TRANSITION_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "project",
                        "receipt": {
                            "action_id": pause_action["action_id"],
                            "subject_revision": pause_action["subject_revision"],
                        },
                        "payload": {"reason": "Wait for human input.", "unblocker": HOLD_UNBLOCKER},
                        "actor_task_id": "coordinator-task",
                        "actor_host_id": "local",
                    }
                },
            )
            self.assertIn(committed["status"], ("committed", "committed-with-warning"), committed)
            self.assertEqual("committed", committed["effect"], committed)
            self.assertTrue(committed["state_changed"], committed)
