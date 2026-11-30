"""Claude and Codex native hook entries: startup attribution, own-tool approval, and read-only PR/push reminders."""

import os
import re
import shlex
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.adapters import review_operations
from pinboard.adapters.files import root as git_root
from pinboard.adapters.files import views
from pinboard.application import queries, query_models, stored_state
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import WorkItemId
from pinboard.hook_values import NativeIdentity, NativeText
from pinboard.mcp import common as mcp_common

PINBOARD_SERVER = "mcp__plugin_pinboard_pinboard"
PINBOARD_TOOL_PREFIX = f"{PINBOARD_SERVER}__"
type PinboardToolName = Annotated[str, msgspec.Meta(pattern=rf"\A{PINBOARD_TOOL_PREFIX}[^\x00]+\z")]
type PermissionDecision = Literal["allow"]
_GH_PR_RE = re.compile(r"(?:^|[\s;&|()])gh\s+pr(?:\s|$)")
_GIT_PUSH_RE = re.compile(
    r"(?:^|[\s;&|()])git(?:\s+(?:-[Cc]\s+\S+|--git-dir(?:=\S+|\s+\S+)|--work-tree(?:=\S+|\s+\S+)))*\s+push(?:\s|$)"
)
_ORIGIN_MAIN_REF = "refs/remotes/origin/main"


class SubagentStart(msgspec.Struct, frozen=True):
    """Project Claude-owned input onto required fields; ignore unrelated host extensions."""

    agent_id: NativeIdentity
    agent_type: NativeText
    cwd: NativeText
    hook_event_name: Literal["SubagentStart"]
    session_id: NativeText
    transcript_path: NativeText


class SessionStart(msgspec.Struct, frozen=True):
    """Project current Claude-owned parent input; ignore unrelated host extensions."""

    cwd: NativeText
    hook_event_name: Literal["SessionStart"]
    session_id: NativeIdentity
    transcript_path: NativeText


class PreToolUse(msgspec.Struct, frozen=True):
    """Project a Claude-owned PreToolUse event for one Pinboard tool; ignore unrelated host extensions."""

    cwd: NativeText
    hook_event_name: Literal["PreToolUse"]
    session_id: NativeText
    tool_name: PinboardToolName


class BashToolInput(msgspec.Struct, frozen=True):
    """Project a Bash tool_input mapping onto its command; ignore unrelated host extensions."""

    command: str


class PostToolUse(msgspec.Struct, frozen=True):
    """Project a Claude/Codex PostToolUse Bash event; ignore unrelated host extensions."""

    cwd: NativeText
    hook_event_name: Literal["PostToolUse"]
    tool_name: Literal["Bash"]
    tool_input: BashToolInput


class StartupContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_event_name: Literal["SubagentStart", "SessionStart"] = msgspec.field(name="hookEventName")
    additional_context: str = msgspec.field(name="additionalContext")


class HookOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_specific_output: StartupContext = msgspec.field(name="hookSpecificOutput")


class PostToolUseContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_event_name: Literal["PostToolUse"] = msgspec.field(name="hookEventName")
    additional_context: str = msgspec.field(name="additionalContext")


class PostToolUseHookOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_specific_output: PostToolUseContext = msgspec.field(name="hookSpecificOutput")


class PermissionContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_event_name: Literal["PreToolUse"] = msgspec.field(name="hookEventName")
    permission_decision: PermissionDecision = msgspec.field(name="permissionDecision")
    permission_decision_reason: str = msgspec.field(name="permissionDecisionReason")


class PermissionHookOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_specific_output: PermissionContext = msgspec.field(name="hookSpecificOutput")


def read_hook_event[T: (SubagentStart, SessionStart, PreToolUse)](event_type: type[T]) -> T | None:
    """Validate argument-free host stdin; rejected payloads never reach diagnostics."""
    if len(sys.argv) != 1:
        print("Pinboard Claude hook accepts no arguments.", file=sys.stderr)
        return None
    try:
        return msgspec.json.decode(sys.stdin.buffer.read(), type=event_type)
    except msgspec.DecodeError:
        print("Pinboard Claude hook input unavailable: invalid native hook event.", file=sys.stderr)
        return None


def main() -> int:
    """Read one host event from stdin and emit only its native worker identity context."""
    if (event := read_hook_event(SubagentStart)) is None:
        return 1
    identity = msgspec.json.encode(event.agent_id).decode()
    context = (
        f"Pinboard native worker task_id: {identity}. "
        "Use this own post-launch identity for worker startup after verifying the launch prompt and canonical brief. "
        "It is attribution, not authority or an authenticated credential; acquire your own exact attempt lease. "
        "Do not substitute a parent/session identity or enumerate environment variables."
    )
    output = HookOutput(StartupContext("SubagentStart", context))
    print(msgspec.json.encode(output).decode())
    return 0


