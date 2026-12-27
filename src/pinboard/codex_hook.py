"""Codex native Stop hook entry: max-once-per-turn reminder when the agent owns the next step."""

import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard import hook_reminders
from pinboard.adapters import review_operations
from pinboard.adapters.files import root as git_root
from pinboard.application import queries, query_models, stored_state, work_brief_models
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.hook_values import NativeText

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


class CodexStop(msgspec.Struct, frozen=True):
    """Project a Codex Stop event onto required fields; ignore unrelated host extensions."""

    cwd: NativeText
    stop_hook_active: bool
    last_assistant_message: str | None
    session_id: NativeText | msgspec.UnsetType | None = msgspec.UNSET


class CodexStopOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision: Literal["block"]
    reason: str


def _ends_with_question_or_waiting(message: str) -> bool:
    return "?" in message or bool(_WAITING_STATEMENT_RE.search(message))


def _review_covers_current_candidate_and_head(
    verdict: query_models.ReviewVerdict,
    candidate_revision: str | None,
    head_revision: str | None,
    source_checkout: Path,
    is_attempt_checkout: bool,
) -> bool:
    match verdict:
        case query_models.ReadyReviewVerdict(candidate_revision=reviewed_candidate):
            if candidate_revision != reviewed_candidate:
                return False
            if reviewed_candidate.startswith("working-tree-state-sha256:"):
                if not is_attempt_checkout:
                    return True
                return git_root.read_working_tree_candidate(source_checkout).identity == reviewed_candidate
            return head_revision is not None and reviewed_candidate == head_revision
        case (
            query_models.NoReviewVerdict()
            | query_models.ReturnedForCorrectionVerdict()
            | query_models.AcceptedAndContinuedVerdict()
            | query_models.CheckpointAcceptedVerdict()
        ):
            return False
        case _ as unreachable:
            assert_never(unreachable)


def _attempt_stop_reason(
    item_id: str,
    branch: str,
    head_revision: str | None,
    source_checkout: Path,
    attempt: query_models.ItemStatusAttempt,
    verdict: query_models.ReviewVerdict,
    merge_readiness: query_models.MergeReadiness | None,
    is_attempt_checkout: bool,
    reply_requests_input: bool,
) -> str | None:
    match attempt.state:
        case work_models.AttemptState.ACTIVE:
            if attempt.decision_batch is not None or attempt.pause_reason is not None:
                return None
            if isinstance(verdict, query_models.CheckpointAcceptedVerdict):
                checkpoint = attempt.current_checkpoint
                if isinstance(checkpoint, query_models.UnreadableCurrentCheckpoint):
                    return None
                if verdict.checkpoint == checkpoint.checkpoint_id:
                    return (
                        f"Pinboard checkpoint accepted ({item_id} / {attempt.attempt_id} on {branch}). "
                        "Item authority covers binding the next declared brief, obtaining required review and "
                        "launching its worker in this turn. An explicit hold, unresolved product or contract "
                        "decision, or missing resource permission stops that step. Finish read-only inspection "
                        "and surface the specific blocker."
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
            if _review_covers_current_candidate_and_head(
                verdict,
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
    correction = (
        "return-for-correction, rebind after any required brief review, "
        "resubmit, and obtain fresh full candidate review. For a combined early continuation, "
        "rebind with the same early_landing and a refreshed followup_preimage"
    )
    route = f"Use {correction}."
    match observation:
        case git_root.TargetBaseUnknown() | git_root.TargetBaseCurrent():
            return None
        case git_root.TargetBaseLinearAdvance(ref=ref, revision=revision):
            movement = f"advanced to {revision} from reviewed base {base_revision}"
            # A ready working-tree identity covers a snapshot, even when its branch tip is known.
            if merge_readiness.candidate_revision == head_revision:
                route = (
                    "With a single-range ready review of the prior commit, unchanged reviewed authorities, and a "
                    "clean resulting commit, use refresh-base and independent merge-delta review. For a combined "
                    f"early continuation or changed authorities, use {correction}."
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
    readiness: query_models.MergeReadiness | None,
    reply_requests_input: bool,
) -> str | None:
    if (
        reply_requests_input
        or attempt.state not in {work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW}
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
    status: query_models.ItemStatus,
) -> bool:
    candidate = hook_reminders.applicable_continued_candidate(
        opened, AttemptId(attempt.attempt_id), status.review_verdict
    )
    if candidate is None:
        return False
    if tip is None:
        return True
    return (
        tip == candidate
        and isinstance(status.merge_readiness, query_models.UnreviewedMergeReadiness)
        and _branch_tip_landed(opened, attempt, tip, status.merge_readiness.base_revision)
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
        attempt = next((entry for entry in status.attempts if entry.attempt_id == str(attempt_record.attempt)), None)
        if attempt is None:
            continue
        branch_tip = git_root.resolve_local_ref_revision(opened.source_checkout, f"refs/heads/{attempt.branch}")
        if _reviewed_split_branch(opened, attempt, branch_tip, status):
            continue
        split = _split_branch_stop_reason(
            opened, str(attempt_record.work_item_id), attempt, branch_tip, status.merge_readiness, reply_requests_input
        )
        if split is not None:
            return split
        reason = _attempt_stop_reason(
            str(attempt_record.work_item_id),
            attempt.branch,
            branch_tip,
            opened.source_checkout,
            attempt,
            status.review_verdict,
            status.merge_readiness,
            False,
            reply_requests_input,
        )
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
    """Perform a read-only local .pinboard and local Git lookup; return a block reason only when the agent owns next."""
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
            attempt = next((entry for entry in status.attempts if entry.attempt_id == owner.attempt_id), None)
            if attempt is None:
                continue
            if _reviewed_split_branch(opened, attempt, opened.head_revision, status):
                continue
            if (
                session_id is not None
                and (
                    split := _split_branch_stop_reason(
                        opened,
                        owner.item_id,
                        attempt,
                        opened.head_revision,
                        status.merge_readiness,
                        reply_requests_input,
                    )
                )
                is not None
                and _session_owns_attempt(opened, owner.item_id, owner.attempt_id, session_id)
            ):
                return split
            reason = _attempt_stop_reason(
                owner.item_id,
                opened.branch,
                opened.head_revision,
                opened.source_checkout,
                attempt,
                status.review_verdict,
                status.merge_readiness,
                True,
                reply_requests_input,
            )
            if reason is not None:
                return reason
        if saw_live_owner:
            return None
    if session_id is None:
        return None
    return _session_attempt_stop_reason(opened, session_id, reply_requests_input)


def stop_main() -> int:
    """Nudge premature stops on agent-owned phases at most once per turn; always fail open."""
    if len(sys.argv) != 1:
        return 0
    try:
        event = msgspec.json.decode(sys.stdin.buffer.read(), type=CodexStop)
    except msgspec.DecodeError:
        return 0
    if event.stop_hook_active:
        return 0
    if event.last_assistant_message is None or not event.last_assistant_message.strip():
        return 0
    reply_requests_input = _ends_with_question_or_waiting(event.last_assistant_message)
    session_id = None if event.session_id is msgspec.UNSET else event.session_id
    try:
        reason = _active_attempt_stop_reason(Path(event.cwd), session_id, reply_requests_input)
    except Exception:
        return 0
    if reason is None:
        return 0
    print(msgspec.json.encode(CodexStopOutput("block", reason)).decode())
    return 0
