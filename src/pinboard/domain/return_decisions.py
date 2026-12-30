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
    pause_reason: str | None
    return_facts: tuple[FailureFact, ...]
    observed: tuple[FailureFact, ...]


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
    if assessment.pause_reason is not None and approval is None:
        return _refuse(
            history,
            f"{assessment.pause_reason}\n\n"
            f"Protected candidate `{candidate}`, subject revision `{review.subject_revision}`. "
            "Link the current review and result. Before asking the human, commission one fresh read-only "
            "Architect Audit subagent as the return-for-correction procedure describes. "
            "Keep the trigger separate from the audit's technical findings. State the user or "
            "product consequence in 1 to 2 plain sentences. Give the exact file:line of the current finding and the "
            "count of remaining matching siblings (0, or N with each location). Give the viable options, their "
            "consequences and the audit's recommendation. Consider one bounded return, descope, bound or waive "
            "the remaining finding, or redesign. Give one line per round through the current review using "
            "the recorded headlines, receipt IDs, current independent review and verified evidence. Identify "
            "unavailable historical reasons. Separate the current blocker from what already passed. If the audit "
            "could not be launched, say that it did not run and why, and give the options without a recommendation.\n\n"
            "Lead the human handoff and recorded pause reason with the observed trigger above. Pause this project "
            "review with a structured v3 decision_batch using stop_kind='review-loop-circuit-breaker'. "
            "Keep the protected candidate and record the selected return evidence. After the human answers, "
            "resume with the same brief. To continue corrections, rediscover the fresh return-for-correction "
            "action and supply human_continue for that subject revision and the exact protected candidate. "
            "If the answer changes the accepted definition, use stale-definition rebind-attempt after resume. "
            "Follow existing scope authority for any scope change.",
            assessment.observed,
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
    pause_reason = (
        f"Correction return #{number} requires human approval because " + " and ".join(explanations) + "."
        if explanations
        else None
    )
    pause_facts = () if pause_reason is None else (FailureFact("pause_reason", pause_reason),)
    return_facts = (
        FailureFact("return_kind", "defect-return"),
        FailureFact("checkpoint_return_number", number),
        *(FailureFact("repeated_path", path) for path in history.repeated_paths),
        *(() if repeated_owner is None else (FailureFact("repeated_consolidation_owner", repeated_owner),)),
        FailureFact("candidate_ready_reviewed", history.ready_reviewed),
    )
    round_facts = tuple(fact for number, row in enumerate(history.rounds, 1) for fact in _round_facts(number, row))
    return CorrectionReturnAssessment(
        number,
        pause_reason,
        return_facts,
        (*pause_facts, *return_facts, *loop_facts, *round_facts),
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
