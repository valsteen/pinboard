"""Decide whether a protected review can return for correction and prepare its authority fence."""

from dataclasses import dataclass, replace
from typing import Literal, assert_never

from pinboard.domain import decision_models, rebind_decisions, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import AttemptId, CandidateId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot

CONSOLIDATION_RETURN_NUMBER = 2
ESCALATION_RETURN_NUMBER = 4


@dataclass(frozen=True, slots=True)
class CorrectionReturnAssessment:
    number: int
    trigger_explanations: tuple[str, ...]
    return_facts: tuple[FailureFact, ...]
    loop_facts: tuple[FailureFact, ...]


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
    history = value.return_history
    assessment = assess_correction_return(history, value.consolidation_decision)
    approval = value.human_continue
    if assessment.trigger_explanations and approval is None:
        return _refuse(
            history,
            "**Architect**\n\n"
            "Before asking the human, commission one fresh read-only Architect Audit subagent as the "
            "return-for-correction procedure describes, then present its result in this order. State the user or "
            "product consequence in 1 to 2 plain sentences. Give the exact file:line of the current finding and the "
            "count of remaining matching siblings (0, or N with each location). Give three options, their "
            "consequences and the audit's recommendation. Continue with this one bounded return, descope, bound or "
            "waive the remaining finding, or redesign. Then give one line per round through the current review using "
            "the recorded headlines, receipt IDs, current independent review and verified evidence. Identify "
            "unavailable historical reasons. Separate the current blocker from what already passed. If the audit "
            "could not be launched, say that it did not run and why, and give the options without a recommendation.\n\n"
            "**Process metadata**\n\n"
            f"Pinboard suspects a review loop at checkpoint return #{assessment.number}. "
            f"Exact trigger evidence includes {', '.join(assessment.trigger_explanations)}. "
            f"Protected candidate `{candidate}`, `subject_revision` `{review.subject_revision}`. "
            "Link the current review and result. State this block once immediately before asking the human to decide. "
            "State the triggers and governing rule only here. Keep process metadata out of the technical findings. "
            "Leave the review protected pending the decision. Pause this review attempt with a structured "
            "decision_batch so ledger state and hooks reflect the human wait. After the human answers, resume back to "
            "review and rediscover the fresh post-resume return-for-correction action (subject_revision advances on "
            "pause and resume) before supplying human_continue for approval of this exact protected review. If the "
            "human chose descope or redesign, revise the item definition and use stale-definition rebind-attempt "
            "instead. Follow existing scope authority for any scope change.",
            assessment.return_facts + assessment.loop_facts,
        )
    if approval is not None and (
        approval.attempt_id != review.subject
        or approval.subject_revision != review.subject_revision
        or approval.candidate != candidate
    ):
        return _refuse(
            history,
            "human_continue must match the attempt, subject_revision and exact protected candidate.",
            assessment.return_facts,
        )
    if assessment.number >= CONSOLIDATION_RETURN_NUMBER and value.consolidation_decision is None:
        message = (
            f"Correction return #{assessment.number} in the current checkpoint is a defect return. "
            "Repeated correction returns require an explicit consolidation_decision "
            "(kind='consolidate' with seam and target_owner, or kind='patch-forward' with reason)."
        )
        if value.return_history.diagnostic_summary:
            message = f"{message} {value.return_history.diagnostic_summary}"
        return _refuse(history, message, assessment.return_facts)
    return None


def assess_correction_return(
    history: work_models.CorrectionReturnHistory, proposed: work_models.ReturnConsolidationDecision | None
) -> CorrectionReturnAssessment:
    """Derive the same loop evidence for an exact proposed read and a transition refusal."""

    number = len(history.rounds) + 1
    explanations: list[str] = []
    loop_facts: list[FailureFact] = []
    if number >= ESCALATION_RETURN_NUMBER:
        explanations.append(f"the checkpoint ceiling starts at return #{ESCALATION_RETURN_NUMBER}")
        loop_facts.extend(
            (
                FailureFact("escalation_trigger", "checkpoint-ceiling"),
                FailureFact("checkpoint_ceiling_starts_at", ESCALATION_RETURN_NUMBER),
            )
        )
    if history.repeated_paths:
        paths = ", ".join(repr(path) for path in history.repeated_paths)
        explanations.append(f"both correction comparisons changed {paths}")
        loop_facts.append(FailureFact("escalation_trigger", "repeated-paths"))
    previous = history.rounds[-1].consolidation if history.rounds else None
    repeated_owner = None
    if (
        isinstance(previous, work_models.ConsolidateSeam)
        and isinstance(proposed, work_models.ConsolidateSeam)
        and previous.target_owner == proposed.target_owner
    ):
        repeated_owner = proposed.target_owner
        explanations.append(f"consecutive consolidation decisions target {repeated_owner!r}")
        loop_facts.append(FailureFact("escalation_trigger", "same-consolidation-owner"))
    return CorrectionReturnAssessment(
        number,
        tuple(explanations),
        (
            FailureFact("return_kind", "defect-return"),
            FailureFact("checkpoint_return_number", number),
            *(FailureFact("repeated_path", path) for path in history.repeated_paths),
            *(() if repeated_owner is None else (FailureFact("repeated_consolidation_owner", repeated_owner),)),
            FailureFact("candidate_ready_reviewed", history.ready_reviewed),
        ),
        (*loop_facts, *(fact for n, round_ in enumerate(history.rounds, 1) for fact in _round_facts(n, round_))),
    )


def _round_facts(number: int, completed: work_models.CommittedCorrectionReturn) -> tuple[FailureFact, ...]:
    consolidation: tuple[FailureFact, ...]
    match completed.consolidation:
        case work_models.ConsolidateSeam(target_owner=owner):
            consolidation = (
                FailureFact("round_consolidation", "consolidate"),
                FailureFact("round_consolidation_owner", owner),
            )
        case work_models.PatchForwardJustified():
            consolidation = (FailureFact("round_consolidation", "patch-forward"),)
        case "unavailable" | None as state:
            consolidation = (FailureFact("round_consolidation", state),)
        case _ as unreachable:
            assert_never(unreachable)
    return (
        FailureFact("round_number", number),
        FailureFact("round_history_id", int(completed.history_id)),
        FailureFact("round_reason_headline", completed.reason_headline),
        *consolidation,
    )


def _refuse(
    history: work_models.CorrectionReturnHistory, message: str, observed: tuple[FailureFact, ...]
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    """Refuse with the facts that identify this defect return and, for ready work, the base-sync alternative."""

    if history.ready_reviewed:
        message = (
            f"{message} Current ready review covers this candidate. If it only needs a new target base, do not return "
            f"it: use refresh-base where legal, otherwise {rebind_decisions.BASE_SYNC_ROUTE}. A base sync is not a "
            "defect return."
        )
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=observed,
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )
