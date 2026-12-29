"""Decide whether an attempt can bind a replacement brief and Git base, including a base sync that leaves review."""

from dataclasses import dataclass, replace
from typing import Literal, assert_never

from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CandidateId, HistoryId
from pinboard.domain.ledger import LedgerSnapshot

BASE_SYNC_ROUTE = (
    "publish a new-base brief that keeps the agreed work, obtain any required independent brief review, "
    "use rebind-attempt from review, then submit-review and obtain fresh full candidate review"
)
EARLY_BASE_SYNC_GUIDANCE = (
    "For a combined early continuation, keep the trusted brief base and the same early landing endpoints. "
    "Rebind from review with early_landing and the refreshed followup_preimage, then resubmit for full review."
)
type RebindDecisionCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
    DecisionFailureCode.ATTEMPT_NOT_FOUND,
    DecisionFailureCode.ITEM_DEFINITION_STALE,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]


@dataclass(frozen=True, slots=True)
class PreparedRebind:
    change: decision_models.RebindAttemptChange
    carried_pause_reason: str | None


@dataclass(frozen=True, slots=True)
class _RebindSource:
    """The lifecycle state a rebind leaves, the state it reaches and the protected candidate it clears."""

    before: work_models.AttemptState
    after: work_models.AttemptState
    cleared_candidate: CandidateId | None


def check_amendment_supersessions(
    attempt: work_models.AttemptRecord | None,
    replacement: ArtifactRefId | None,
    supersessions: tuple[work_models.AmendmentSupersession, ...],
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    if not supersessions:
        return None
    if attempt is None or replacement is None or replacement == attempt.brief_artifact_ref_id:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Superseding amendments requires replacing this attempt's accepted brief.",
            None,
        )
    seen: set[HistoryId] = set()
    current = frozenset(attempt.current_amendment_ids)
    for value in supersessions:
        if value.history_id in seen:
            message = f"Amendment history {value.history_id} was selected more than once."
        elif value.history_id not in current:
            message = f"Amendment history {value.history_id} is not a current approval on attempt '{attempt.attempt}'."
        elif "\x00" in value.human_decision or not value.human_decision.strip():
            message = (
                "Provide the human's exact superseding words without NUL characters in "
                f"supersessions.human_decision for amendment history {value.history_id}."
            )
        else:
            seen.add(value.history_id)
            continue
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"{message} Read current approvals with pinboard_attempt_inspect before selecting supersessions.",
            None,
        )
    return None


