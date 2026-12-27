"""Observe the proof that a ready-reviewed attempt can leave review only to sync its base."""

from typing import Literal

from pinboard.adapters import review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.application import agreed_work, ports, query_models, work_brief_models
from pinboard.domain import work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CandidateId


def has_ready_review(store: ports.WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId) -> bool:
    return not isinstance(
        review_operations.observe_commissioned_ready_review(store, artifacts, attempt_id), DecisionFailure
    )


def observe_base_sync(
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    attempt: query_models.NonterminalAttemptContextFacts,
    replacement_ref_id: ArtifactRefId,
    replacement: work_brief_models.AcceptedBrief,
) -> DecisionResult[
    work_models.BaseSyncProof | None,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    """Prove current ready review and unchanged agreed work; a rebind outside review needs no proof."""

    if attempt.state != work_models.AttemptState.REVIEW:
        return None
    ready = review_operations.observe_commissioned_ready_review(store, artifacts, attempt.attempt_id)
    if isinstance(ready, DecisionFailure):
        return _refuse(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"A base sync from review requires current ready review. {ready.message} Obtain that review, or use "
            "return-for-correction when the candidate needs correction.",
            (),
        )
    changed = agreed_work.changed_agreed_work(ready.brief, replacement)
    if changed:
        return _refuse(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"A base sync must keep the agreed work, but the replacement brief changes {', '.join(changed)}. "
            "Restore those fields, or use return-for-correction to change the agreed work.",
            tuple(FailureFact("changed_agreed_work", field) for field in changed),
        )
    return work_models.BaseSyncProof(
        CandidateId(ready.review.candidate), ready.brief_reference.artifact_ref_id, replacement_ref_id
    )


def _refuse[CodeT: DecisionFailureCode](
    code: CodeT, message: str, observed: tuple[FailureFact, ...]
) -> DecisionFailure[CodeT]:
    return DecisionFailure(
        code,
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
