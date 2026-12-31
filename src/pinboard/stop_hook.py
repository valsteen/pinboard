"""Read-only Pinboard Stop evaluation shared by native host adapters."""

import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from enum import Enum
from itertools import chain
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard import hook_reminders
from pinboard.adapters.files import root as git_root
from pinboard.application import decision_batches, queries, query_models, work_brief_models, work_briefs
from pinboard.domain import rebind_decisions, work_models
from pinboard.domain.identifiers import AttemptId, TaskId

_WAITING_STATEMENT_RE = re.compile(
    r"\b(?:"
    r"waiting\s+for\s+your"
    r"|awaiting\s+your"
    r"|your\s+call"
    r"|let\s+me\s+know"
    r"|please\s+confirm"
    r"|before\s+i\s+proceed"
    r"|ready\s+when\s+you\s+are"
    r"|need\s+your\s+(?:decision|approval|confirmation|input|go-ahead)"
    r"|(?:pausing|paused|stopping)\s+here\b"
    r")",
    re.IGNORECASE,
)


def read_stop_event[T: msgspec.Struct](event_type: type[T]) -> T | None:
    """Read one native Stop event and fail open on unavailable or malformed input."""
    if len(sys.argv) != 1:
        return None
    try:
        return msgspec.json.decode(sys.stdin.buffer.read(), type=event_type)
    except OSError, msgspec.DecodeError:
        return None


def evaluate_stop(checkout_dir: Path, caller: TaskId | None, message: str | None) -> str | None:
    if message is None or not message.strip():
        return None
    reply_requests_input = _ends_with_question_or_waiting(message)
    try:
        return _active_attempt_stop_reason(checkout_dir, caller, reply_requests_input)
    except Exception:
        # Host hooks have no diagnostic channel for failed board or Git observations.
        return None


def _ends_with_question_or_waiting(message: str) -> bool:
    return "?" in message or bool(_WAITING_STATEMENT_RE.search(message))


def _review_covers_current_candidate_and_head(
    reviewed_candidate: str,
    candidate_revision: str | None,
    head_revision: str | None,
    source_checkout: Path,
    is_attempt_checkout: bool,
) -> bool:
    if candidate_revision != reviewed_candidate:
        return False
    if reviewed_candidate.startswith("working-tree-state-sha256:"):
        if not is_attempt_checkout:
            return True
        return git_root.read_working_tree_candidate(source_checkout).identity == reviewed_candidate
    return head_revision is not None and reviewed_candidate == head_revision


