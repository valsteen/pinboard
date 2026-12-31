"""Shared read-only local checkout/status lookup and Claude/Codex PostToolUse Bash reminders."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal, NamedTuple, assert_never

import msgspec

from pinboard.bash_commands import LiteralWord, SubshellBoundary, is_assignment_argument, literal_commands
from pinboard.hook_values import NativeIdentity, NativeText, calling_task
lazy from pinboard.adapters import review_operations, review_status
lazy from pinboard.adapters.files import root as git_root
lazy from pinboard.adapters.files import views
lazy from pinboard.adapters.files.file_io import resolve_durable_roots
lazy from pinboard.application import (
    authority_operations,
    merge_readiness,
    queries,
    query_models,
    stored_state,
    work_brief_models,
)
lazy from pinboard.application.ports import EvidenceSelectionSnapshot
lazy from pinboard.domain import authority_models
lazy from pinboard.domain.errors import DecisionFailure
lazy from pinboard.domain.identifiers import AttemptId, TaskId, WorkItemId
lazy from pinboard.mcp import common as mcp_common

_GIT_SYNC_COMMANDS = frozenset({"merge", "rebase", "cherry-pick", "merge-tree"})
_GIT_CHECKOUT_OPTIONS = frozenset({"-C", "--git-dir", "--work-tree"})
_GIT_GLOBAL_FLAGS = frozenset(
    {
        "-p",
        "-P",
        "--paginate",
        "--no-pager",
        "--no-replace-objects",
        "--no-optional-locks",
        "--no-lazy-fetch",
        "--literal-pathspecs",
        "--no-literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
    }
)
_GIT_CHECKOUT_ENVIRONMENT = frozenset({"GIT_DIR", "GIT_WORK_TREE"})
_SYNC_REMINDER = (
    "Pinboard Product-Gap and No-Op Exclusion check: compare target and branch behavior even after a clean sync "
    "or on disjoint paths. Check the owning contract and consumers before excluding behavior, and surface "
    "collisions between positive product principles for a human decision."
)
NEXT_CHECKPOINT_GUIDANCE = (
    "Item authority covers binding the next declared brief, obtaining required review and launching its worker in "
    "this turn. An explicit hold, unresolved product or contract decision, or missing resource permission stops "
    "that step. Finish read-only inspection and surface the specific blocker."
)


class BashToolInput(msgspec.Struct, frozen=True):
    """Project a Bash tool_input mapping onto its command; ignore unrelated host extensions."""

    command: str


type BashCompletionEvent = Literal["PostToolUse", "PostToolUseFailure"]


class PostToolUse(msgspec.Struct, frozen=True):
    """Project a Claude or Codex Bash completion event; ignore unrelated host extensions."""

    cwd: NativeText
    hook_event_name: BashCompletionEvent
    tool_name: Literal["Bash"]
    tool_input: BashToolInput
    session_id: NativeIdentity | None = None
    agent_id: NativeIdentity | None = None


class PostToolUseContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_event_name: BashCompletionEvent = msgspec.field(name="hookEventName")
    additional_context: str = msgspec.field(name="additionalContext")


class PostToolUseHookOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hook_specific_output: PostToolUseContext = msgspec.field(name="hookSpecificOutput")


class CheckoutStore(NamedTuple):
    """Read-only local checkout identity and Pinboard store handle."""

    source_checkout: Path
    durable: mcp_common.DurableRoots
    store: mcp_common.SQLiteWorkStore
    branch: str
    head_revision: str


class OpenHookAttempt(NamedTuple):
    """The selected open attempt and its item from one board observation."""

    facts: query_models.ItemStatusFacts
    attempt: query_models.ItemStatusAttemptFacts


def open_checkout_store(checkout_dir: Path) -> CheckoutStore | None:
    """Resolve one checkout's local .pinboard store and Git identity without network or writes."""
    source_checkout, shared_root = git_root.resolve_checkout_roots(checkout_dir)
    durable = resolve_durable_roots(shared_root)
    if not durable.database_path.is_file():
        return None
    return _open_resolved_checkout_store(source_checkout, durable)


def _open_resolved_checkout_store(source_checkout: Path, durable: mcp_common.DurableRoots) -> CheckoutStore:
    branch, head_revision = git_root.observe_checkout_identity(source_checkout)
    store = mcp_common.compose_store(durable)
    return CheckoutStore(source_checkout, durable, store, branch, head_revision)


def project_item_status(
    opened: CheckoutStore, selection: OpenHookAttempt, observed_at: datetime
) -> query_models.ItemStatus | None:
    """Project one item's current status read-only, returning None on expected lookup or receipt failures."""
    with opened.store.evidence_snapshot() as snapshot:
        facts = snapshot.read_item_status(selection.attempt.item_id)
        if facts is None or facts.project_revision != selection.facts.project_revision:
            return None
        status = queries.project_item_status_facts(
            facts,
            review_status.AttemptStatusArtifactReader(opened.durable, snapshot, snapshot),
            observed_at,
            views.board_pages(opened.durable.work_root),
        )
    if isinstance(status, (DecisionFailure, query_models.DamagedTransitionReceipt)):
        return None
    return status


def open_branch_bindings(owners: query_models.BranchOwnersFacts) -> tuple[query_models.BranchOwnerFacts, ...]:
    """Keep the observed branch's open attempts on live items, independently of the caller."""
    return tuple(
        binding
        for binding in owners.owners
        if queries.open_attempt_state(binding.attempt_state) is not None
        and stored_state.live_work_state(binding.item_state) is not None
    )


def current_attempt_reminder(
    opened: CheckoutStore, observation: query_models.BranchOwnersFacts, reminder: str | None
) -> str | None:
    """Emit an attempt cue only if its branch, item, lease and review reads share one board revision."""
    if (
        reminder is None
        or opened.store.read_branch_owners(opened.branch).project_revision != observation.project_revision
    ):
        return None
    return reminder


def _read_open_attempt(
    snapshot: EvidenceSelectionSnapshot, item_id: WorkItemId, attempt_id: AttemptId
) -> OpenHookAttempt | None:
    facts = snapshot.read_item_status(item_id)
    if facts is None or stored_state.live_work_state(facts.work_item.state) is None:
        return None
    attempt = next((entry for entry in facts.attempts if entry.attempt_id == attempt_id), None)
    return None if attempt is None else OpenHookAttempt(facts, attempt)


def _caller_owns_attempt(
    snapshot: EvidenceSelectionSnapshot,
    attempt: query_models.ItemStatusAttemptFacts,
    caller: TaskId,
    observed_at: datetime,
) -> bool:
    """Match a current worker lease or the verified accepted brief's owner."""
    authority = authority_operations.attempt_authority_status(snapshot, attempt.attempt_id, observed_at)
    if (
        authority is not None
        and authority.status is authority_models.AttemptLeaseStatus.ACTIVE
        and authority.task_id == caller
    ):
        return True
    brief = review_status.read_current_brief(attempt, attempt.brief_reference, snapshot)
    return not isinstance(brief, work_brief_models.WorkBriefFailure) and brief.owner_task_id == caller


def eligible_branch_attempts(
    opened: CheckoutStore,
    bindings: tuple[query_models.BranchOwnerFacts, ...],
    caller: TaskId | None,
    observed_at: datetime,
) -> Iterator[OpenHookAttempt]:
    """Require ownership with an identity, or a non-default branch when identity is absent."""
    if caller is None:
        if not bindings or opened.branch == "main":
            return
        default = git_root.default_target_branch(opened.source_checkout)
        if default is None or opened.branch == default:
            return
    for binding in bindings:
        with opened.store.evidence_snapshot() as snapshot:
            selected = _read_open_attempt(snapshot, binding.work_item_id, binding.attempt_id)
            if selected is None or selected.attempt.branch != opened.branch:
                continue
            owned = caller is None or _caller_owns_attempt(snapshot, selected.attempt, caller, observed_at)
        if owned:
            yield selected


def caller_open_attempts(opened: CheckoutStore, caller: TaskId, observed_at: datetime) -> Iterator[OpenHookAttempt]:
    """Find owned work across branches for the caller-specific fallback paths."""
    for record in opened.store.read_current_action_snapshot(observed_at).attempts:
        with opened.store.evidence_snapshot() as snapshot:
            selected = _read_open_attempt(snapshot, record.work_item_id, record.attempt)
            if selected is None or not _caller_owns_attempt(snapshot, selected.attempt, caller, observed_at):
                continue
        yield selected


class ReviewPhase(Enum):
    PENDING = "pending"
    CONTINUED = "continued"
    NEXT_CHECKPOINT = "next-checkpoint"


type HookReview = ReviewPhase | query_models.ReadyReviewVerdict


type ReadableHookCheckpoint = (
    query_models.ContinuingCurrentCheckpoint
    | query_models.TerminalCurrentCheckpoint
    | query_models.FinalHumanStepsCurrentCheckpoint
)


class HookAttemptStatus(NamedTuple):
    attempt: query_models.ItemStatusAttempt
    checkpoint: ReadableHookCheckpoint
    review: HookReview
    merge_readiness: query_models.MergeReadiness | None


def readable_checkpoint(checkpoint: query_models.CurrentCheckpoint) -> ReadableHookCheckpoint | None:
    match checkpoint:
        case query_models.UnreadableCurrentCheckpoint():
            return None
        case (
            query_models.ContinuingCurrentCheckpoint()
            | query_models.TerminalCurrentCheckpoint()
            | query_models.FinalHumanStepsCurrentCheckpoint()
        ):
            return checkpoint
        case _ as unreachable:
            assert_never(unreachable)


def project_hook_attempt(
    opened: CheckoutStore, selected: OpenHookAttempt, observed_at: datetime
) -> HookAttemptStatus | None:
    status = project_item_status(opened, selected, observed_at)
    if status is None:
        return None
    attempt = next((entry for entry in status.attempts if entry.attempt_id == selected.attempt.attempt_id), None)
    if attempt is None or (checkpoint := readable_checkpoint(attempt.current_checkpoint)) is None:
        return None
    return HookAttemptStatus(
        attempt, checkpoint, review_for_hooks(status.review_verdict, checkpoint), status.merge_readiness
    )


def review_for_hooks(verdict: query_models.ReviewVerdict, checkpoint: ReadableHookCheckpoint) -> HookReview:
    """Classify review progress independently of PR publication readiness."""

    match verdict:
        case query_models.NoReviewVerdict() | query_models.ReturnedForCorrectionVerdict():
            return ReviewPhase.PENDING
        case query_models.AcceptedAndContinuedVerdict():
            return ReviewPhase.CONTINUED
        case query_models.CheckpointAcceptedVerdict(checkpoint=accepted):
            return ReviewPhase.NEXT_CHECKPOINT if accepted == checkpoint.checkpoint_id else ReviewPhase.PENDING
        case query_models.ReadyReviewVerdict():
            return verdict
        case _ as unreachable:
            assert_never(unreachable)


def continued_review_covers_branch_tip(opened: CheckoutStore, attempt_id: AttemptId, branch_tip: str | None) -> bool:
    """Keep applicable coverage when the branch is gone or its observed tip is still the reviewed candidate."""
    with opened.store.evidence_snapshot() as snapshot:
        attempt = snapshot.read_attempt_context(attempt_id)
        if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
            return False
        _, continued = snapshot.read_active_routing(attempt)
        ready = review_operations.applicable_continued_review(snapshot, snapshot, attempt, continued)
    return ready is not None and (branch_tip is None or branch_tip == ready.review.candidate)


def _checkout_assignments(
    words: tuple[LiteralWord, ...], cursor: int, checkout_environment: dict[str, str], *, env_arguments: bool
) -> int:
    while cursor < len(words):
        word = words[cursor]
        if not (is_assignment_argument(word) if env_arguments else word.shell_assignment):
            break
        variable, _, value = word.value.partition("=")
        if variable in _GIT_CHECKOUT_ENVIRONMENT:
            checkout_environment[variable] = value
        cursor += 1
    return cursor


def _command_executable_index(words: tuple[LiteralWord, ...], checkout_environment: dict[str, str]) -> int:
    # Bash's command -v and -V report lookup results. Only -p and -- can prefix execution.
    cursor = _checkout_assignments(words, 0, checkout_environment, env_arguments=False)
    while cursor < len(words) and words[cursor].value == "command":
        cursor += 1
        if cursor < len(words) and words[cursor].value == "-p":
            cursor += 1
        if cursor < len(words) and words[cursor].value == "--":
            cursor += 1
    if cursor < len(words) and Path(words[cursor].value).name == "env":
        cursor = _checkout_assignments(words, cursor + 1, checkout_environment, env_arguments=True)
    return cursor


def _checkout_command(words: tuple[LiteralWord, ...]) -> tuple[str, tuple[str, ...], dict[str, str]] | None:
    """Find a command that can cue and capture only its literal checkout selectors."""
    checkout_environment: dict[str, str] = {}
    cursor = _command_executable_index(words, checkout_environment)
    tokens = tuple(word.value for word in words)
    if cursor == len(tokens):
        return None
    executable = Path(tokens[cursor]).name
    if executable == "gh" and tokens[cursor + 1 : cursor + 2] == ("pr",):
        return ("pr-create" if tokens[cursor + 2 : cursor + 3] == ("create",) else "pr"), (), checkout_environment
    if executable != "git":
        return None
    cursor += 1
    git_options: list[str] = []
    while cursor < len(tokens):
        option = tokens[cursor]
        cursor += 1
        if option in _GIT_SYNC_COMMANDS or option == "push":
            return option, tuple(git_options), checkout_environment
        if option in _GIT_CHECKOUT_OPTIONS or option in {"-c", "--namespace", "--config-env"}:
            if cursor == len(tokens):
                return None
            if option in _GIT_CHECKOUT_OPTIONS:
                git_options.extend((option, tokens[cursor]))
            cursor += 1
        elif option.startswith(("--git-dir=", "--work-tree=")) or option == "--bare":
            git_options.append(option)
        elif not option.startswith(("--config-env=", "--namespace=")) and option not in _GIT_GLOBAL_FLAGS:
            return None
    return None


def _visible_command_reminders(cwd: Path, event: PostToolUse) -> tuple[str, ...]:
    operations: list[str] = []
    pr_reminders: list[str] = []
    outer_directories: list[Path] = []
    for tokens in literal_commands(event.tool_input.command):
        if tokens is SubshellBoundary.ENTER:
            outer_directories.append(cwd)
            continue
        if tokens is SubshellBoundary.LEAVE:
            cwd = outer_directories.pop()
            continue
        if len(tokens) == 2 and tokens[0].value == "cd" and (cwd / tokens[1].value).is_dir():
            cwd = cwd / tokens[1].value
            continue
        invocation = _checkout_command(tokens)
        if invocation is None:
            continue
        operation, git_options, checkout_environment = invocation
        is_sync = operation in _GIT_SYNC_COMMANDS
        if not is_sync and event.hook_event_name != "PostToolUse":
            continue
        try:
            source_checkout, shared_root = git_root.resolve_command_checkout_roots(
                cwd, git_options, checkout_environment
            )
            durable = resolve_durable_roots(shared_root)
            if not durable.database_path.is_file():
                continue
            if is_sync:
                operations.append(operation)
                continue
            reminder = _merge_readiness_reminder(
                source_checkout,
                durable,
                calling_task(event.session_id, event.agent_id),
                operation in {"push", "pr-create"},
            )
        except Exception:
            # One unavailable checkout or board should not suppress cues for the other visible commands.
            continue
        if reminder is not None and reminder not in pr_reminders:
            pr_reminders.append(reminder)
    sync_reminders = (f"{_SYNC_REMINDER} Visible Git commands: {', '.join(operations)}.",) if operations else ()
    return (*sync_reminders, *pr_reminders)


_RETURN_TO_DRAFT = "Return a PR already marked ready to draft before reporting that it stays draft."


def _closing_line_cue(line: str) -> str:
    return (
        "If the PR head is this commit, end the reply that reports the PR with exactly this line, filling only the "
        f"remaining placeholders: `{line}`"
    )


def _unreviewed_closing_line_cue(head_revision: str) -> str:
    return f"{_closing_line_cue(merge_readiness.unreviewed_pr_closing_line(head_revision))} {_RETURN_TO_DRAFT}"


