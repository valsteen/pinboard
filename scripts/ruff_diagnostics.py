"""Select short repair guidance from Ruff's structured lint codes."""

import msgspec

COMPLEXITY_WARNING = (
    "Avoid `# noqa`, mechanical numbered splits, and collapsing exhaustive match arms into a bare `case _:`."
)
REPAIR_CARDS = {
    "PLR0912": (
        "Narrow inputs to the exact variants before dispatch.",
        "Combine cases that have the same behavior and name each remaining outcome.",
        "Extract cohesive domain helpers by responsibility so dispatch stays at the decision owner.",
        COMPLEXITY_WARNING,
    ),
    "PLR0915": (
        "Separate validation, decision, and effects at their existing boundaries.",
        "Extract cohesive domain helpers by responsibility, with explicit inputs and results.",
        COMPLEXITY_WARNING,
    ),
    "C901": (
        "Give each product decision one owner.",
        "Separate the decision from conversions and effects so each function has one reason to branch.",
        "Keep exhaustive matches where the owner distinguishes a closed family.",
        COMPLEXITY_WARNING,
    ),
    "PLC0415": (
        "Move the import to the top level of the module.",
        "If the move exposes an import cycle, trace the dependencies and break the cycle at its source.",
        "Avoid hiding the dependency with an inline import or `# noqa`.",
    ),
}


class RuffDiagnostic(msgspec.Struct, frozen=True):
    code: str | None


def render_repair_cards(output: str) -> str:
    """Render one card per selected code in project priority order."""
    try:
        diagnostics = msgspec.json.decode(output, type=list[RuffDiagnostic])
    except msgspec.DecodeError:
        return ""
    codes = {diagnostic.code for diagnostic in diagnostics}
    return "".join(
        f"\nRepair Card ({code})\n" + "".join(f"  {line}\n" for line in card)
        for code, card in REPAIR_CARDS.items()
        if code in codes
    )
