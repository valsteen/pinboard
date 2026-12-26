"""Wire records and PR guidance for current candidate review coverage."""

from typing import Literal, assert_never

import msgspec

from pinboard.application import work_brief_models


class UnreviewedMergeReadiness(
    msgspec.Struct, tag="unreviewed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    base_revision: str
    guidance: str


class ReadyReviewedMergeReadiness(
    msgspec.Struct, tag="ready-reviewed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    candidate_revision: str
    base_revision: str
    guidance: str


type MergeReadiness = UnreviewedMergeReadiness | ReadyReviewedMergeReadiness


def reviewed_pr_closing_line(draft_state: str, head: str) -> str:
    return f"PR <n> is {draft_state} at {head}; independent review covers this head."


def unreviewed_pr_closing_line(head: str) -> str:
    return f"PR <n> stays draft at {head}; this head is not reviewed."


def _pr_closing_line_rule(draft_state: Literal["draft", "<draft|ready>"]) -> str:
    """State when each closing line applies; item status observes neither the PR head nor the target."""
    return (
        " End a reply that reports a PR you opened or updated with exactly one line. Only if an independent ready "
        "review covers the PR's exact head and the target has not moved past the reviewed base, use "
        f"`{reviewed_pr_closing_line(draft_state, '<head>')}` Otherwise return a PR already marked ready to draft, "
        f"then use `{unreviewed_pr_closing_line('<head>')}`"
    )


def unreviewed_merge_readiness(base_revision: str) -> UnreviewedMergeReadiness:
    return UnreviewedMergeReadiness(
        base_revision,
        "No current ready candidate review covers this branch head. Keep any PR draft; "
        "do not mark it ready or invite merge until an independent ready review covers "
        "the exact current head on the current target base." + _pr_closing_line_rule("<draft|ready>"),
    )


def ready_reviewed_merge_readiness(
    candidate_revision: str,
    base_revision: str,
    disposition: work_brief_models.CheckpointDisposition,
) -> ReadyReviewedMergeReadiness:
    match disposition:
        case work_brief_models.ContinueCheckpointDisposition():
            guidance = (
                f"Independent ready review covers continuing checkpoint candidate {candidate_revision} on base "
                f"{base_revision}. Keep any PR draft and do not invite landing. Accept the reviewed checkpoint "
                "and advance to the next checkpoint step in this turn, subject to any explicit hold, unresolved "
                "decision, or missing access." + _pr_closing_line_rule("draft")
            )
        case work_brief_models.TerminalCheckpointDisposition() | work_brief_models.FinalHumanStepsDisposition():
            guidance = (
                f"Independent ready review covers candidate {candidate_revision} on base {base_revision}. "
                f"Closeout next step: verify the target branch has not moved past {base_revision} "
                f"(and any PR head matches {candidate_revision}). If the target moved, sync the attempt branch, "
                "inspect the conflict hunks, resolve non-ambiguous conflicts and obtain fresh review in this turn. "
                "For a single-range commission, use refresh-base and independent merge-delta review for a linear "
                "move with ready review of the prior Git commit, unchanged reviewed authorities, and a clean resulting "
                "commit. For other cases use return-for-correction, rebind, resubmit, and obtain fresh full candidate "
                "review. For a combined early continuation, rebind with the same early_landing and a refreshed "
                "followup_preimage. Keep any PR draft until fresh review covers the result. "
                "With current target and review coverage, report "
                "what changed, review coverage, and agreed work left (or none), recommend an available draft PR, "
                "and offer permitted direct merge." + _pr_closing_line_rule("<draft|ready>")
            )
        case _ as unreachable:
            assert_never(unreachable)
    return ReadyReviewedMergeReadiness(candidate_revision, base_revision, guidance)
