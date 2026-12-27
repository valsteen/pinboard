"""Decide whether a protected review can return for correction and prepare its authority fence."""

from dataclasses import replace
from typing import Literal

from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    RetryDisposition,
)
from pinboard.domain.identifiers import AttemptId, CandidateId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot

CONSOLIDATION_RETURN_NUMBER = 2
ESCALATION_RETURN_NUMBER = 4


def prepare_review_return(
    snapshot: LedgerSnapshot, item_id: WorkItemId, command: decision_models.ReturnForCorrectionCommand
) -> DecisionResult[
    decision_models.ReviewReturnChange,
    Literal[DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    capability = command.action.capability
    attempt_id = capability.subject
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) != 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Returning a review requires exactly one current attempt-authority record to fence.",
            None,
        )
    attempt = snapshot.attempt(attempt_id)
    if attempt is None or (candidate := attempt.protected_candidate_revision) is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Returning a review requires the exact protected candidate.",
            None,
        )
    value = command.value
    if (failure := _validate_return_decisions(capability, candidate, value)) is not None:
        return failure
    authority = authorities[0]
    return decision_models.ReviewReturnChange(
        item_id,
        attempt_id,
        candidate,
        decision_models.AttemptAuthorityChange(
            authority, replace(authority, lease_id=None, generation=authority.generation + 1)
        ),
        value.reason,
        value.consolidation_decision,
        value.human_continue,
    )


def _validate_return_decisions(
    review: decision_models.MutationActionCapability[AttemptId],
    candidate: CandidateId,
    value: work_models.ReturnForCorrectionInput,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    proposed_return = value.return_history.committed_returns + 1
    triggers = _escalation_triggers(proposed_return, value)
    approval = value.human_continue
    if triggers and approval is None:
        return _refuse(
            f"Correction return #{proposed_return} requires a human decision because {', '.join(triggers)}. "
            "Ask the human to continue this exact protected review, descope, or redesign. "
            "Supply the human's exact approval in human_continue to continue this return only. "
            "Descope or redesign requires the existing scope approval before another correction."
        )
    if approval is not None and (
        approval.attempt_id != review.subject
        or approval.subject_revision != review.subject_revision
        or approval.candidate != candidate
    ):
        return _refuse("human_continue must match the attempt, subject_revision and exact protected candidate.")
    if proposed_return >= CONSOLIDATION_RETURN_NUMBER and value.consolidation_decision is None:
        message = (
            "Repeated correction returns require an explicit consolidation_decision "
            "(kind='consolidate' with seam and target_owner, or kind='patch-forward' with reason)."
        )
        if value.return_history.diagnostic_summary:
            message = f"{message} {value.return_history.diagnostic_summary}"
        return _refuse(message)
    return None


def _escalation_triggers(proposed_return: int, value: work_models.ReturnForCorrectionInput) -> tuple[str, ...]:
    triggers: list[str] = []
    if proposed_return >= ESCALATION_RETURN_NUMBER:
        triggers.append(f"the attempt-wide ceiling starts at return #{ESCALATION_RETURN_NUMBER}")
    if value.return_history.repeated_paths:
        paths = ", ".join(repr(path) for path in value.return_history.repeated_paths)
        triggers.append(f"both correction comparisons changed {paths}")
    previous = value.return_history.previous_decision
    proposed = value.consolidation_decision
    if (
        isinstance(previous, work_models.ConsolidateSeam)
        and isinstance(proposed, work_models.ConsolidateSeam)
        and previous.target_owner == proposed.target_owner
    ):
        triggers.append(f"consecutive consolidation decisions target {proposed.target_owner!r}")
    return tuple(triggers)


def _refuse(message: str) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=(),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )
