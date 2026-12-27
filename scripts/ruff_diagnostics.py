"""Select short repair guidance from Ruff's structured lint codes."""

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
REPAIR_WARNING = "Avoid # noqa, mechanical file splits, and collapsing exhaustive matches."


class RuffDiagnostic(msgspec.Struct, frozen=True):
    code: str | None


def render_repair_cards(output: str) -> str:
    """Render one card per selected code, in the order Ruff first reports it."""
    try:
        diagnostics = msgspec.json.decode(output, type=list[RuffDiagnostic])
    except msgspec.DecodeError:
        return ""
    codes = dict.fromkeys(diagnostic.code for diagnostic in diagnostics)
    return "".join(
        f"\nRepair Card ({code})\n" + "".join(f"  {line}\n" for line in (*card, REPAIR_WARNING))
        for code in codes
        if code is not None and (card := REPAIR_CARDS.get(code)) is not None
    )
