"""Present the repository's Ruff JSON output with short cards for selected complexity rules."""

from pathlib import Path

import msgspec

REPAIR_CARDS = {
    "C901": (
        "Give each product decision one owner.",
        "Separate the decision from conversions and effects so each function has one reason to branch.",
        "Keep exhaustive matches where the owner distinguishes a closed family.",
    ),
    "PLR0912": (
        "Narrow inputs to the exact variants before dispatch.",
        "Combine cases that have the same behavior and name each remaining outcome.",
        "Keep the typed exhaustiveness check at the decision owner.",
    ),
    "PLR0915": (
        "Separate validation, decision, and effects at their existing boundaries.",
        "Extract a cohesive operation with explicit inputs and a result its caller uses.",
        "Keep the main sequence visible and group each related operation together.",
    ),
}


class RuffLocation(msgspec.Struct, frozen=True):
    row: int
    column: int


class RuffFix(msgspec.Struct, frozen=True):
    applicability: str
    message: str


class RuffDiagnostic(msgspec.Struct, frozen=True):
    filename: str
    location: RuffLocation
    code: str
    message: str
    fix: RuffFix | None


def _render_diagnostic(diagnostic: RuffDiagnostic, root: Path) -> str:
    location = diagnostic.location
    path = Path(diagnostic.filename)
    filename = path.relative_to(root) if path.is_relative_to(root) else path
    fix = diagnostic.fix
    fixable = " [*]" if fix is not None and fix.applicability == "safe" else ""
    lines = [f"{filename}:{location.row}:{location.column}: {diagnostic.code}{fixable} {diagnostic.message}"]
    if fix is not None:
        fix_label = "unsafe fix" if fix.applicability == "unsafe" else "fix"
        lines.append(f"  {fix_label}: {fix.message}")
    if (card := REPAIR_CARDS.get(diagnostic.code)) is not None:
        lines.extend(("  Repair Card", *(f"  {line}" for line in card)))
    return "\n".join(lines)


def render_ruff_output(output: str, root: Path) -> str:
    """Format Ruff diagnostics or pass through an unexpected output body verbatim."""
    try:
        diagnostics = msgspec.json.decode(output, type=list[RuffDiagnostic])
    except msgspec.DecodeError:
        return output
    if not diagnostics:
        return "All checks passed!\n"
    errors = "error" if len(diagnostics) == 1 else "errors"
    return "\n".join(
        (*(_render_diagnostic(diagnostic, root) for diagnostic in diagnostics), f"Found {len(diagnostics)} {errors}.\n")
    )
