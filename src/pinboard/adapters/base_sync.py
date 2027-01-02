"""Observe the proof that a ready-reviewed attempt can leave review only to sync its base."""

from pathlib import Path
from typing import Final, Literal, assert_never

import msgspec

from pinboard.adapters import review_operations
from pinboard.adapters.files.root import BaseAdvanceProblem
from pinboard.application import (
    agreed_work,
    brief_review_lineage,
    ports,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.domain import decision_models, work_models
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
    "agreed work. Use pinboard_brief_publish_file and rebind-attempt from review, then read the current "
    "pinboard_brief_review status for any required independent brief review. Use submit-review and obtain fresh full candidate review."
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


def has_ready_review(work_root: Path, snapshot: ports.EvidenceSelectionSnapshot, attempt_id: AttemptId) -> bool:
    return not isinstance(
        review_operations.selected_commissioned_ready_review(work_root, snapshot, attempt_id), DecisionFailure
    )


def observe_base_sync(
    work_root: Path,
    store: ports.EvidenceSelectionSnapshot,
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
    ready = review_operations.selected_commissioned_ready_review(work_root, store, attempt.attempt_id)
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


def observe_rebind_review_evidence(
    store: ports.EvidenceSelectionSnapshot,
    command: decision_models.RebindAttemptCommand,
    replacement_ref: stored_state.ArtifactReference,
    replacement: work_brief_models.AcceptedBrief,
) -> brief_review_lineage.BaseSyncReviewEvidence | None:
    """Select the immutable prior review or the exact negative correction of a pending rebind."""
    commits = command.base_commits
    attempt = store.read_attempt_context(command.action.capability.subject)
    if (
        not isinstance(replacement, work_brief_models.WorkBrief)
        or not isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        or command.early_continuation is not None
        or commits is None
        or commits.previous_commit_id is None
        or attempt.work_item.route_facts is None
        or not attempt.work_item.route_facts.size_class.requires_cross_boundary_brief_review
        or (attempt.work_item.current_definition_revision, attempt.work_item.current_definition_digest)
        != (attempt.accepted_scope_revision, attempt.accepted_scope_digest)
    ):
        return None
    previous_ref = store.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
    if previous_ref is None or previous_ref.artifact_ref_id == replacement_ref.artifact_ref_id:
        return None
    previous = work_briefs.decode_canonical_accepted_brief(store.read(previous_ref))
    if not isinstance(previous, work_brief_models.WorkBrief):
        return None
    binding = attempt.brief_review_binding
    if (
        command.base_sync is not None
        and commits.previous_commit_id != commits.accepted_commit_id
        and binding is not None
    ):
        bound = brief_review_lineage.read_bound_review(store, previous_ref, previous, binding)
        if not isinstance(bound, brief_review_lineage.VerifiedBoundReview):
            return None
        prior_brief = brief_review_lineage.pin(previous_ref)
        prior_review = brief_review_lineage.pin(bound.reference)
        match brief_review_lineage.partition_review_scope(previous, replacement, prior_brief, prior_review):
            case brief_review_lineage.FullReviewScope():
                return None
            case brief_review_lineage.DeltaReviewScope():
                return brief_review_lineage.BaseSyncReviewEvidence(
                    "pinboard-base-sync-brief-review-evidence/v1",
                    previous.attempt_id,
                    brief_review_lineage.pin(replacement_ref),
                    prior_brief,
                    prior_review,
                    brief_review_lineage.pin(bound.reviewed_brief_reference),
                    binding.binding_kind,
                    brief_review_lineage.BaseSyncReviewMove(
                        previous.base_revision, commits.previous_commit_id, commits.accepted_commit_id
                    ),
                )
            case _ as unreachable:
                assert_never(unreachable)
    if (
        attempt.state != work_models.AttemptState.ACTIVE
        or binding is not None
        or commits.previous_commit_id != commits.accepted_commit_id
        or previous.base_revision != replacement.base_revision
    ):
        return None
    return _observe_corrected_review_evidence(
        store, attempt, previous_ref, previous, replacement_ref, replacement, commits.accepted_commit_id
    )


def _observe_corrected_review_evidence(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    previous_ref: stored_state.ArtifactReference,
    previous: work_brief_models.WorkBrief,
    replacement_ref: stored_state.ArtifactReference,
    replacement: work_brief_models.WorkBrief,
    base_commit: work_models.GitCommitId,
) -> brief_review_lineage.BaseSyncReviewEvidence | None:
    selected = work_briefs.read_brief_review_status(store, store, previous_ref.artifact_ref_id)
    if not isinstance(selected, work_brief_models.NeedsCorrectionEvidence):
        return None
    lineage = brief_review_lineage.current_review_lineage(store, attempt, previous_ref)
    if lineage is None:
        return None
    witness = brief_review_lineage.read_witness(lineage, lineage.read, previous_ref, previous)
    if witness is None:
        return None
    witness_ref, evidence = witness
    original_ref = lineage.read_artifact_reference_by_id(evidence.prior_brief.artifact_ref_id)
    if original_ref is None or brief_review_lineage.pin(original_ref) != evidence.prior_brief:
        return None
    original_bytes = lineage.read(original_ref)
    if original_bytes is None:
        return None
    original = work_briefs.decode_canonical_accepted_brief(original_bytes)
    if not isinstance(original, work_brief_models.WorkBrief):
        return None
    match brief_review_lineage.partition_review_scope(
        original, replacement, evidence.prior_brief, evidence.prior_review
    ):
        case brief_review_lineage.FullReviewScope():
            return None
        case brief_review_lineage.DeltaReviewScope():
            pass
        case _ as unreachable:
            assert_never(unreachable)
    match brief_review_lineage.review_scope(lineage, lineage.read, previous_ref, previous):
        case brief_review_lineage.FullReviewScope():
            return None
        case brief_review_lineage.DeltaReviewScope():
            return msgspec.structs.replace(
                evidence,
                replacement_brief=brief_review_lineage.pin(replacement_ref),
                origin=brief_review_lineage.BaseSyncReviewCorrection(
                    brief_review_lineage.pin(witness_ref),
                    brief_review_lineage.pin(previous_ref),
                    brief_review_lineage.pin(selected.reference),
                    base_commit,
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)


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
