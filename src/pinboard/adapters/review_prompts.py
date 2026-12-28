"""Render candidate review sections for diff shape and base reconciliation."""

from typing import assert_never

from pinboard.application import base_advances
from pinboard.application.diff_shape import (
    DiffShapeElevated,
    DiffShapeSummary,
    format_diff_shape_summary,
)

CANDIDATE_REVIEW_RETURN = (
    "Return a complete verdict for this exact candidate, acceptance-criterion evidence, required verification, "
    "and actionable findings with file locations. Whole-seam enumeration applies in every round and for every diff "
    "shape. For a finding on a closed-family escape, a silent default or a missing sibling consumer, enumerate every "
    "matching site on the touched seam across the diff and the owning module in this one verdict, with file and "
    "symbol for each. Do not report one sample and leave the rest for a later round. In an amendment-delta or "
    "merge-delta review, such a finding is itself a demonstrated coverage gap that permits a sweep of that seam only. "
    "Accepted non_scope bounds the sweep. Classify every prior evidence family as reused, revalidated, "
    "or stale; justify reuse from unchanged relationships, reread changed owners and neighboring contracts or "
    "consumers, and never treat an unchanged hash alone as sufficient. Apply accepted non_scope and each declared "
    "best-effort heuristic's boundary. A blocking finding must cite an in-scope contract or supported-path "
    "counterexample. Report out-of-boundary cases as observations or human scope questions. "
    "Report the candidate, brief digest and "
    "result digest actually reviewed. Do not accept, complete, change lifecycle, or write candidate files; the "
    "invoking outcome task owns acceptance and preserves your review."
)

INITIAL_SEAM_SWEEP = (
    "First-Round Seam Sweep\n"
    "Run this sweep when the candidate introduces or reshapes a shared state, lifecycle or projection owner, changes "
    "what an existing helper or snapshot signature means, or consolidates 2 or more callers. Otherwise skip it. "
    "Check all 4 points on every owner, signature or consolidation that met the trigger, and report all findings in "
    "this one verdict:\n"
    "1. One closed transition owner returns outcomes that callers must handle (for example a Rust #[must_use] enum), "
    "with no parallel shadow flags.\n"
    "2. No optional identity or boolean is overloaded to carry policy (for example an Option<Id> whose absence means "
    "'skip the check').\n"
    "3. A changed meaning behind an existing helper or snapshot signature breaks that signature, or every production "
    "and test caller is audited.\n"
    "4. Tests cover orthogonal interleavings: partial or timed-out reads, consecutive quiet and fault lifecycle "
    "transitions, and mid-flight mutations.\n"
    "Accepted non_scope, declared best-effort limits and the supported-path requirement for blocking findings still "
    "bound this sweep."
)


def diff_shape_prompt(summary: DiffShapeSummary, *, correction_round: bool) -> str:
    """Format the diff-shape, round-delta, and elevated next-sibling prompt lines."""
    formatted = format_diff_shape_summary(summary)
    if not isinstance(summary.signal, DiffShapeElevated):
        return formatted
    focus = (
        " Look first in the correction delta for a plausible sibling of a newly expanded or re-touched mechanism. "
        "If the delta is unavailable or offers no plausible sibling, use retouch hotspots or scattered files."
        if correction_round
        else ""
    )
    return (
        f"{formatted}"
        "\n- Next-Sibling Memory-Site Check:"
        " If you already have a finding that requires whole-seam enumeration, enumerate that seam and skip the sibling "
        f"search. Only when no such finding exists, search for a plausible next sibling.{focus} In a touched closed "
        "family, start with the siblings that lack a new test. If the search confirms such a finding, enumerate its "
        "whole seam. If there is no plausible sibling, explain why the change is a one-off. "
        "For each sibling, identify file, symbol, and enforcement sites under the current design. "
        "Inspect the touched subsystem for parallel hand-synced inventories or formatters. "
        "Flag even 1 avoidable memory-enforced subset check or new single-variant policy predicate on an "
        "already-closed enum or sealed type within the accepted contract. Apply accepted non_scope before selecting "
        "a sibling. Check declared best-effort heuristics against their supported behavior. Cases beyond that "
        "boundary are observations or human scope questions."
    )


def base_advance_prompt(context: base_advances.ReviewBaseContext | None) -> str:
    """Render the same product check for all review routes that follow base reconciliation."""
    match context:
        case None:
            return ""
        case base_advances.BaseAdvance(source=source, previous_base_revision=previous, accepted_base_revision=accepted):
            evidence = f"Verified base change ({source}): {previous} to {accepted}."
        case base_advances.HistoricalBaseReconciliation(source=source, history_id=history_id):
            evidence = (
                f"The {source} receipt {history_id} does not identify both bases. "
                "Check for behavioral overlap without assuming a specific base change."
            )
        case _ as unreachable:
            assert_never(unreachable)
    return (
        "\n\nProduct-Gap and No-Op Exclusion Audit\n"
        f"{evidence} Compare target and branch behavior even after a clean merge on disjoint paths. "
        "Check the owning contract and direct consumers for bypassed obligations. Check each new exclusion, "
        "no-op or fallback for an independent domain reason or exact human decision, with observable contract "
        "tests that exercise the reason. Missing capability and a circular catch-all reason leave the obligation "
        "unresolved. Surface any positive product principles that cannot both hold, and proceed with obvious "
        "structural matches within the accepted contract. Apply accepted non_scope to both sides of the comparison."
    )
