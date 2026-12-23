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


def _current_base_reminder(
    opened: CheckoutBranchOwners, live_owner: query_models.BranchOwner, status: query_models.ItemStatus
) -> str | None:
    """Remind only a ready-reviewed continuing checkpoint; a final one may proceed to landing."""
    attempt = next((attempt for attempt in status.attempts if attempt.attempt_id == live_owner.attempt_id), None)
    if attempt is None:
        return None
    match attempt.current_checkpoint:
        case query_models.ContinuingCurrentCheckpoint(checkpoint_id=checkpoint_id):
            return (
                f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on "
                f"{opened.branch}): ready review covers HEAD {opened.head_revision} for continuing checkpoint "
                f"{checkpoint_id}. Keep any PR draft and do not invite landing. Accept the checkpoint and advance "
                "to the next one in this turn, subject to any explicit hold, unresolved decision or missing access."
            )
        case (
            query_models.TerminalCurrentCheckpoint()
            | query_models.FinalHumanStepsCurrentCheckpoint()
            | query_models.UnreadableCurrentCheckpoint()
        ):
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _merge_readiness_reminder(checkout_dir: Path) -> str | None:
    """Return a reminder for an unreviewed head, a moved base or a ready continuing checkpoint, using local reads only."""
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
    match status.merge_readiness:
        case query_models.UnreviewedMergeReadiness():
            return (
                f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on {opened.branch}, "
                f"HEAD {opened.head_revision}): no current ready candidate review covers this head. Keep any PR draft; "
                "do not mark it ready or invite merge until an independent ready review covers this exact head on "
                "the current target base."
            )
        case query_models.ReadyReviewedMergeReadiness(
            candidate_revision=candidate_revision, base_revision=base_revision
        ):
            if opened.head_revision != candidate_revision:
                return (
                    f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on "
                    f"{opened.branch}): HEAD {opened.head_revision} differs from the ready-reviewed candidate "
                    f"{candidate_revision}. Keep any PR draft; do not mark it ready or invite merge until an "
                    f"independent ready review covers HEAD {opened.head_revision} on the current target base."
                )
            match git_root.observe_target_base_freshness(
                opened.source_checkout,
                attempt_branch=opened.branch,
                base_revision=base_revision,
                head_revision=opened.head_revision,
            ):
                case git_root.TargetBaseUnknown():
                    return None
                case git_root.TargetBaseCurrent():
                    return _current_base_reminder(opened, live_owner, status)
                case (
                    git_root.TargetBaseLinearAdvance(ref=ref, revision=revision)
                    | git_root.TargetBaseDiverged(ref=ref, revision=revision)
                ):
                    return (
                        f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on "
                        f"{opened.branch}): ready review covers HEAD {opened.head_revision} on base "
                        f"{base_revision}, but local target {ref} is now at {revision}. Keep the PR draft. "
                        "Sync the attempt branch and obtain fresh independent review before inviting merge."
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def post_tool_use_main() -> int:
    """Emit a non-blocking merge-readiness reminder after gh pr or git push; always fail open with exit 0."""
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
