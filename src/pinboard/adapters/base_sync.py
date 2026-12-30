"""Observe the proof that a ready-reviewed attempt can leave review only to sync its base."""

from typing import Final, Literal, assert_never

from pinboard.adapters import review_operations
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.root import BaseAdvanceProblem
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

REFRESH_RECOVERY: Final = (
    "The ready-reviewed candidate can sync its base without a correction return. Use pinboard_brief_draft_export "
    "with the updated base_revision, an unused artifact_revision and any refreshed reviewed_authorities, and keep the "
    "agreed work. Use pinboard_brief_publish_file, obtain any required independent brief review, then use "
    "rebind-attempt from review, submit-review, and obtain fresh full candidate review."
)


def describe_base_advance_problem(problem: BaseAdvanceProblem, previous: str, accepted: str) -> str:
    """Name why refresh-base cannot move this ready-reviewed candidate, and the step that can."""

    match problem:
        case BaseAdvanceProblem.NEW_BASE_UNRESOLVED:
            return (
                f"new_base_revision '{accepted}' is not the full ID of a local commit. Fetch the target if the commit "
                "is missing, and supply its full commit ID."
            )
        case BaseAdvanceProblem.CURRENT_BASE_MISSING:
            return f"The current base commit '{previous}' is missing from this repository. {REFRESH_RECOVERY}"
        case BaseAdvanceProblem.UNMOVED:
            return "Base refresh requires a new_base_revision distinct from the current base commit."
        case BaseAdvanceProblem.NOT_DESCENDANT:
            return f"new_base_revision '{accepted}' does not descend from current base '{previous}'. {REFRESH_RECOVERY}"
        case _ as unreachable:
            assert_never(unreachable)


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
    """Prove current ready review and unchanged agreed work; stale-definition or non-review rebinds need no proof."""

    if attempt.state != work_models.AttemptState.REVIEW or (
        attempt.work_item.current_definition_revision,
        attempt.work_item.current_definition_digest,
    ) != (attempt.accepted_scope_revision, attempt.accepted_scope_digest):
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
    early = store.read_early_continuation(
        attempt.attempt_id,
        attempt.brief_artifact_ref_id,
        attempt.base_revision,
        snapshot_ref_id=ready.snapshot_reference.artifact_ref_id,
    )
    return work_models.BaseSyncProof(
        CandidateId(ready.review.candidate),
        ready.brief_reference.artifact_ref_id,
        replacement_ref_id,
        None if early is None else early.landing.followup_preimage,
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
