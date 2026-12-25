"""Render pure reviewer prompt sections for diff shape and correction-round deltas."""

from pinboard.application.diff_shape import (
    DiffShapeElevated,
    DiffShapeSummary,
    format_diff_shape_summary,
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
        "already-closed enum or sealed type."
    )
