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


def _current_checkpoint_matches_acceptance(
    accepted_checkpoint: str | None,
    current_checkpoint: query_models.CurrentCheckpoint,
) -> bool:
    match current_checkpoint:
        case (
            query_models.ContinuingCurrentCheckpoint(checkpoint_id=current_id)
            | query_models.TerminalCurrentCheckpoint(checkpoint_id=current_id)
            | query_models.FinalHumanStepsCurrentCheckpoint(checkpoint_id=current_id)
        ):
            return accepted_checkpoint is None or current_id == accepted_checkpoint
        case query_models.UnreadableCurrentCheckpoint():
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
    is_attempt_checkout: bool,
) -> str | None:
    match attempt.state:
        case work_models.AttemptState.ACTIVE:
            if attempt.decision_batch is not None:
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
                return None
            return (
                f"Pinboard active work reminder ({item_id} / {attempt.attempt_id} on {branch}, "
                f"state '{attempt.state.value}'): no current ready candidate review covers the current candidate "
                "and HEAD. Continue the next authorized step in this turn rather than stopping on a status report; "
                "if you genuinely need user input, ask an explicit question or state what you are waiting for."
            )
        case work_models.AttemptState.PAUSED:
            if attempt.decision_batch is not None or attempt.pause_reason is not None:
                return None
            match verdict:
                case query_models.CheckpointAcceptedVerdict(checkpoint=accepted_checkpoint):
                    if not _current_checkpoint_matches_acceptance(accepted_checkpoint, attempt.current_checkpoint):
                        return None
                    return (
                        f"Pinboard checkpoint handoff reminder ({item_id} / {attempt.attempt_id} on {branch}). "
                        "If the next checkpoint needs a human decision or authorization, finish the read-only "
                        "inspection and ask a concrete question with options and a recommendation in this turn. "
                        "If progression is already authorized, continue to rebind or resume the next checkpoint "
                        "in this turn."
                    )
                case (
                    query_models.NoReviewVerdict()
                    | query_models.ReturnedForCorrectionVerdict()
                    | query_models.ReadyReviewVerdict()
                    | query_models.AcceptedAndContinuedVerdict()
                ):
                    return None
                case _ as unreachable:
                    assert_never(unreachable)
        case work_models.AttemptState.BLOCKED | work_models.AttemptState.DONE:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _session_attempt_stop_reason(opened: hook_reminders.CheckoutStore, session_id: str) -> str | None:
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
        reason = _attempt_stop_reason(
            str(attempt_record.work_item_id),
            attempt.branch,
            branch_tip,
            opened.source_checkout,
            attempt,
            status.review_verdict,
            False,
        )
        if reason is not None:
            return reason
    return None


def _active_attempt_stop_reason(checkout_dir: Path, session_id: str | None) -> str | None:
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
            reason = _attempt_stop_reason(
                owner.item_id,
                opened.branch,
                opened.head_revision,
                opened.source_checkout,
                attempt,
                status.review_verdict,
                True,
            )
            if reason is not None:
                return reason
        if saw_live_owner:
            return None
    if session_id is None:
        return None
    return _session_attempt_stop_reason(opened, session_id)


def stop_main() -> int:
    """Nudge premature status-only stops on agent-owned phases at most once per turn; always fail open."""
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
    if _ends_with_question_or_waiting(event.last_assistant_message):
        return 0
    session_id = None if event.session_id is msgspec.UNSET else event.session_id
    try:
        reason = _active_attempt_stop_reason(Path(event.cwd), session_id)
    except Exception:
        return 0
    if reason is None:
        return 0
    print(msgspec.json.encode(CodexStopOutput("block", reason)).decode())
    return 0
