"""Read-only Pinboard Stop evaluation shared by native host adapters."""

import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard import hook_reminders
from pinboard.adapters import review_operations
from pinboard.adapters.files import root as git_root
from pinboard.adapters.files.artifacts import read_reference
from pinboard.application import decision_batches, queries, query_models, stored_state, work_brief_models, work_briefs
from pinboard.domain import rebind_decisions, work_models
from pinboard.domain.identifiers import AttemptId, WorkItemId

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


def evaluate_stop(checkout_dir: Path, session_id: str | None, message: str | None) -> str | None:
    if message is None or not message.strip():
        return None
    reply_requests_input = _ends_with_question_or_waiting(message)
    try:
        return _active_attempt_stop_reason(checkout_dir, session_id, reply_requests_input)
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
    branch: str,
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
                    f"Pinboard checkpoint accepted ({item_id} / {attempt.attempt_id} on {branch}). "
                    f"{hook_reminders.NEXT_CHECKPOINT_GUIDANCE}"
                )
            if reply_requests_input:
                return None
            return (
                f"Pinboard active work reminder ({item_id} / {attempt.attempt_id} on {branch}, "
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
                    item_id, attempt, source_checkout, head_revision, merge_readiness, reply_requests_input
                )
            if reply_requests_input:
                return None
            return (
                f"Pinboard active work reminder ({item_id} / {attempt.attempt_id} on {branch}, "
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
    source_checkout: Path,
    head_revision: str | None,
    merge_readiness: query_models.MergeReadiness | None,
    reply_requests_input: bool,
) -> str | None:
    if isinstance(attempt.current_checkpoint, query_models.ContinuingCurrentCheckpoint):
        return (
            f"Pinboard continuing checkpoint ready ({item_id} / {attempt.attempt_id} on {attempt.branch}). "
            "Item authority covers accept-checkpoint and advancing to the next declared checkpoint "
            "in this turn. Continue unless an explicit hold, unresolved product or contract decision, "
            "or missing resource permission stops that step."
        )
    if (
        reply_requests_input
        or head_revision is None
        or not isinstance(merge_readiness, query_models.ReadyReviewedMergeReadiness)
    ):
        return None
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
    context = opened.store.read_attempt_context(AttemptId(attempt.attempt_id))
    early = (
        opened.store.read_early_continuation(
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


def _attempt_for_stop(status: query_models.ItemStatus, attempt_id: str) -> query_models.ItemStatusAttempt | None:
    attempt = next((entry for entry in status.attempts if entry.attempt_id == attempt_id), None)
    if attempt is None:
        return None
    match attempt.current_checkpoint:
        case query_models.UnreadableCurrentCheckpoint():
            return None
        case (
            query_models.ContinuingCurrentCheckpoint()
            | query_models.TerminalCurrentCheckpoint()
            | query_models.FinalHumanStepsCurrentCheckpoint()
        ):
            return attempt
        case _ as unreachable:
            assert_never(unreachable)


def _selected_attempt_stop_reason(
    opened: hook_reminders.CheckoutStore,
    status: query_models.ItemStatus,
    attempt: query_models.ItemStatusAttempt,
    tip: str | None,
    review: hook_reminders.HookReview,
    is_attempt_checkout: bool,
    reply_requests_input: bool,
) -> str | None:
    if attempt.state is work_models.AttemptState.REVIEW:
        context = opened.store.read_attempt_context(AttemptId(attempt.attempt_id))
        if (
            not isinstance(context, query_models.NonterminalAttemptContextFacts)
            or str(context.project_revision) != status.revision
            or context.state is not work_models.AttemptState.REVIEW
            or context.candidate_revision != attempt.candidate_revision
            or not context.work_item.replacement_resolved
        ):
            return None
        brief = work_briefs.decode_canonical_accepted_brief(
            read_reference(opened.durable.work_root, context.brief_reference)
        )
        if (
            isinstance(brief, work_brief_models.WorkBriefFailure)
            or queries.validate_attempt_brief_identity(context, brief) is not None
        ):
            return None
        if queries.review_definition_is_stale(context):
            if reply_requests_input:
                return None
            return (
                f"Pinboard review for {status.item_id} uses an earlier definition. "
                f"{queries.STALE_REVIEW_DEFINITION_REBIND}"
            )
        if isinstance(brief, work_brief_models.ReadOnlyWorkBrief):
            return (
                None
                if reply_requests_input
                else f"Pinboard review for {status.item_id}. {work_briefs.READ_ONLY_BRIEF_RECOVERY}"
            )
    return _attempt_stop_reason(
        status.item_id,
        attempt.branch,
        tip,
        opened.source_checkout,
        attempt,
        review,
        status.merge_readiness,
        is_attempt_checkout,
        reply_requests_input,
    )


def _session_attempt_stop_reason(
    opened: hook_reminders.CheckoutStore, session_id: str, reply_requests_input: bool
) -> str | None:
    """Fall back to live attempts whose accepted brief records owner_task_id == session_id."""
    snapshot = opened.store.read_current_action_snapshot(datetime.now(UTC))
    artifact_reader = review_operations.AttemptStatusArtifactReader(opened.durable, opened.store)
    for attempt_record in snapshot.attempts:
        facts = opened.store.read_item_status(attempt_record.work_item_id)
        if facts is None:
            continue
        status_attempt_facts = next(
            (entry for entry in facts.attempts if entry.attempt_id == attempt_record.attempt), None
        )
        if status_attempt_facts is None:
            continue
        brief = artifact_reader.read_attempt_brief(status_attempt_facts)
        if isinstance(brief, work_brief_models.WorkBriefFailure) or brief.owner_task_id != session_id:
            continue
        status = hook_reminders.project_item_status(opened, str(attempt_record.work_item_id))
        if status is None:
            continue
        attempt = _attempt_for_stop(status, str(attempt_record.attempt))
        if attempt is None:
            continue
        branch_tip = git_root.resolve_local_ref_revision(opened.source_checkout, f"refs/heads/{attempt.branch}")
        review = hook_reminders.review_for_hooks(status.review_verdict, attempt.current_checkpoint)
        if _reviewed_split_branch(opened, attempt, branch_tip, review, status.merge_readiness):
            continue
        split = _split_branch_stop_reason(
            opened,
            str(attempt_record.work_item_id),
            attempt,
            branch_tip,
            review,
            status.merge_readiness,
            reply_requests_input,
        )
        if split is not None:
            return split
        reason = _selected_attempt_stop_reason(opened, status, attempt, branch_tip, review, False, reply_requests_input)
        if reason is not None:
            return reason
    return None


def _session_owns_attempt(opened: hook_reminders.CheckoutStore, item_id: str, attempt_id: str, session_id: str) -> bool:
    facts = opened.store.read_item_status(WorkItemId(item_id))
    if facts is None:
        return False
    reader = review_operations.AttemptStatusArtifactReader(opened.durable, opened.store)
    for candidate in facts.attempts:
        if candidate.attempt_id == attempt_id:
            brief = reader.read_attempt_brief(candidate)
            return not isinstance(brief, work_brief_models.WorkBriefFailure) and brief.owner_task_id == session_id
    return False


def _active_attempt_stop_reason(checkout_dir: Path, session_id: str | None, reply_requests_input: bool) -> str | None:
    """Perform a read-only local board and Git lookup for the current agent's work."""
    opened = hook_reminders.open_checkout_store(checkout_dir)
    if opened is None:
        return None
    owners = queries.project_branch_owners(opened.store, opened.branch)
    if owners is not None:
        saw_live_owner = False
        for owner in owners.owners:
            if stored_state.live_work_state(owner.item_state) is None:
                continue
            saw_live_owner = True
            status = hook_reminders.project_item_status(opened, owner.item_id)
            if status is None:
                continue
            attempt = _attempt_for_stop(status, owner.attempt_id)
            if attempt is None:
                continue
            review = hook_reminders.review_for_hooks(status.review_verdict, attempt.current_checkpoint)
            if _reviewed_split_branch(opened, attempt, opened.head_revision, review, status.merge_readiness):
                continue
            if (
                session_id is not None
                and (
                    split := _split_branch_stop_reason(
                        opened,
                        owner.item_id,
                        attempt,
                        opened.head_revision,
                        review,
                        status.merge_readiness,
                        reply_requests_input,
                    )
                )
                is not None
                and _session_owns_attempt(opened, owner.item_id, owner.attempt_id, session_id)
            ):
                return split
            reason = _selected_attempt_stop_reason(
                opened, status, attempt, opened.head_revision, review, True, reply_requests_input
            )
            if reason is not None:
                return reason
        if saw_live_owner:
            return None
    if session_id is None:
        return None
    return _session_attempt_stop_reason(opened, session_id, reply_requests_input)