def _ready_reviewed_head_reminder(
    opened: CheckoutStore,
    label: str,
    base_revision: str,
    checkpoint: ReadableHookCheckpoint,
) -> str:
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
        case _ as unreachable:
            assert_never(unreachable)
    reviewed_line = merge_readiness.reviewed_pr_closing_line(draft_state, opened.head_revision)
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
                f"confirm it, use `{merge_readiness.unreviewed_pr_closing_line(opened.head_revision)}` instead. "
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


def _unbound_branch_reminder(opened: CheckoutStore, caller: TaskId, observed_at: datetime) -> str | None:
    for selected in caller_open_attempts(opened, caller, observed_at):
        attempt_id = selected.attempt.attempt_id
        status = project_hook_attempt(opened, selected, observed_at)
        if status is None or not isinstance(status.merge_readiness, query_models.UnreviewedMergeReadiness):
            continue
        if status.review is ReviewPhase.NEXT_CHECKPOINT:
            continue
        if status.review is ReviewPhase.CONTINUED:
            branch_tip = git_root.resolve_local_ref_revision(
                opened.source_checkout, f"refs/heads/{status.attempt.branch}"
            )
            if continued_review_covers_branch_tip(opened, attempt_id, branch_tip):
                continue
        return (
            f"Pinboard unbound branch reminder: {opened.branch} has no live attempt binding, "
            f"and {selected.attempt.item_id} / {attempt_id} still needs a commissioned review. "
            "If this branch continues that work, inspect the open attempt and use its rebind and "
            "commissioned review route before inviting merge."
        )
    return None


def _merge_readiness_reminder(
    source_checkout: Path, durable: mcp_common.DurableRoots, caller: TaskId | None, warn_unbound: bool
) -> str | None:
    """Return PR guidance for a live attempt or a relevant command from an unbound branch."""
    opened = _open_resolved_checkout_store(source_checkout, durable)
    observed_at = datetime.now(UTC)
    branch_owners = opened.store.read_branch_owners(opened.branch)
    bindings = open_branch_bindings(branch_owners)
    if bindings:
        reminder = _bound_branch_reminder(opened, bindings, caller, observed_at)
    elif warn_unbound and caller is not None:
        reminder = _unbound_branch_reminder(opened, caller, observed_at)
    else:
        return None
    return current_attempt_reminder(opened, branch_owners, reminder)


def _bound_branch_reminder(
    opened: CheckoutStore,
    bindings: tuple[query_models.BranchOwnerFacts, ...],
    caller: TaskId | None,
    observed_at: datetime,
) -> str | None:
    selected = next(eligible_branch_attempts(opened, bindings, caller, observed_at), None)
    if selected is None:
        return None
    status = project_hook_attempt(opened, selected, observed_at)
    if status is None or status.merge_readiness is None:
        return None
    attempt_id = selected.attempt.attempt_id
    label = f"Pinboard merge-readiness reminder ({selected.attempt.item_id} / {attempt_id} on {opened.branch})"
    if status.review is ReviewPhase.NEXT_CHECKPOINT:
        return f"{label}: checkpoint accepted. {NEXT_CHECKPOINT_GUIDANCE}"
    match status.merge_readiness:
        case query_models.UnreviewedMergeReadiness():
            if status.review is ReviewPhase.CONTINUED and continued_review_covers_branch_tip(
                opened, attempt_id, opened.head_revision
            ):
                return None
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
            return _ready_reviewed_head_reminder(opened, label, base_revision, status.checkpoint)
        case _ as unreachable:
            assert_never(unreachable)


def post_tool_use_main() -> int:
    """Emit non-blocking Git sync and PR review cues; always fail open."""
    if len(sys.argv) != 1:
        return 0
    try:
        event = msgspec.json.decode(sys.stdin.buffer.read(), type=PostToolUse)
    except OSError, msgspec.DecodeError:
        return 0
    if event.hook_event_name == "PostToolUseFailure" and Path(sys.argv[0]).name != "pinboard-claude-post-tool-use":
        return 0
    try:
        reminders = _visible_command_reminders(Path(event.cwd), event)
    except Exception:
        return 0
    if not reminders:
        return 0
    output = PostToolUseHookOutput(PostToolUseContext(event.hook_event_name, "\n".join(reminders)))
    print(msgspec.json.encode(output).decode())
    return 0
