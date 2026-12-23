"""Shared read-only local checkout/status lookup and Claude/Codex PostToolUse Bash reminders."""

import re
import shlex
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard.adapters import review_operations
from pinboard.adapters.files import root as git_root
from pinboard.adapters.files import views
from pinboard.application import queries, query_models, stored_state
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import WorkItemId
from pinboard.hook_values import NativeText
from pinboard.mcp import common as mcp_common

_GH_PR_RE = re.compile(r"(?:^|[\s;&|()])gh\s+pr(?:\s|$)")
_GIT_PUSH_RE = re.compile(
    r"(?:^|[\s;&|()])git(?:\s+(?:-[Cc](?:\s+\S+|\S+)|--git-dir(?:=\S+|\s+\S+)|--work-tree(?:=\S+|\s+\S+)))*\s+push(?:\s|$)"
)


class BashToolInput(msgspec.Struct, frozen=True):
    """Project a Bash tool_input mapping onto its command; ignore unrelated host extensions."""

    command: str


class PostToolUse(msgspec.Struct, frozen=True):
    """Project a Claude/Codex PostToolUse Bash event; ignore unrelated host extensions."""

    cwd: NativeText
    hook_event_name: Literal["PostToolUse"]
    tool_name: Literal["Bash"]
    tool_input: BashToolInput


class PostToolUseContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_event_name: Literal["PostToolUse"] = msgspec.field(name="hookEventName")
    additional_context: str = msgspec.field(name="additionalContext")


class PostToolUseHookOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_specific_output: PostToolUseContext = msgspec.field(name="hookSpecificOutput")


@dataclass(frozen=True, slots=True)
class CheckoutStore:
    """Read-only local checkout identity and Pinboard store handle."""

    source_checkout: Path
    durable: mcp_common.DurableRoots
    store: mcp_common.SQLiteWorkStore
    branch: str
    head_revision: str


@dataclass(frozen=True, slots=True)
class CheckoutBranchOwners:
    """Read-only local checkout identity, store handle, and Pinboard owners for its current branch."""

    source_checkout: Path
    durable: mcp_common.DurableRoots
    store: mcp_common.SQLiteWorkStore
    branch: str
    head_revision: str
    owners: query_models.BranchOwners


def open_checkout_store(checkout_dir: Path) -> CheckoutStore | None:
    """Resolve one checkout's local .pinboard store and Git identity without network or writes."""
    source_checkout, shared_root = git_root.resolve_checkout_roots(checkout_dir)
    work_root = shared_root / ".pinboard"
    if not work_root.is_dir():
        return None
    source_checkout, durable = mcp_common.resolve_mcp_roots(str(source_checkout), str(work_root))
    branch, head_revision = git_root.observe_checkout_identity(source_checkout)
    store = mcp_common.compose_store(durable)
    return CheckoutStore(source_checkout, durable, store, branch, head_revision)


def open_checkout_branch_owners(checkout_dir: Path) -> CheckoutBranchOwners | None:
    """Resolve one checkout's local .pinboard store and branch owners without network or writes."""
    opened = open_checkout_store(checkout_dir)
    if opened is None:
        return None
    owners = queries.project_branch_owners(opened.store, opened.branch)
    if owners is None:
        return None
    return CheckoutBranchOwners(
        opened.source_checkout,
        opened.durable,
        opened.store,
        opened.branch,
        opened.head_revision,
        owners,
    )


def project_item_status(opened: CheckoutStore | CheckoutBranchOwners, item_id: str) -> query_models.ItemStatus | None:
    """Project one item's current status read-only, returning None on expected lookup or receipt failures."""
    status = queries.project_item_status(
        opened.store,
        review_operations.AttemptStatusArtifactReader(opened.durable, opened.store),
        WorkItemId(item_id),
        datetime.now(UTC),
        views.board_pages(opened.durable.work_root),
    )
    if isinstance(status, (DecisionFailure, query_models.DamagedTransitionReceipt)):
        return None
    return status


def _matches_pr_or_push_command(command: str) -> bool:
    return bool(_GH_PR_RE.search(command) or _GIT_PUSH_RE.search(command))