def base_sync_unavailable(
    snapshot: LedgerSnapshot, attempt_id: AttemptId
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Name the ledger fact that stops a review-state attempt from syncing its base."""

    item = snapshot.work_item_for_attempt(attempt_id)
    attempt = snapshot.attempt(attempt_id)
    if item is None or attempt is None or item.state != work_models.WorkState.REVIEW:
        return None
    if attempt.state != work_models.AttemptState.REVIEW or attempt.protected_candidate_revision is None:
        return _base_sync_refusal("A base sync from review requires the exact protected candidate.", ())
    definition = snapshot.definition(item.work_item_id)
    if definition is None or (definition.revision, definition.digest) != (
        attempt.accepted_scope_revision,
        attempt.accepted_scope_digest,
    ):
        return _base_sync_refusal(
            "A base sync keeps the agreed work, but the item definition changed after this attempt accepted it. "
            "Use return-for-correction before binding the revised definition.",
            (
                FailureMismatch(
                    "accepted_scope_revision",
                    None if definition is None else definition.revision,
                    attempt.accepted_scope_revision,
                ),
            ),
        )
    replacement = snapshot.unresolved_replacement(item.work_item_id)
    if replacement is not None:
        return _base_sync_refusal(
            f"Item '{item.work_item_id}' has an unresolved planned replacement by '{replacement.replacement_item}'; "
            "resolve it before syncing the base.",
            (),
        )
    return None


def _validate_base_sync(
    command: decision_models.RebindAttemptCommand, attempt: work_models.AttemptRecord
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Require the adapter's proof for this exact protected review and a proven move between two base commits."""

    proof = command.base_sync
    if proof is None:
        return _base_sync_refusal(
            "Only an active or paused attempt, or a ready-reviewed candidate syncing its base, can be rebound.", ()
        )
    if (proof.candidate, proof.reviewed_brief_ref_id, proof.replacement_brief_ref_id) != (
        attempt.protected_candidate_revision,
        attempt.brief_artifact_ref_id,
        command.value.brief_artifact_ref_id,
    ):
        return _base_sync_refusal(
            "The observed ready review does not cover the current protected candidate and brief.",
            (FailureMismatch("candidate", attempt.protected_candidate_revision, proof.candidate),),
        )
    early = command.early_continuation
    if proof.previous_followup_preimage is not None:
        if early is None or early.landing.followup_preimage == proof.previous_followup_preimage:
            return _base_sync_refusal(
                f"The reviewed follow-up preimage '{proof.previous_followup_preimage}' must move to sync this base. "
                f"{EARLY_BASE_SYNC_GUIDANCE} Use return-for-correction when the candidate content needs correction.",
                (),
            )
        return None
    if early is not None:
        return _base_sync_refusal(
            "Binding a new early continuation from review requires return-for-correction before rebind.",
            (),
        )
    commits = command.base_commits
    if commits is None:
        return _base_sync_refusal(
            f"The replacement base '{command.value.base_revision}' does not name a local commit. Fetch the target if "
            "the commit is missing, or publish a brief that names the exact target commit, then select this rebind "
            "again.",
            (),
        )
    if commits.previous_commit_id is None:
        return _base_sync_refusal(
            "A base sync requires the exact commit bound to the reviewed base, and accepted history does not establish "
            "it. Use return-for-correction, then rebind to the exact target commit.",
            (),
        )
    if commits.previous_commit_id == commits.accepted_commit_id:
        return _base_sync_refusal(
            f"The replacement brief names the reviewed base commit '{commits.previous_commit_id}', so there is no base "
            "move to sync. Use return-for-correction when the candidate content needs correction.",
            (),
        )
    return None


def _base_sync_refusal(
    message: str, mismatches: tuple[FailureMismatch, ...]
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        message,
        FailureDetails(
            observed=(),
            mismatches=mismatches,
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _definition_stale(snapshot: LedgerSnapshot, item: work_models.WorkItem, attempt: work_models.AttemptRecord) -> bool:
    definition = snapshot.definition(item.work_item_id)
    return definition is not None and (definition.revision, definition.digest) != (
        attempt.accepted_scope_revision,
        attempt.accepted_scope_digest,
    )


def _unresolved_replacement_failure(
    snapshot: LedgerSnapshot, item: work_models.WorkItem
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    replacement = snapshot.unresolved_replacement(item.work_item_id)
    if replacement is None:
        return None
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Item '{item.work_item_id}' has an unresolved planned replacement by '{replacement.replacement_item}'; "
        "resolve it before rebinding.",
        None,
    )


def _select_paused_rebind_source(
    snapshot: LedgerSnapshot, item: work_models.WorkItem, attempt: work_models.AttemptRecord
) -> DecisionResult[_RebindSource, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    if attempt.protected_candidate_revision is None:
        return _RebindSource(work_models.AttemptState.PAUSED, work_models.AttemptState.PAUSED, None)
    if attempt.pending_decision_batch is not None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "A paused attempt with an unresolved decision batch cannot be rebound; resolve the batch via resume first.",
            None,
        )
    if not _definition_stale(snapshot, item, attempt):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "A paused attempt with a protected candidate cannot be rebound while the item definition is current; "
            "resume back to review first.",
            None,
        )
    if (failure := _unresolved_replacement_failure(snapshot, item)) is not None:
        return failure
    return _RebindSource(
        work_models.AttemptState.PAUSED,
        work_models.AttemptState.PAUSED,
        attempt.protected_candidate_revision,
    )


def _select_review_rebind_source(
    snapshot: LedgerSnapshot,
    command: decision_models.RebindAttemptCommand,
    item: work_models.WorkItem,
    attempt: work_models.AttemptRecord,
) -> DecisionResult[_RebindSource, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    if _definition_stale(snapshot, item, attempt):
        if attempt.protected_candidate_revision is None:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                "Rebinding from review requires the exact protected candidate.",
                None,
            )
        if (failure := _unresolved_replacement_failure(snapshot, item)) is not None:
            return failure
        return _RebindSource(
            work_models.AttemptState.REVIEW,
            work_models.AttemptState.ACTIVE,
            attempt.protected_candidate_revision,
        )
    if (failure := base_sync_unavailable(snapshot, attempt.attempt)) is not None:
        return failure
    if (failure := _validate_base_sync(command, attempt)) is not None:
        return failure
    return _RebindSource(
        work_models.AttemptState.REVIEW,
        work_models.AttemptState.ACTIVE,
        attempt.protected_candidate_revision,
    )


def _select_rebind_source(
    snapshot: LedgerSnapshot,
    command: decision_models.RebindAttemptCommand,
    item: work_models.WorkItem,
    attempt: work_models.AttemptRecord,
) -> DecisionResult[_RebindSource, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    match item.state:
        case work_models.WorkState.ACTIVE:
            source: _RebindSource | None = _RebindSource(
                work_models.AttemptState.ACTIVE, work_models.AttemptState.ACTIVE, None
            )
        case work_models.WorkState.PAUSED:
            selected = _select_paused_rebind_source(snapshot, item, attempt)
            if isinstance(selected, DecisionFailure):
                return selected
            source = selected
        case work_models.WorkState.REVIEW:
            selected = _select_review_rebind_source(snapshot, command, item, attempt)
            if isinstance(selected, DecisionFailure):
                return selected
            source = selected
        case work_models.WorkState.READY | work_models.WorkState.BLOCKED:
            source = None
        case _ as unreachable:
            assert_never(unreachable)
    if source is None or attempt.state != source.before:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Only an active or paused attempt, or a ready-reviewed candidate syncing its base, can be rebound.",
            None,
        )
    return source


def prepare_rebind(
    snapshot: LedgerSnapshot, command: decision_models.RebindAttemptCommand
) -> DecisionResult[PreparedRebind, RebindDecisionCode]:
    value = command.value
    attempt_id = command.action.capability.subject
    item = snapshot.work_item_for_attempt(attempt_id)
    attempt = snapshot.attempt(attempt_id)
    if item is None or attempt is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_NOT_FOUND, f"Attempt '{attempt_id}' does not exist.", None)
    source = _select_rebind_source(snapshot, command, item, attempt)
    if isinstance(source, DecisionFailure):
        return source
    definition = snapshot.definition(item.work_item_id)
    if definition is None or attempt.accepted_scope_revision is None or attempt.accepted_scope_digest is None:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has no accepted definition identity to replace.",
            None,
        )
    artifact = next(
        (candidate for candidate in snapshot.artifacts if candidate.artifact_ref_id == value.brief_artifact_ref_id),
        None,
    )
    if artifact is None or artifact.kind != work_models.ArtifactKind.BRIEF:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Rebinding requires one existing brief artifact reference.",
            None,
        )
    if (
        failure := check_amendment_supersessions(attempt, value.brief_artifact_ref_id, value.supersessions)
    ) is not None:
        return failure
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) > 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Rebinding cannot proceed when more than one attempt-authority record exists.",
            None,
        )
    authority_change = (
        None
        if not authorities
        else decision_models.AttemptAuthorityChange(
            authorities[0],
            replace(authorities[0], lease_id=None, generation=authorities[0].generation + 1),
        )
    )
    paused = source.before == work_models.AttemptState.PAUSED
    carried_unblocker = item.unblocker if paused else None
    if paused and carried_unblocker is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "The paused attempt records no current unblocker to carry forward.",
            None,
        )
    commits = command.base_commits
    if commits is not None and (commits.previous_revision, commits.accepted_revision) != (
        attempt.base_revision,
        value.base_revision,
    ):
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Rebind bases changed.", None)
    early = command.early_continuation
    selected = None if value.early_landing is None else value.early_landing.landing
    if (None if early is None else early.landing) != selected or (
        early is not None and value.base_revision != attempt.base_revision
    ):
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Early continuation binding changed.", None)
    return PreparedRebind(
        decision_models.RebindAttemptChange(
            item.work_item_id,
            attempt_id,
            source.before,
            source.after,
            source.cleared_candidate,
            value.branch,
            attempt.base_revision,
            value.base_revision,
            commits,
            early,
            value.brief_artifact_ref_id,
            definition.revision,
            definition.digest,
            authority_change,
            carried_unblocker,
            value.supersessions,
        ),
        attempt.pause_reason if paused else None,
    )
