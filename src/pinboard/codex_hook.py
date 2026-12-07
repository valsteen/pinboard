"""Codex native Stop hook entry: phase-gated max-once-per-turn active-work reminder."""

import re
import sys
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard import hook_reminders
from pinboard.adapters.files import root as git_root
from pinboard.application import query_models, stored_state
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


class CodexStopOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision: Literal["block"]
    reason: str


def _ends_with_question_or_waiting(message: str) -> bool:
    return "?" in message or bool(_WAITING_STATEMENT_RE.search(message))


def _review_covers_current_candidate_and_head(
    verdict: query_models.ReviewVerdict,
    candidate_revision: str | None,
    head_revision: str,
    source_checkout: Path,
) -> bool:
    match verdict:
        case query_models.ReadyReviewVerdict(candidate_revision=reviewed_candidate):
            if candidate_revision != reviewed_candidate:
                return False
            if reviewed_candidate.startswith("working-tree-state-sha256:"):
                return git_root.read_working_tree_candidate(source_checkout).identity == reviewed_candidate
            return reviewed_candidate == head_revision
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
    head_revision: str,
    source_checkout: Path,
    attempt: query_models.ItemStatusAttempt,
    verdict: query_models.ReviewVerdict,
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
            ):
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


def _active_attempt_stop_reason(checkout_dir: Path) -> str | None:
    """Perform a read-only local .pinboard and local Git lookup; return a block reason only when the agent owns next."""
    opened = hook_reminders.open_checkout_branch_owners(checkout_dir)
    if opened is None:
        return None
    for owner in opened.owners.owners:
        if stored_state.live_work_state(owner.item_state) is None:
            continue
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
        )
        if reason is not None:
            return reason
    return None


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
    try:
        reason = _active_attempt_stop_reason(Path(event.cwd))
    except Exception:
        return 0
    if reason is None:
        return 0
    print(msgspec.json.encode(CodexStopOutput("block", reason)).decode())
    return 0