def _attempt_stop_reason(
    item_id: str,
    checkpoint: hook_reminders.ReadableHookCheckpoint,
    head_revision: str | None,
    source_checkout: Path,
    attempt: query_models.ItemStatusAttempt,
    review: hook_reminders.HookReview,
    merge_readiness: query_models.MergeReadiness | None,
    is_attempt_checkout: bool,
    reply_requests_input: bool,
) -> str | None:
    match attempt.state:
        case work_models.AttemptState.ACTIVE:
            if decision_batches.is_pending(attempt.decision_batch) or attempt.pause_reason is not None:
                return None
            if review is hook_reminders.ReviewPhase.NEXT_CHECKPOINT:
                return (
                    f"Pinboard checkpoint accepted ({item_id} / {attempt.attempt_id} on {attempt.branch}). "
                    f"{hook_reminders.NEXT_CHECKPOINT_GUIDANCE}"
                )
            if reply_requests_input:
                return None
            return (
                f"Pinboard active work reminder ({item_id} / {attempt.attempt_id} on {attempt.branch}, "
                f"state '{attempt.state.value}'): no user decision is pending. Continue the next authorized step "
                "in this turn rather than stopping on a status report; if you genuinely need user input, ask an "
                "explicit question or state what you are waiting for."
            )
        case work_models.AttemptState.REVIEW:
            if decision_batches.is_pending(attempt.decision_batch):
                return None
            if isinstance(review, query_models.ReadyReviewVerdict) and _review_covers_current_candidate_and_head(
                review.candidate_revision,
                attempt.candidate_revision,
                head_revision,
                source_checkout,
                is_attempt_checkout,
            ):
                return _ready_review_stop_reason(
                    item_id, attempt, checkpoint, source_checkout, head_revision, merge_readiness, reply_requests_input
                )
            if reply_requests_input:
                return None
            return (
                f"Pinboard active work reminder ({item_id} / {attempt.attempt_id} on {attempt.branch}, "
                f"state '{attempt.state.value}'): no current ready candidate review covers the current candidate "
                "and HEAD. Continue the next authorized step in this turn rather than stopping on a status report; "
                "if you genuinely need user input, ask an explicit question or state what you are waiting for."
            )
        case work_models.AttemptState.PAUSED | work_models.AttemptState.BLOCKED | work_models.AttemptState.DONE:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _ready_review_stop_reason(
    item_id: str,
    attempt: query_models.ItemStatusAttempt,
    checkpoint: hook_reminders.ReadableHookCheckpoint,
    source_checkout: Path,
    head_revision: str | None,
    merge_readiness: query_models.MergeReadiness | None,
    reply_requests_input: bool,
) -> str | None:
    match checkpoint:
        case query_models.ContinuingCurrentCheckpoint():
            return (
                f"Pinboard continuing checkpoint ready ({item_id} / {attempt.attempt_id} on {attempt.branch}). "
                "Item authority covers accept-checkpoint and advancing to the next declared checkpoint "
                "in this turn. Continue unless an explicit hold, unresolved product or contract decision, "
                "or missing resource permission stops that step."
            )
        case query_models.TerminalCurrentCheckpoint() | query_models.FinalHumanStepsCurrentCheckpoint():
            if (
                reply_requests_input
                or head_revision is None
                or not isinstance(merge_readiness, query_models.ReadyReviewedMergeReadiness)
            ):
                return None
        case _ as unreachable:
            assert_never(unreachable)
    base_revision = merge_readiness.base_revision
    observation = git_root.observe_target_base_freshness(
        source_checkout, attempt_branch=attempt.branch, base_revision=base_revision, head_revision=head_revision
    )
    base_sync = f"sync the base: {rebind_decisions.BASE_SYNC_ROUTE}"
    route = f"With ready review of this candidate, {base_sync}. {rebind_decisions.EARLY_BASE_SYNC_GUIDANCE}"
    match observation:
        case git_root.TargetBaseUnknown() | git_root.TargetBaseCurrent():
            return None
        case git_root.TargetBaseLinearAdvance(ref=ref, revision=revision):
            movement = f"advanced to {revision} from reviewed base {base_revision}"
            # A ready working-tree identity covers a snapshot, even when its branch tip is known.
            if merge_readiness.candidate_revision == head_revision:
                route = (
                    "With single-range ready review of the prior commit, unchanged reviewed authorities, and a "
                    "clean resulting commit, use refresh-base and independent merge-delta review. Otherwise "
                    f"{base_sync}. {rebind_decisions.EARLY_BASE_SYNC_GUIDANCE}"
                )
        case git_root.TargetBaseDiverged(ref=ref, revision=revision):
            movement = f"diverged from reviewed base {base_revision} and now points to {revision}"
        case _ as unreachable:
            assert_never(unreachable)
    return (
        f"Pinboard target {ref} {movement}. Item authority covers syncing the attempt branch {attempt.branch}, "
        "inspecting conflict hunks, resolving non-ambiguous conflicts, and obtaining fresh review this turn. "
        f"{route} If conflict inspection reveals genuinely conflicting behaviors, ask an explicit question."
    )


def _branch_tip_landed(
    opened: hook_reminders.CheckoutStore, attempt: query_models.ItemStatusAttempt, tip: str, base_revision: str
) -> bool:
    with opened.store.evidence_snapshot() as snapshot:
        context = snapshot.read_attempt_context(AttemptId(attempt.attempt_id))
        early = (
            snapshot.read_early_continuation(
                context.attempt_id, context.brief_artifact_ref_id, context.base_revision, snapshot_ref_id=None
            )
            if isinstance(context, query_models.NonterminalAttemptContextFacts)
            else None
        )
    base = base_revision if early is None else early.landing.followup_preimage
    return git_root.branch_tip_on_default_target(opened.source_checkout, attempt.branch, tip, base)


def _split_branch_stop_reason(
    opened: hook_reminders.CheckoutStore,
    item_id: str,
    attempt: query_models.ItemStatusAttempt,
    tip: str | None,
    review: hook_reminders.HookReview,
    readiness: query_models.MergeReadiness | None,
    reply_requests_input: bool,
) -> str | None:
    if (
        reply_requests_input
        or attempt.state not in {work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW}
        or review not in (hook_reminders.ReviewPhase.PENDING, hook_reminders.ReviewPhase.CONTINUED)
        or not isinstance(readiness, query_models.UnreviewedMergeReadiness)
    ):
        return None
    if tip is None:
        situation = "is missing locally"
    else:
        if not _branch_tip_landed(opened, attempt, tip, readiness.base_revision):
            return None
        situation = "already merged or has its exact patch on the locally observed target"
    return (
        f"Pinboard attempt {item_id} / {attempt.attempt_id}: branch {attempt.branch} {situation}. "
        "The attempt cannot close without commissioned review. Inspect it with pinboard_attempt_inspect "
        "and continue the same attempt, binding any follow-up branch through rebind-attempt."
    )


def _reviewed_split_branch(
    opened: hook_reminders.CheckoutStore,
    attempt: query_models.ItemStatusAttempt,
    tip: str | None,
    review: hook_reminders.HookReview,
    readiness: query_models.MergeReadiness | None,
) -> bool:
    if review is not hook_reminders.ReviewPhase.CONTINUED or not hook_reminders.continued_review_covers_branch_tip(
        opened, AttemptId(attempt.attempt_id), tip
    ):
        return False
    if tip is None:
        return True
    return isinstance(readiness, query_models.UnreviewedMergeReadiness) and _branch_tip_landed(
        opened, attempt, tip, readiness.base_revision
    )


