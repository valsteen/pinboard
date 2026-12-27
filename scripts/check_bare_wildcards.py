"""Report unguarded bare match wildcards without an exhaustiveness assertion in src/pinboard."""

import ast
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

PRODUCTION_ROOT = Path("src/pinboard")
REPAIR_CARD = (
    "  A. Closed family: name the remaining variants and finish with `case _ as unreachable: assert_never(unreachable)`."
    "\n     Keep the full family in the match. Avoid catch-all `if not isinstance(...)` prefilters."
    "\n  B. Mixed inputs: narrow the value at its producer or decoding boundary before matching."
    "\n  C. Open values: add an exact site exemption recording what the fallback handles."
)


@dataclass(frozen=True, slots=True)
class MatchSite:
    module: str
    scope: str
    subject: str

    def describe(self) -> str:
        return f"{self.scope} matches `{self.subject}`" if self.scope else f"module matches `{self.subject}`"


@dataclass(frozen=True, slots=True)
class BareWildcard:
    site: MatchSite
    line: int


@dataclass(frozen=True, slots=True)
class Exemption:
    site: MatchSite
    reason: str


EXEMPTIONS = (
    Exemption(
        MatchSite("adapters/files/root.py", "_default_target_branch", "result.returncode"),
        "git symbolic-ref can fail with statuses other than the recognized absent-ref status.",
    ),
    Exemption(
        MatchSite(
            "adapters/files/root.py",
            "_observe_target_ref",
            "_git_ancestry(cwd, revision, covering_revision, None).returncode",
        ),
        "A Git error leaves the relationship to the covering revision unknown.",
    ),
    Exemption(
        MatchSite(
            "adapters/files/root.py",
            "_observe_target_ref",
            "_git_ancestry(cwd, base_revision, revision, None).returncode",
        ),
        "A Git error leaves ancestry from the accepted base unknown.",
    ),
    Exemption(
        MatchSite(
            "adapters/files/root.py",
            "observe_target_base_freshness",
            "_git_ancestry(cwd, moved_local.revision, moved_remote.revision, None).returncode",
        ),
        "A Git error leaves the relationship between the local and remote target unknown.",
    ),
    Exemption(
        MatchSite("adapters/files/root.py", "observe_reviewed_diff_at_target", "applied.returncode"),
        "Unexpected Git exit statuses report an effect-boundary failure checking the diff.",
    ),
    Exemption(
        MatchSite("adapters/files/views.py", "_render_hold_receipt", "receipt.input_schema"),
        "Receipt history contains other schema strings for which this view has no hold detail.",
    ),
    Exemption(
        MatchSite(
            "adapters/review_operations.py",
            "continued_candidate_matches",
            "(receipt.action_kind, receipt.outcome_schema)",
        ),
        "Unrecognized recorded action/schema pairs carry no supported proof of a continued candidate.",
    ),
    Exemption(
        MatchSite("adapters/sqlite/migration/schema_unblockers_v12.py", "classify_holds", "held.item_state"),
        "The v12 reader validates stored state text and reports unrecognized held state labels.",
    ),
    Exemption(
        MatchSite("adapters/sqlite/state.py", "_validate_hold_receipts", "receipt.input_schema"),
        "The hold receipt validation pass skips other stored receipt schemas.",
    ),
    Exemption(
        MatchSite("application/decision_batches.py", "read_resume_resolution", "receipt.input_schema"),
        "Other stored schema strings do not record a recognized resume resolution.",
    ),
    Exemption(
        MatchSite("application/hotspot_map.py", "_delivery_item", "receipt.outcome_schema"),
        "Other completion outcome schema strings do not establish native delivery.",
    ),
    Exemption(
        MatchSite("application/lifecycle_packages.py", "_completion_input", "receipt.input_schema"),
        "Unrecognized stored completion schema text is a provenance failure.",
    ),
    Exemption(
        MatchSite("application/queries.py", "_decode_checkpoint_acceptance", "receipt.outcome_schema"),
        "An unsupported schema string marks the stored checkpoint acceptance receipt as damaged.",
    ),
    Exemption(
        MatchSite("cli/migration/schema_migration.py", "_authority", "version"),
        "The migration boundary rejects unsupported integer schema versions.",
    ),
    Exemption(
        MatchSite("cli/tool_contract.py", "describe_operation", "operation_id"),
        "User-selected operation text outside the presentation special cases is resolved by the command catalog.",
    ),
    Exemption(
        MatchSite("cli/work_state.py", "_close_decision_failure", "receipt.input_schema"),
        "Validation reports an unsupported stored close schema string.",
    ),
    Exemption(
        MatchSite("cli/work_state.py", "_rebind_receipt_failure", "receipt.input_schema"),
        "Validation reports an unsupported stored rebind schema string.",
    ),
    Exemption(
        MatchSite("mcp/contracts.py", "decode_transition_request", "kind"),
        "Caller-supplied action text outside the supported transition tags is invalid input.",
    ),
    Exemption(
        MatchSite("mcp/host_profiles.py", "select", "client.name"),
        "MCP clients can use any name. Unmeasured clients use the unmeasured profile.",
    ),
    Exemption(
        MatchSite("mcp/input_diagnostics.py", "minimal_argument_shape", "tool"),
        "MCP tool-name strings without a curated input shape have no diagnostic example.",
    ),
)


