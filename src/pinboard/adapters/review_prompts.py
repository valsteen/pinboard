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
    "and actionable findings with file locations. Classify every prior evidence family as reused, revalidated, "
    "or stale; justify reuse from unchanged relationships, reread changed owners and neighboring contracts or "
    "consumers, and never treat an unchanged hash alone as sufficient. Apply accepted non_scope and each declared "
    "best-effort heuristic's boundary. A blocking finding must cite an in-scope contract or supported-path "
    "counterexample. Report out-of-boundary cases as observations or human scope questions. "
    "Report the candidate, brief digest and "
    "result digest actually reviewed. Do not accept, complete, change lifecycle, or write candidate files; the "
    "invoking outcome task owns acceptance and preserves your review."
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
        f"{focus} Identify a plausible next sibling (in a touched closed family, pick at least one sibling "
        "lacking a new test rather than an already-tested sibling), or explain why the change is a one-off. "
        "For a sibling, identify file, symbol, and enforcement sites under the current design. "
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