def _resolve_command_checkout(cwd: Path, command: str) -> Path:
    """Resolve an optional `git -C <dir>` checkout target against cwd, falling back to cwd."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return cwd
    for index, token in enumerate(tokens):
        if token != "git":
            continue
        cursor = index + 1
        while cursor < len(tokens):
            option = tokens[cursor]
            if option == "-C" and cursor + 1 < len(tokens):
                candidate = Path(tokens[cursor + 1])
                resolved = candidate if candidate.is_absolute() else (cwd / candidate)
                return resolved if resolved.is_dir() else cwd
            if option.startswith("-C") and len(option) > 2:
                candidate = Path(option[2:])
                resolved = candidate if candidate.is_absolute() else (cwd / candidate)
                return resolved if resolved.is_dir() else cwd
            if option in {"-c", "--git-dir", "--work-tree"}:
                cursor += 2
                continue
            if option.startswith(("--git-dir=", "--work-tree=")):
                cursor += 1
                continue
            break
    return cwd


_RETURN_TO_DRAFT = "Return a PR already marked ready to draft before reporting that it stays draft."


def _closing_line_cue(line: str) -> str:
    return (
        "If the PR head is this commit, end the reply that reports the PR with exactly this line, filling only the "
        f"remaining placeholders: `{line}`"
    )


def _unreviewed_closing_line_cue(head_revision: str) -> str:
    return f"{_closing_line_cue(query_models.unreviewed_pr_closing_line(head_revision))} {_RETURN_TO_DRAFT}"


def _ready_reviewed_head_reminder(
    opened: CheckoutBranchOwners,
    label: str,
    base_revision: str,
    checkpoint: query_models.CurrentCheckpoint,
) -> str | None:
    """Choose the closing line for a ready-reviewed HEAD from the target base observed in this call."""
    match checkpoint:
        case query_models.ContinuingCurrentCheckpoint(checkpoint_id=checkpoint_id):
            draft_state = "draft"
            covered = (
                f"{label}: ready review covers HEAD {opened.head_revision} for continuing checkpoint {checkpoint_id}. "
                "Keep any PR draft and do not invite landing."
            )
            advance = (
                " Accept the checkpoint and advance to the next one in this turn, subject to any explicit hold, "
                "unresolved decision or missing access."
            )
        case query_models.TerminalCurrentCheckpoint() | query_models.FinalHumanStepsCurrentCheckpoint():
            draft_state = "<draft|ready>"
            covered = f"{label}: ready review covers HEAD {opened.head_revision} on base {base_revision}."
            advance = ""
        case query_models.UnreadableCurrentCheckpoint():
            return None
        case _ as unreachable:
            assert_never(unreachable)
    reviewed_line = query_models.reviewed_pr_closing_line(draft_state, opened.head_revision)
    match git_root.observe_target_base_freshness(
        opened.source_checkout,
        attempt_branch=opened.branch,
        base_revision=base_revision,
        head_revision=opened.head_revision,
    ):
        case git_root.TargetBaseUnknown():
            return (
                f"{covered} Local refs do not show whether the target moved past base {base_revision}. Confirm that "
                f"it has not before using this line. {_closing_line_cue(reviewed_line)} If it moved or you cannot "
                f"confirm it, use `{query_models.unreviewed_pr_closing_line(opened.head_revision)}` instead. "
                f"{_RETURN_TO_DRAFT}"
            )
        case git_root.TargetBaseCurrent():
            return f"{covered}{advance} {_closing_line_cue(reviewed_line)}"
        case (
            git_root.TargetBaseLinearAdvance(ref=ref, revision=revision)
            | git_root.TargetBaseDiverged(ref=ref, revision=revision)
        ):
            return (
                f"{label}: ready review covers HEAD {opened.head_revision} on base {base_revision}, but local target "
                f"{ref} is now at {revision}, so this head is not reviewed on the current target. Keep the PR draft. "
                "Sync the attempt branch and obtain fresh independent review before inviting merge. "
                f"{_unreviewed_closing_line_cue(opened.head_revision)}"
            )
        case _ as unreachable:
            assert_never(unreachable)


def _merge_readiness_reminder(checkout_dir: Path) -> str | None:
    """Return the review coverage and matching PR closing line for a live attempt's HEAD, using local reads only."""
    opened = open_checkout_branch_owners(checkout_dir)
    if opened is None:
        return None
    live_owner = next(
        (owner for owner in opened.owners.owners if stored_state.live_work_state(owner.item_state) is not None),
        None,
    )
    if live_owner is None:
        return None
    status = project_item_status(opened, live_owner.item_id)
    if status is None or status.merge_readiness is None:
        return None
    attempt = next((attempt for attempt in status.attempts if attempt.attempt_id == live_owner.attempt_id), None)
    if attempt is None or isinstance(attempt.current_checkpoint, query_models.UnreadableCurrentCheckpoint):
        # Without a readable brief, status reports unreviewed whatever review was recorded.
        return None
    label = f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on {opened.branch})"
    match status.merge_readiness:
        case query_models.UnreviewedMergeReadiness():
            return (
                f"{label}: no current ready candidate review covers HEAD {opened.head_revision}. Keep any PR draft; "
                "do not mark it ready or invite merge until an independent ready review covers this exact head on "
                f"the current target base. {_unreviewed_closing_line_cue(opened.head_revision)}"
            )
        case query_models.ReadyReviewedMergeReadiness(
            candidate_revision=candidate_revision, base_revision=base_revision
        ):
            if opened.head_revision != candidate_revision:
                return (
                    f"{label}: HEAD {opened.head_revision} differs from the ready-reviewed candidate "
                    f"{candidate_revision}. Keep any PR draft; do not mark it ready or invite merge until an "
                    f"independent ready review covers HEAD {opened.head_revision} on the current target base. "
                    f"{_unreviewed_closing_line_cue(opened.head_revision)}"
                )
            return _ready_reviewed_head_reminder(opened, label, base_revision, attempt.current_checkpoint)
        case _ as unreachable:
            assert_never(unreachable)


def post_tool_use_main() -> int:
    """Emit a non-blocking review-coverage and closing-line cue after gh pr or git push; always fail open."""
    if len(sys.argv) != 1:
        return 0
    try:
        event = msgspec.json.decode(sys.stdin.buffer.read(), type=PostToolUse)
    except msgspec.DecodeError:
        return 0
    if not _matches_pr_or_push_command(event.tool_input.command):
        return 0
    try:
        checkout_dir = _resolve_command_checkout(Path(event.cwd), event.tool_input.command)
        reminder = _merge_readiness_reminder(checkout_dir)
    except Exception:
        return 0
    if reminder is None:
        return 0
    output = PostToolUseHookOutput(PostToolUseContext("PostToolUse", reminder))
    print(msgspec.json.encode(output).decode())
    return 0