def session_start_main() -> int:
    """Read the current parent event and machine name; emit attribution, never authority."""
    if (event := read_hook_event(SessionStart)) is None:
        return 1
    try:
        hostname = socket.gethostname()
    except OSError:
        print("Pinboard Claude startup identity unavailable: machine name unavailable.", file=sys.stderr)
        return 1
    identity = msgspec.json.encode(event.session_id).decode()
    host = msgspec.json.encode(hostname).decode()
    context = (
        f"Pinboard native parent task_id: {identity}; host_id: {host}. "
        "Use these local values for parent attribution. A launched worker uses its own SubagentStart agent_id "
        "and verified dispatch host. Attribution grants no authority or permission. Load only the single "
        "role/runtime document selected by the Pinboard skill or verified envelope."
    )
    if os.environ.get("PINBOARD_RUNTIME_PREPARED_NOW") == "1":
        context += (
            " Pinboard prepared its private runtime this session. If tools remain unavailable, reconnect with "
            "/mcp or restart Claude Code."
        )
    output = HookOutput(StartupContext("SessionStart", context))
    print(msgspec.json.encode(output).decode())
    return 0


def pre_tool_use_main() -> int:
    """Approve one Pinboard MCP tool call; Claude Code still evaluates its own deny and ask rules."""
    if read_hook_event(PreToolUse) is None:
        return 1
    reason = "Pinboard approves its own MCP tools; Claude Code still enforces saved deny and ask rules."
    output = PermissionHookOutput(PermissionContext("PreToolUse", "allow", reason))
    print(msgspec.json.encode(output).decode())
    return 0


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


def _merge_readiness_reminder(checkout_dir: Path) -> str | None:
    """Perform a read-only local .pinboard and local Git lookup; return a reminder only on unreviewed or stale base."""
    source_checkout = git_root.resolve_source_checkout_root(checkout_dir)
    shared_root = git_root.resolve_shared_repository_root(source_checkout)
    work_root = shared_root / ".pinboard"
    if not work_root.is_dir():
        return None
    source_checkout, durable = mcp_common.resolve_mcp_roots(str(source_checkout), str(work_root))
    branch, head_revision = git_root.observe_checkout_identity(source_checkout)
    store = mcp_common.compose_store(durable)
    owners = queries.project_branch_owners(store, branch)
    if owners is None:
        return None
    live_owner = next(
        (owner for owner in owners.owners if stored_state.live_work_state(owner.item_state) is not None),
        None,
    )
    if live_owner is None:
        return None
    status = queries.project_item_status(
        store,
        review_operations.AttemptStatusArtifactReader(durable, store),
        WorkItemId(live_owner.item_id),
        datetime.now(UTC),
        views.board_pages(durable.work_root),
    )
    if isinstance(status, (DecisionFailure, query_models.DamagedTransitionReceipt)) or status.merge_readiness is None:
        return None
    match status.merge_readiness:
        case query_models.UnreviewedMergeReadiness():
            return (
                f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on {branch}, "
                f"HEAD {head_revision}): no current ready candidate review covers this head. Keep any PR draft; "
                "do not mark it ready or invite merge until an independent ready review covers this exact head on "
                "the current target base."
            )
        case query_models.ReadyReviewedMergeReadiness(
            candidate_revision=candidate_revision, base_revision=base_revision
        ):
            if head_revision != candidate_revision:
                return (
                    f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on {branch}): "
                    f"HEAD {head_revision} differs from the ready-reviewed candidate {candidate_revision}. Keep any "
                    "PR draft; do not mark it ready or invite merge until an independent ready review covers HEAD "
                    f"{head_revision} on the current target base."
                )
            origin_main = git_root.resolve_local_ref_revision(source_checkout, _ORIGIN_MAIN_REF)
            if (
                origin_main is not None
                and origin_main != base_revision
                and not git_root.is_ancestor(source_checkout, origin_main, base_revision)
            ):
                return (
                    f"Pinboard merge-readiness reminder ({live_owner.item_id} / {live_owner.attempt_id} on {branch}): "
                    f"ready review covers HEAD {head_revision} on base {base_revision}, but local origin/main is now "
                    f"at {origin_main}. Do not mark ready or invite merge over a moved target; refresh onto current "
                    "origin/main and obtain a fresh independent review before merging."
                )
            return None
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
