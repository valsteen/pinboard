"""Render pure reviewer prompt sections for diff shape and correction-round deltas."""

from pinboard.application.diff_shape import (
    DiffShapeElevated,
    DiffShapeSummary,
    RetouchHistoryObserved,
    RetouchSource,
    RoundDeltaSummary,
)

_PROMPT_SHAPE_LIMIT = 3


def _round_delta_prompt(delta: RoundDeltaSummary) -> str:
    facts = [f"{len(delta.newly_added_files)} paths newly in the diff", f"{len(delta.modified_files)} modified paths"]
    if delta.newly_added_files:
        facts.append("new paths " + ", ".join(repr(path) for path in delta.newly_added_files[:_PROMPT_SHAPE_LIMIT]))
    if delta.modified_files:
        facts.append("modified paths " + ", ".join(repr(path) for path in delta.modified_files[:_PROMPT_SHAPE_LIMIT]))
    facts.extend(
        f"{cluster.directory!r} has {cluster.changed_file_count} delta files"
        for cluster in delta.delta_directory_clusters[:_PROMPT_SHAPE_LIMIT]
    )
    return "\n- Correction delta (path appearances and +/- text-body changes): " + ", ".join(facts) + "."


def diff_shape_prompt(summary: DiffShapeSummary, *, correction_round: bool) -> str:
    """Format the diff-shape, round-delta, and elevated next-sibling prompt lines."""
    signal = summary.signal
    facts: list[str] = []
    if isinstance(signal, DiffShapeElevated):
        facts.extend(
            (
                f"{summary.changed_file_count} changed files",
                f"{summary.total_hunks} hunks (+{summary.total_added_lines}/-{summary.total_deleted_lines} lines)",
                f"{summary.correction_return_count} correction returns",
            )
        )
    facts.extend(
        f"{cluster.directory!r} has {cluster.changed_file_count} changed files"
        for cluster in summary.directory_clusters[:_PROMPT_SHAPE_LIMIT]
    )
    facts.extend(f"{file.path!r} has {file.hunk_count} hunks" for file in summary.scattered_files[:_PROMPT_SHAPE_LIMIT])
    history = summary.retouch_history
    if isinstance(history, RetouchHistoryObserved):
        facts.extend(
            f"{hotspot.path!r} was touched in {hotspot.touch_count} {history.source.value}"
            for hotspot in history.hotspots[:_PROMPT_SHAPE_LIMIT]
        )
        if history.source == RetouchSource.SUBMISSIONS:
            facts.append("submission touches count path appearances and +/- text-body changes")
    elif isinstance(signal, DiffShapeElevated):
        facts.append("retouch history unavailable")
    lines: list[str] = []
    if isinstance(signal, DiffShapeElevated):
        triggers = ", ".join(trigger.value for trigger in signal.triggers)
        lines.append(f"\n- Elevated diff shape ({triggers}): {', '.join(facts)}.")
    elif facts:
        lines.append(f"\n- Diff shape: {', '.join(facts)}.")
    if summary.round_delta is not None:
        lines.append(_round_delta_prompt(summary.round_delta))
    if (
        isinstance(history, RetouchHistoryObserved) and history.source == RetouchSource.SUBMISSIONS
    ) or summary.round_delta is not None:
        lines.append("\n- Use the exact candidate patches to compare binary payloads and file modes.")
    if isinstance(signal, DiffShapeElevated):
        focus = (
            " Look first in the correction delta for a plausible sibling of a newly expanded or re-touched mechanism. "
            "If the delta is unavailable or offers no plausible sibling, use retouch hotspots or scattered files."
            if correction_round
            else ""
        )
        lines.append(
            "\n- Next-Sibling Memory-Site Check:"
            f"{focus} Identify a plausible next sibling (in a touched closed family, pick at least one sibling "
            "lacking a new test rather than an already-tested sibling), or explain why the change is a one-off. "
            "For a sibling, identify file, symbol, and enforcement sites under the current design. "
            "Inspect the touched subsystem for parallel hand-synced inventories or formatters. "
            "Flag even 1 avoidable memory-enforced subset check or new single-variant policy predicate on an "
            "already-closed enum or sealed type."
        )
    return "".join(lines)
