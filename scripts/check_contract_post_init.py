"""Reject `__post_init__` validation on MCP contract records and application query projections.

A result Pinboard constructs and sends narrows statically: its declared field types admit only the values its
producer can create, so a construction-time check either never fires or turns a producer defect into a crash after
the work succeeded. The check reports every class that defines `__post_init__` in an MCP contract module (each
`src/pinboard/mcp/*contracts.py`, including modules added later) and in `src/pinboard/application/query_models.py`.
A class keeps its `__post_init__` only through an entry in `EXEMPTIONS` naming one of the two reasons in
`ExemptionReason`, and an exemption that matches no reported class fails the check so the list cannot go stale. This
module is outside the installed application and runs in process from the `verify-repo` group of `scripts/verify.py`.
"""

import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

PRODUCTION_ROOT = Path("src/pinboard")
CONTRACT_MODULES = "mcp/*contracts.py"
PROJECTION_MODULES = ("application/query_models.py",)


class ExemptionReason(Enum):
    EXTERNAL_INPUT = "External-input validation at a decoding boundary."
    CROSS_FIELD_INVARIANT = "A cross-field invariant that no declared type can express."


@dataclass(frozen=True, slots=True)
class PostInitClass:
    module: str
    qualified_name: str
    line: int


@dataclass(frozen=True, slots=True)
class Exemption:
    module: str
    qualified_name: str
    reason: ExemptionReason


def _exempt(module: str, reason: ExemptionReason, *names: str) -> tuple[Exemption, ...]:
    return tuple(Exemption(module, name, reason) for name in names)


EXEMPTIONS = (
    *_exempt("application/query_models.py", ExemptionReason.EXTERNAL_INPUT, "AttemptReconciliation"),
    *_exempt("mcp/consolidation_contracts.py", ExemptionReason.EXTERNAL_INPUT, "ConfirmRequest"),
    *_exempt(
        "mcp/contracts.py",
        ExemptionReason.EXTERNAL_INPUT,
        "SelectedParallelPreviewRequest",
        "FixtureRepeatRecipe",
        "CancellationConfirmRequest",
    ),
    # Each record relates values that no field type can tie together; the comment names the relation.
    *_exempt(
        "mcp/contracts.py",
        ExemptionReason.CROSS_FIELD_INVARIANT,
        # The character range spans exactly the returned text.
        "EvidenceReadPage",
        "FixtureReviewPage",
        # Byte totals equal the sum of their parts and stay within the requested budget.
        "BriefSourceBatchResult",
        # The invocation is derived from the action identity, its authority and the selected roots.
        "ActionView",
        # The restore starter restores the same candidate the recovery names.
        "CandidateRecoveryPresent",
        # Nested reuse evidence is eligible exactly when it names no blocker; its field cannot hold a split union.
        "CorrectionReviewEvidence",
        # A review launch is present exactly when the next operation is a review, and binds the inspected subject.
        "NonterminalAttemptInspectionSuccess",
        # The effect, state and surfaces derive from the auxiliary setting, directory and probe effects.
        "TracePreflightResult",
        # The changed surfaces belong to the committed action kind, and only completion carries local cleanup.
        "CommittedTransitionResult",
        # Prompt reference flags report only effects that the changed surfaces name.
        "PublishedJobReady",
        # The ready-record starter and protected snapshot bind the commissioned review subject.
        "_ReviewJobReady",
    ),
)


def _classes(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], ast.ClassDef]]:
    for child in ast.iter_child_nodes(node):
        match child:
            case ast.ClassDef(name=name):
                yield (*scope, name), child
                yield from _classes(child, (*scope, name))
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
                yield from _classes(child, (*scope, name))
            case _:
                yield from _classes(child, scope)


def post_init_classes(module: str, source: str) -> tuple[PostInitClass, ...]:
    """Return every class in one module whose own body defines `__post_init__`."""
    return tuple(
        PostInitClass(module, ".".join(scope), node.lineno)
        for scope, node in _classes(ast.parse(source, filename=module), ())
        if any(
            isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef) and statement.name == "__post_init__"
            for statement in node.body
        )
    )


def violations(classes: Sequence[PostInitClass], exemptions: Sequence[Exemption]) -> tuple[str, ...]:
    """Describe each unexempted `__post_init__` class and each exemption that matches nothing reported."""
    exempted = {(value.module, value.qualified_name) for value in exemptions}
    reported = {(value.module, value.qualified_name) for value in classes}
    unexempted = tuple(
        f"src/pinboard/{value.module}:{value.line}: {value.qualified_name} defines __post_init__. Narrow its field "
        "types, split it into per-state records, or move the rule to its producer so the declared type admits only "
        "values the producer creates; exempt it in scripts/check_contract_post_init.py only for external-input "
        "decoding or a cross-field invariant no declared type can express."
        for value in classes
        if (value.module, value.qualified_name) not in exempted
    )
    stale = tuple(
        f"scripts/check_contract_post_init.py: exemption for src/pinboard/{value.module}: {value.qualified_name} "
        "matches no class defining __post_init__; remove it."
        for value in exemptions
        if (value.module, value.qualified_name) not in reported
    )
    return (*unexempted, *stale)


def gated_modules(production: Path) -> tuple[Path, ...]:
    """Return every MCP contract module and application projection module the check covers."""
    return (
        *sorted(production.glob(CONTRACT_MODULES)),
        *(production / module for module in PROJECTION_MODULES),
    )


def check_production_tree(root: Path) -> tuple[str, ...]:
    """Check the repository's gated modules against the declared exemptions."""
    production = root / PRODUCTION_ROOT
    classes = tuple(
        value
        for path in gated_modules(production)
        for value in post_init_classes(path.relative_to(production).as_posix(), path.read_text(encoding="utf-8"))
    )
    return violations(classes, EXEMPTIONS)