def _asserts_exhaustiveness(statement: ast.stmt) -> bool:
    match statement:
        case ast.Expr(value=ast.Call(func=func)) | ast.Return(value=ast.Call(func=func)):
            return (isinstance(func, ast.Name) and func.id == "assert_never") or (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "typing"
                and func.attr == "assert_never"
            )
        case _:
            return False


def _bare_wildcards(node: ast.AST, module: str, scope: tuple[str, ...]) -> Iterator[BareWildcard]:
    match node:
        case ast.ClassDef(name=name) | ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
            scope = (*scope, name)
        case ast.Match(subject=subject, cases=cases):
            for case in cases:
                if (
                    isinstance(case.pattern, ast.MatchAs)
                    and case.pattern.name is None
                    and case.pattern.pattern is None
                    and case.guard is None
                    and not any(_asserts_exhaustiveness(statement) for statement in case.body)
                ):
                    yield BareWildcard(MatchSite(module, ".".join(scope), ast.unparse(subject)), case.pattern.lineno)
        case _:
            pass
    for child in ast.iter_child_nodes(node):
        yield from _bare_wildcards(child, module, scope)


def bare_wildcards(module: str, source: str) -> tuple[BareWildcard, ...]:
    return tuple(_bare_wildcards(ast.parse(source, filename=module), module, ()))


def violations(wildcards: Sequence[BareWildcard], exemptions: Sequence[Exemption]) -> tuple[str, ...]:
    """Apply each exemption to exactly one site and fail when its selector stops matching uniquely."""
    counts = Counter(wildcard.site for wildcard in wildcards)
    exempted = {exemption.site for exemption in exemptions}
    bare = tuple(
        f"{PRODUCTION_ROOT / site.module}:{wildcard.line}: {site.describe()} with a bare `case _:`."
        f"\nRepair Card\n{REPAIR_CARD}"
        for wildcard in wildcards
        if (site := wildcard.site) not in exempted or counts[site] != 1
    )
    stale = tuple(
        f"scripts/check_bare_wildcards.py: exemption for {PRODUCTION_ROOT / site.module}: "
        f"{site.describe()} matches {counts[site]} bare wildcard arms; update or remove it."
        for exemption in exemptions
        if counts[site := exemption.site] != 1
    )
    return (*bare, *stale)


def check_production_tree(root: Path) -> tuple[str, ...]:
    production = root / PRODUCTION_ROOT
    wildcards = tuple(
        wildcard
        for path in sorted(production.rglob("*.py"))
        for wildcard in bare_wildcards(path.relative_to(production).as_posix(), path.read_text(encoding="utf-8"))
    )
    return violations(wildcards, EXEMPTIONS)