def _active_attempt_stop_reason(checkout_dir: Path, caller: TaskId | None, reply_requests_input: bool) -> str | None:
    """Perform a read-only local board and Git lookup for the current agent's work."""
    opened = hook_reminders.open_checkout_store(checkout_dir)
    if opened is None:
        return None
    observed_at = datetime.now(UTC)
    observation = opened.store.read_branch_owners(opened.branch)
    bindings = hook_reminders.open_branch_bindings(observation)
    reason = _selected_attempt_stop_reason(opened, bindings, caller, observed_at, reply_requests_input)
    return hook_reminders.current_attempt_reminder(opened, observation, reason)


class _ReviewRecovery(Enum):
    CURRENT = "current"
    STALE_DEFINITION = queries.STALE_REVIEW_DEFINITION_REBIND
    PREDECESSOR_BRIEF = work_briefs.READ_ONLY_BRIEF_RECOVERY


def _review_recovery(
    opened: hook_reminders.CheckoutStore, selected: hook_reminders.OpenHookAttempt
) -> _ReviewRecovery | None:
    with opened.store.evidence_snapshot() as snapshot:
        context = snapshot.read_attempt_context(selected.attempt.attempt_id)
        if (
            not isinstance(context, query_models.NonterminalAttemptContextFacts)
            or context.project_revision != selected.facts.project_revision
            or context.state is not work_models.AttemptState.REVIEW
            or context.candidate_revision != selected.attempt.candidate_revision
            or not context.work_item.replacement_resolved
        ):
            return None
        brief = work_briefs.decode_canonical_accepted_brief(snapshot.read(context.brief_reference))
    if (
        isinstance(brief, work_brief_models.WorkBriefFailure)
        or queries.validate_attempt_brief_identity(context, brief) is not None
    ):
        return None
    if queries.review_definition_is_stale(context):
        return _ReviewRecovery.STALE_DEFINITION
    if isinstance(brief, work_brief_models.ReadOnlyWorkBrief):
        return _ReviewRecovery.PREDECESSOR_BRIEF
    return _ReviewRecovery.CURRENT


def _selected_attempt_stop_reason(
    opened: hook_reminders.CheckoutStore,
    bindings: tuple[query_models.BranchOwnerFacts, ...],
    caller: TaskId | None,
    observed_at: datetime,
    reply_requests_input: bool,
) -> str | None:
    eligible = hook_reminders.eligible_branch_attempts(opened, bindings, caller, observed_at)
    selected_attempts: Iterator[hook_reminders.OpenHookAttempt]
    if (first := next(eligible, None)) is not None:
        selected_attempts = chain((first,), eligible)
    elif caller is not None:
        selected_attempts = hook_reminders.caller_open_attempts(opened, caller, observed_at)
    else:
        return None
    for selected in selected_attempts:
        reason = _open_attempt_stop_reason(opened, selected, caller, observed_at, reply_requests_input)
        if reason is not None:
            return reason
    return None


def _open_attempt_stop_reason(
    opened: hook_reminders.CheckoutStore,
    selected: hook_reminders.OpenHookAttempt,
    caller: TaskId | None,
    observed_at: datetime,
    reply_requests_input: bool,
) -> str | None:
    status = hook_reminders.project_hook_attempt(opened, selected, observed_at)
    if status is None:
        return None
    attempt, checkpoint, review, readiness = status
    item_id = selected.attempt.item_id
    if attempt.state is work_models.AttemptState.REVIEW:
        match _review_recovery(opened, selected):
            case None:
                return None
            case _ReviewRecovery.CURRENT:
                pass
            case (_ReviewRecovery.STALE_DEFINITION | _ReviewRecovery.PREDECESSOR_BRIEF) as recovery:
                return None if reply_requests_input else f"Pinboard review for {item_id}. {recovery.value}"
            case _ as unreachable:
                assert_never(unreachable)
    is_attempt_checkout = attempt.branch == opened.branch
    branch_tip = (
        opened.head_revision
        if is_attempt_checkout
        else git_root.resolve_local_ref_revision(opened.source_checkout, f"refs/heads/{attempt.branch}")
    )
    if _reviewed_split_branch(opened, attempt, branch_tip, review, readiness):
        return None
    if caller is not None:
        split = _split_branch_stop_reason(opened, item_id, attempt, branch_tip, review, readiness, reply_requests_input)
        if split is not None:
            return split
    return _attempt_stop_reason(
        item_id,
        checkpoint,
        branch_tip,
        opened.source_checkout,
        attempt,
        review,
        readiness,
        is_attempt_checkout,
        reply_requests_input,
    )
