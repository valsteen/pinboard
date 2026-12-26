"""Project committed lifecycle results and their user-facing cleanup instructions."""

from shlex import quote
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files.models import ViewWarning
from pinboard.application import base_advances, query_models
from pinboard.mcp import contracts, execution


def local_cleanup_steps(cleanup: contracts.LocalCleanupPlanView) -> str:
    """Name the post-merge Git steps for the returned branch; the coordinator runs them after the commit."""
    match cleanup.disposition:
        case "retain":
            return f"Keep both the worktree and the local branch {cleanup.branch}, as the human asked. "
        case "remove":
            branch = quote(cleanup.branch)
            local_ref = f"refs/heads/{cleanup.branch}"
            origin_ref = f"refs/remotes/origin/{cleanup.branch}"
            return (
                "Apply this local cleanup in this turn from the primary checkout, through native exact-command "
                "approval. (1) Run `git worktree list --porcelain` and find the record whose branch is exactly "
                f"{local_ref}. Decode a quoted path. No record means the worktree is already absent. (2) Run "
                "`git worktree remove -- <path>` with that path quoted for the shell and without force. Git alone "
                "decides whether it can go, including for ignored files. (3) Run `git for-each-ref "
                f"--format='%(refname) %(objectname)' -- {quote(local_ref)} {quote(origin_ref)}` and compare only "
                "those exact refs. No local ref means the branch is already absent. (4) Only when both tips are "
                f"equal, run `git branch -D -- {branch}`. If the origin ref is absent or differs, keep the local "
                "branch and report its tip and the reason. (5) Report the worktree and the branch separately as "
                "deleted, already absent or kept, with any exact Git diagnostic or permission denial. A Git refusal "
                "leaves the item done. Keep this chat open in the surviving checkout. "
            )
        case _ as unreachable:
            assert_never(unreachable)


type TransitionCommit = tuple[
    contracts.ActionIdentity,
    int,
    int,
    Literal[True],
    Literal["committed"],
    Literal["do-not-retry"],
    contracts.PublicationSurfaces | contracts.ReferenceSurfaces | contracts.LedgerSurface,
]


def base_audit_continuation(evidence: base_advances.ReviewBaseContext | None) -> str:
    match evidence:
        case base_advances.BaseAdvance():
            return (
                "Run the Product-Gap and No-Op Exclusion check across the old and accepted base, including "
                "clean merges and disjoint paths. "
            )
        case base_advances.HistoricalBaseReconciliation(history_id=history_id):
            return (
                f"Rebind history {history_id} does not establish both base commits. Run the Product-Gap and "
                "No-Op Exclusion check using verified base evidence or review the full candidate. "
            )
        case None:
            return ""
        case _ as unreachable:
            assert_never(unreachable)


def transition_committed(
    commit: TransitionCommit,
    continuation: str,
    warning: ViewWarning | None,
    status: tuple[query_models.ItemStatus, contracts.LocalCleanupPlanView | msgspec.UnsetType],
    base_advance: base_advances.BaseAdvance | None,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    """Select the committed record whose status names whether its generated views need repair."""
    revision = str(commit[1])
    if warning is None:
        committed = (
            contracts.TransitionCommitted(
                "pinboard-mcp-transition-result/v1", "committed", *commit, continuation, None, *status
            )
            if base_advance is None
            else contracts.BaseAdvancedTransitionCommitted(
                "pinboard-mcp-transition-result/v2", "committed", *commit, continuation, None, *status, base_advance
            )
        )
        return execution.TypedOperationResult(committed, "committed", revision)
    warning_result = contracts.WarningResult(warning.message, warning.repair)
    warned = (
        contracts.TransitionCommittedWithWarning(
            "pinboard-mcp-transition-result/v1",
            "committed-with-warning",
            *commit,
            continuation,
            warning_result,
            *status,
        )
        if base_advance is None
        else contracts.BaseAdvancedTransitionCommittedWithWarning(
            "pinboard-mcp-transition-result/v2",
            "committed-with-warning",
            *commit,
            continuation,
            warning_result,
            *status,
            base_advance,
        )
    )
    return execution.TypedOperationResult(warned, "committed-warning", revision)


def transition_status_unavailable(
    commit: TransitionCommit,
    continuation: str,
    warning: ViewWarning | None,
    item_status: contracts.TransitionItemStatusUnavailable,
    cleanup: contracts.LocalCleanupPlanView | msgspec.UnsetType,
    base_advance: base_advances.BaseAdvance | None,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    warning_result = contracts.WarningResult(
        item_status.message if warning is None else f"{warning.message} {item_status.message}",
        item_status.recovery if warning is None else f"{warning.repair} {item_status.recovery}",
    )
    fields = (*commit, continuation + item_status.recovery, warning_result, item_status, cleanup)
    result = (
        contracts.TransitionCommittedStatusUnavailable(
            "pinboard-mcp-transition-result/v1", "committed-with-warning", *fields
        )
        if base_advance is None
        else contracts.BaseAdvancedTransitionCommittedStatusUnavailable(
            "pinboard-mcp-transition-result/v2", "committed-with-warning", *fields, base_advance
        )
    )
    return execution.TypedOperationResult(result, "committed-warning", str(commit[1]))
