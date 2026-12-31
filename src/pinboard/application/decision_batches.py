"""Strict pause/resume receipt records and their domain conversions.

Human words and receipt actors are attribution within Pinboard's trusted-local boundary.
These conversions perform no reads or writes.
"""

from datetime import datetime
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.application import pause_decisions_compatibility, stored_state
from pinboard.application.amendment_supersessions import AmendmentSupersessionPayload
from pinboard.domain import decision_models, work_models
from pinboard.domain.history import CanonicalLine, RecordText
from pinboard.domain.identifiers import AttemptId, DecisionId, HistoryId, WorkItemId

type Identity = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
type PositiveInt = Annotated[int, msgspec.Meta(ge=1)]


PAUSE_DECISIONS_SCHEMA = "pinboard-pause-decisions/v2"
CIRCUIT_BREAKER_PAUSE_SCHEMA = "pinboard-pause-decisions/v3"


type ConflictLocators = Annotated[tuple[CanonicalLine, ...], msgspec.Meta(min_length=1)]


class _DecisionFields(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision_id: Identity
    question: RecordText
    options: Annotated[tuple[RecordText, ...], msgspec.Meta(min_length=1)]
    recommendation: RecordText
    unblocks: RecordText
    deferral_cost: RecordText


def _validate_provenance(
    decision: _DecisionFields,
    stop_kind: str,
    locators: ConflictLocators,
    minima: tuple[int, int],
) -> None:
    minimum_locators, minimum_options = minima
    if len(set(decision.options)) != len(decision.options):
        raise ValueError(f"Decision '{decision.decision_id}' options must be unique.")
    if len(decision.options) < minimum_options:
        raise ValueError(
            f"Decision '{decision.decision_id}' options must contain at least {minimum_options} choices for {stop_kind}."
        )
    if decision.recommendation not in decision.options:
        raise ValueError(f"Decision '{decision.decision_id}' recommendation must name one option.")
    if len(set(locators)) != len(locators):
        raise ValueError(f"Decision '{decision.decision_id}' conflicting_authorities must be unique.")
    if len(locators) < minimum_locators:
        raise ValueError(
            f"Decision '{decision.decision_id}' conflicting_authorities must contain at least {minimum_locators} locators "
            f"for {stop_kind}."
        )


class PauseDecisionV2(_DecisionFields, frozen=True, forbid_unknown_fields=True):
    stop_kind: pause_decisions_compatibility.PauseStopKind
    conflicting_authorities: ConflictLocators

    def __post_init__(self) -> None:
        _validate_provenance(
            self, self.stop_kind.value, self.conflicting_authorities, self.stop_kind.minimum_provenance()
        )


class PauseDecisionV3(_DecisionFields, frozen=True, forbid_unknown_fields=True):
    stop_kind: work_models.PauseStopKind
    conflicting_authorities: ConflictLocators

    def __post_init__(self) -> None:
        released_kind = _v2_stop_kind(self.stop_kind)
        minima = (1, 1) if released_kind is None else released_kind.minimum_provenance()
        _validate_provenance(self, self.stop_kind.value, self.conflicting_authorities, minima)


def _v2_stop_kind(kind: work_models.PauseStopKind) -> pause_decisions_compatibility.PauseStopKind | None:
    """Convert to the frozen v2 vocabulary when it can represent this kind."""
    match kind:
        case (
            work_models.PauseStopKind.PRODUCT_TRADEOFF
            | work_models.PauseStopKind.BRIEF_OR_CONTRACT_AMENDMENT
            | work_models.PauseStopKind.SCOPE_EXPANSION
            | work_models.PauseStopKind.EXTERNAL_CEILING
        ):
            return pause_decisions_compatibility.PauseStopKind(kind.value)
        case work_models.PauseStopKind.REVIEW_LOOP_CIRCUIT_BREAKER:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _current_stop_kind(
    kind: pause_decisions_compatibility.PauseStopKind | work_models.PauseStopKind,
) -> work_models.PauseStopKind:
    if isinstance(kind, pause_decisions_compatibility.PauseStopKind):
        return work_models.PauseStopKind(kind.value)
    return kind


def _require_unique_decision_ids(decisions: tuple[PauseDecisionV2 | PauseDecisionV3, ...]) -> None:
    identities = tuple(decision.decision_id for decision in decisions)
    if len(set(identities)) != len(identities):
        raise ValueError("Pause decision IDs must be unique.")


class PauseDecisionsV2Input(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-pause-decisions/v2"]
    reason: RecordText
    decisions: Annotated[tuple[PauseDecisionV2, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        _require_unique_decision_ids(self.decisions)


class PauseDecisionsV3Input(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-pause-decisions/v3"]
    reason: RecordText
    decisions: Annotated[
        tuple[PauseDecisionV3, ...],
        msgspec.Meta(
            min_length=1,
            extra_json_schema={
                "contains": {
                    "properties": {"stop_kind": {"const": work_models.PauseStopKind.REVIEW_LOOP_CIRCUIT_BREAKER.value}}
                }
            },
        ),
    ]

    def __post_init__(self) -> None:
        _require_unique_decision_ids(self.decisions)
        if not any(row.stop_kind is work_models.PauseStopKind.REVIEW_LOOP_CIRCUIT_BREAKER for row in self.decisions):
            raise ValueError("Structured pause v3 requires a review-loop-circuit-breaker decision.")


type CurrentPausePayload = PauseDecisionsV2Input | PauseDecisionsV3Input
type PauseReceipt = CurrentPausePayload | pause_decisions_compatibility.PauseDecisionsInput


class DecisionAnswer(msgspec.Struct, tag="answer", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    decision_id: Identity
    human_decision: RecordText


class DecisionDeferral(msgspec.Struct, tag="defer", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    decision_id: Identity
    human_decision: RecordText
    reopen_condition: RecordText


type DecisionResolution = DecisionAnswer | DecisionDeferral


def _require_unique_resolutions(resolutions: tuple[DecisionResolution, ...]) -> None:
    identities = tuple(resolution.decision_id for resolution in resolutions)
    if len(set(identities)) != len(identities):
        raise ValueError("Resolution decision IDs must be unique.")


class ResolveDecisionsInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-resolve-pause-decisions/v1"]
    brief_artifact_ref_id: PositiveInt | None
    resolutions: Annotated[tuple[DecisionResolution, ...], msgspec.Meta(min_length=1)]
    supersessions: tuple[AmendmentSupersessionPayload, ...] = ()

    def __post_init__(self) -> None:
        _require_unique_resolutions(self.resolutions)


class ResolvedDecisionsReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-resolved-pause-decisions/v1"]
    pause_history_id: PositiveInt
    resolutions: Annotated[tuple[DecisionResolution, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        _require_unique_resolutions(self.resolutions)


REVISED_RESUME_SCHEMA = "pinboard-revised-resume/v1"
SAME_BRIEF_RESUME_SCHEMA = "pinboard-same-brief-resume/v1"


class AttemptResumeReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-revised-resume/v1", "pinboard-same-brief-resume/v1"]
    brief_artifact_ref_id: PositiveInt
    pause_resolution: ResolvedDecisionsReceipt | None


def _require_canonical_resume(
    receipt: stored_state.StoredTransitionReceipt, payload: AttemptResumeReceipt | ResolvedDecisionsReceipt
) -> None:
    if (
        receipt.action_kind != decision_models.ActionKind.RESUME
        or receipt.input_schema != payload.schema
        or msgspec.json.encode(payload, order="sorted") != bytes(receipt.input_payload)
    ):
        raise ValueError(f"Resume receipt {receipt.history_id} is not canonical.")


def read_bound_resume(receipt: stored_state.StoredTransitionReceipt) -> AttemptResumeReceipt:
    """Decode a stored resume that records its brief and optional structured resolution."""
    payload = msgspec.json.decode(bytes(receipt.input_payload), type=AttemptResumeReceipt)
    _require_canonical_resume(receipt, payload)
    return payload


def read_resume_resolution(receipt: stored_state.StoredTransitionReceipt) -> ResolvedDecisionsReceipt | None:
    """Decode a resume receipt and its optional pause resolution at the stored input boundary."""
    match receipt.input_schema:
        case "pinboard-revised-resume/v1" | "pinboard-same-brief-resume/v1":
            return read_bound_resume(receipt).pause_resolution
        case "pinboard-resolved-pause-decisions/v1":
            payload = msgspec.json.decode(bytes(receipt.input_payload), type=ResolvedDecisionsReceipt)
        case _:
            return None
    _require_canonical_resume(receipt, payload)
    return payload


def read_pause_receipt(receipt: stored_state.StoredTransitionReceipt) -> PauseReceipt | None:
    """Read a structured pause from its exact schema and canonical bytes."""
    content = receipt.input_payload
    if receipt.input_schema == pause_decisions_compatibility.SCHEMA:
        payload = msgspec.json.decode(content, type=pause_decisions_compatibility.PauseDecisionsInput)
    elif receipt.input_schema == PAUSE_DECISIONS_SCHEMA:
        payload = msgspec.json.decode(content, type=PauseDecisionsV2Input)
    elif receipt.input_schema == CIRCUIT_BREAKER_PAUSE_SCHEMA:
        payload = msgspec.json.decode(content, type=PauseDecisionsV3Input)
    else:
        return None
    if (
        receipt.action_kind != decision_models.ActionKind.PAUSE
        or msgspec.json.encode(payload, order="sorted") != content
    ):
        raise ValueError(f"Decision batch pause receipt {receipt.history_id} is not canonical.")
    return payload


class HistoricalDecisionView(_DecisionFields, frozen=True, forbid_unknown_fields=True):
    """A v1 handoff exposes only the recorded question and choices."""


class CurrentDecisionView(_DecisionFields, frozen=True, forbid_unknown_fields=True):
    """A structured handoff with the recorded stop kind and authority locators."""

    stop_kind: work_models.PauseStopKind
    conflicting_authorities: ConflictLocators


type DecisionView = HistoricalDecisionView | CurrentDecisionView


class DecisionViews(tuple[DecisionView, ...]):
    """Encode as a JSON array, with separately generated schemas for the untagged items."""

    __slots__ = ()


def decisions_for_handoff(payload: PauseReceipt) -> DecisionViews:
    match payload:
        case pause_decisions_compatibility.PauseDecisionsInput():
            return DecisionViews(
                HistoricalDecisionView(
                    decision.decision_id,
                    decision.question,
                    decision.options,
                    decision.recommendation,
                    decision.unblocks,
                    decision.deferral_cost,
                )
                for decision in payload.decisions
            )
        case PauseDecisionsV2Input() | PauseDecisionsV3Input():
            return DecisionViews(
                CurrentDecisionView(
                    decision.decision_id,
                    decision.question,
                    decision.options,
                    decision.recommendation,
                    decision.unblocks,
                    decision.deferral_cost,
                    _current_stop_kind(decision.stop_kind),
                    decision.conflicting_authorities,
                )
                for decision in payload.decisions
            )
        case _ as unreachable:
            assert_never(unreachable)


class ResolutionView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    resume_history_id: PositiveInt
    resolved_at: datetime
    actor_task_id: str | None
    actor_host_id: str | None
    resolutions: tuple[DecisionResolution, ...]


class DecisionBatchView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pause_history_id: PositiveInt
    paused_at: datetime
    actor_task_id: str | None
    actor_host_id: str | None
    reason: RecordText
    decisions: DecisionViews
    resolution: ResolutionView | None


def decisions_from_payload(payload: CurrentPausePayload) -> work_models.DecisionBatchInput:
    return work_models.DecisionBatchInput(
        payload.reason,
        tuple(
            work_models.PauseDecision(
                DecisionId(decision.decision_id),
                decision.question,
                decision.options,
                decision.recommendation,
                decision.unblocks,
                decision.deferral_cost,
                _current_stop_kind(decision.stop_kind),
                decision.conflicting_authorities,
            )
            for decision in payload.decisions
        ),
    )


def resolutions_from_payload(resolutions: tuple[DecisionResolution, ...]) -> tuple[work_models.DecisionResolution, ...]:
    converted: list[work_models.DecisionResolution] = []
    for resolution in resolutions:
        match resolution:
            case DecisionAnswer(decision_id=identity, human_decision=words):
                converted.append(work_models.DecisionAnswer(DecisionId(identity), words))
            case DecisionDeferral(decision_id=identity, human_decision=words, reopen_condition=condition):
                converted.append(work_models.DecisionDeferral(DecisionId(identity), words, condition))
            case _ as unreachable:
                assert_never(unreachable)
    return tuple(converted)


def _decision_fields(value: work_models.PauseDecision) -> tuple[str, str, tuple[str, ...], str, str, str]:
    return (
        str(value.decision_id),
        value.question,
        value.options,
        value.recommendation,
        value.unblocks,
        value.deferral_cost,
    )


def encode_pause_receipt(value: work_models.DecisionBatchInput) -> tuple[str, work_models.CanonicalJson]:
    """Choose one canonical label and payload together at the receipt boundary."""
    payload: CurrentPausePayload
    ordinary: list[PauseDecisionV2] = []
    for row in value.decisions:
        kind = _v2_stop_kind(row.stop_kind)
        if kind is None:
            payload = PauseDecisionsV3Input(
                CIRCUIT_BREAKER_PAUSE_SCHEMA,
                value.reason,
                tuple(
                    PauseDecisionV3(*_decision_fields(decision), decision.stop_kind, decision.conflicting_authorities)
                    for decision in value.decisions
                ),
            )
            break
        ordinary.append(PauseDecisionV2(*_decision_fields(row), kind, row.conflicting_authorities))
    else:
        payload = PauseDecisionsV2Input(PAUSE_DECISIONS_SCHEMA, value.reason, tuple(ordinary))
    return payload.schema, work_models.CanonicalJson(msgspec.json.encode(payload, order="sorted"))


def resolution_payload(value: work_models.ResolvedPauseDecisions) -> ResolvedDecisionsReceipt:
    resolutions: list[DecisionResolution] = []
    for resolution in value.resolutions:
        match resolution:
            case work_models.DecisionAnswer(decision_id=identity, human_decision=words):
                resolutions.append(DecisionAnswer(str(identity), words))
            case work_models.DecisionDeferral(decision_id=identity, human_decision=words, reopen_condition=condition):
                resolutions.append(DecisionDeferral(str(identity), words, condition))
            case _ as unreachable:
                assert_never(unreachable)
    return ResolvedDecisionsReceipt(
        "pinboard-resolved-pause-decisions/v1", int(value.pause_history_id), tuple(resolutions)
    )


def is_pending(view: DecisionBatchView | None) -> bool:
    """Return True only when a recorded decision batch has not yet been resolved."""
    return view is not None and view.resolution is None


def pending_batch(attempt_id: AttemptId, view: DecisionBatchView) -> work_models.PendingDecisionBatch | None:
    if not is_pending(view):
        return None
    return work_models.PendingDecisionBatch(
        attempt_id,
        HistoryId(view.pause_history_id),
        tuple(DecisionId(row.decision_id) for row in view.decisions),
    )


def project_batch(
    reference: stored_state.DecisionBatchReference,
    pause: stored_state.StoredTransitionReceipt,
    resume: stored_state.StoredTransitionReceipt | None,
    item_id: WorkItemId,
) -> DecisionBatchView:
    """Decode and correlate persisted receipt facts; invalid stored relationships raise ValueError."""
    return project_batch_with_resolution(
        reference, pause, resume, item_id, None if resume is None else read_resume_resolution(resume)
    )


def project_batch_with_resolution(
    reference: stored_state.DecisionBatchReference,
    pause: stored_state.StoredTransitionReceipt,
    resume: stored_state.StoredTransitionReceipt | None,
    item_id: WorkItemId,
    resolved: ResolvedDecisionsReceipt | None,
) -> DecisionBatchView:
    if (payload := read_pause_receipt(pause)) is None:
        raise ValueError(f"Decision batch for '{reference.attempt_id}' does not name a structured pause receipt.")
    return _project_batch(reference, pause, payload, resume, item_id, resolved)


def _project_batch(
    reference: stored_state.DecisionBatchReference,
    pause: stored_state.StoredTransitionReceipt,
    payload: PauseReceipt,
    resume: stored_state.StoredTransitionReceipt | None,
    item_id: WorkItemId,
    resolved: ResolvedDecisionsReceipt | None,
) -> DecisionBatchView:
    if pause.history_id != reference.pause_history_id or pause.subject_id != reference.attempt_id:
        raise ValueError(f"Decision batch for '{reference.attempt_id}' does not name its structured pause receipt.")
    resolution = None
    if reference.resume_history_id is not None:
        if (
            resume is None
            or resume.history_id != reference.resume_history_id
            or resume.subject_id != item_id
            or resume.action_kind != decision_models.ActionKind.RESUME
            or resume.history_id <= pause.history_id
        ):
            raise ValueError(f"Decision batch for '{reference.attempt_id}' does not name its resolving resume receipt.")
        if (
            resolved is None
            or resolved.pause_history_id != pause.history_id
            or {row.decision_id for row in resolved.resolutions} != {row.decision_id for row in payload.decisions}
        ):
            raise ValueError(f"Resume receipt {resume.history_id} does not resolve exactly pause {pause.history_id}.")
        resolution = ResolutionView(
            int(resume.history_id),
            resume.committed_at,
            resume.actor_task_id,
            resume.actor_host_id,
            resolved.resolutions,
        )
    elif resume is not None:
        raise ValueError("A pending decision batch cannot name a resume receipt.")
    return DecisionBatchView(
        int(pause.history_id),
        pause.committed_at,
        pause.actor_task_id,
        pause.actor_host_id,
        payload.reason,
        decisions_for_handoff(payload),
        resolution,
    )


def batches_from_state(state: stored_state.StoredWorkState) -> dict[AttemptId, DecisionBatchView]:
    receipts = {receipt.history_id: receipt for receipt in state.transition_receipts}
    items = {attempt.attempt_id: attempt.item_id for attempt in state.lifecycle.attempts}
    return {
        reference.attempt_id: project_batch(
            reference,
            receipts[reference.pause_history_id],
            None if reference.resume_history_id is None else receipts[reference.resume_history_id],
            items[reference.attempt_id],
        )
        for reference in state.lifecycle.decision_batch_references
    }


def validate_batch_history(
    lifecycle: stored_state.LifecycleRecords, receipts: tuple[stored_state.StoredTransitionReceipt, ...]
) -> None:
    """Validate complete retained receipt history against its latest-reference projection; defects raise ValueError."""
    attempts = {attempt.attempt_id: attempt for attempt in lifecycle.attempts}
    pauses: dict[HistoryId, tuple[stored_state.StoredTransitionReceipt, PauseReceipt]] = {}
    expected: dict[AttemptId, stored_state.DecisionBatchReference] = {}
    for receipt in receipts:
        if (payload := read_pause_receipt(receipt)) is not None:
            attempt_id = AttemptId(receipt.subject_id)
            attempt = attempts[attempt_id]
            reference = stored_state.DecisionBatchReference(attempt_id, receipt.history_id, None)
            _project_batch(reference, receipt, payload, None, attempt.item_id, None)
            if (previous := expected.get(attempt_id)) is not None and previous.resume_history_id is None:
                raise ValueError(f"Attempt '{attempt_id}' replaced an unresolved decision batch.")
            pauses[receipt.history_id] = (receipt, payload)
            expected[attempt_id] = reference
        elif (resolved := read_resume_resolution(receipt)) is not None:
            pause, payload = pauses[HistoryId(resolved.pause_history_id)]
            attempt_id = AttemptId(pause.subject_id)
            previous = expected[attempt_id]
            if previous.pause_history_id != pause.history_id or previous.resume_history_id is not None:
                raise ValueError(f"Resume receipt {receipt.history_id} does not resolve the current pending batch.")
            reference = stored_state.DecisionBatchReference(attempt_id, pause.history_id, receipt.history_id)
            _project_batch(reference, pause, payload, receipt, attempts[attempt_id].item_id, resolved)
            expected[attempt_id] = reference
    actual = {reference.attempt_id: reference for reference in lifecycle.decision_batch_references}
    if len(actual) != len(lifecycle.decision_batch_references) or actual != expected:
        raise ValueError("Latest decision-batch references do not match retained pause and resume receipts.")
