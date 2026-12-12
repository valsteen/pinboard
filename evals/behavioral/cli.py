"""Command entry: decode arguments into one exact leaf command, then dispatch it exhaustively.

Leaves follow the representative path: export a skills revision, run a scenario set for one runtime, score,
compare (or report one variant), assess Codex reply substance, and total spend. ``tool-use`` reads the Pinboard tool
calls of every recorded run without a paid session.
"""

import argparse
import datetime
import hashlib
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import assert_never

import msgspec

from evals.behavioral import (
    agy_driver,
    codex_driver,
    decision,
    export,
    investigation,
    investigation_trials,
    oneshot,
    probe,
    processes,
    runner,
    scoring,
    spend,
    startup_pilot,
    substance,
    tool_use,
)
from evals.behavioral.credentials import default_source
from evals.behavioral.layout import Layout
from evals.behavioral.records import (
    AgyEffort,
    Assessed,
    AssessmentFailure,
    ClaudeEffort,
    Completed,
    CoverageResult,
    CoverageWindow,
    PinboardTool,
    RegisteredScenario,
    Scored,
    ScorerInput,
    ScoringFailure,
    write_new,
)
from evals.behavioral.scenarios import RegisteredSet, declared_exercise, exercise_path, load_set


@dataclass(frozen=True)
class Export:
    source: Path
    revision: str
    destination: Path


@dataclass(frozen=True)
class RunClaude:
    export: Path
    scenario_set: Path
    variant: str
    runs: int
    first_index: int
    model: str
    reasoning_effort: ClaudeEffort | None
    out: Path
    worlds: Path
    cap_usd: float
    jobs: int
    changed_tools: frozenset[str]


@dataclass(frozen=True)
class RunCodex:
    export: Path
    scenario_set: Path
    variant: str
    runs: int
    first_index: int
    model: str
    reasoning_effort: str
    out: Path
    worlds: Path
    cap_usd: float
    changed_tools: frozenset[str]


@dataclass(frozen=True)
class RunAgy:
    export: Path
    scenario_set: Path
    variant: str
    runs: int
    first_index: int
    model: str
    reasoning_effort: AgyEffort
    out: Path
    worlds: Path
    cap_usd: float
    jobs: int


@dataclass(frozen=True)
class ProbeCodex:
    export: Path
    name: str
    model: str
    reasoning_effort: str
    out: Path
    worlds: Path
    cap_usd: float


@dataclass(frozen=True)
class Score:
    out: Path
    cap_usd: float
    scores_per_run: int
    variants: tuple[str, ...]
    model: str


@dataclass(frozen=True)
class Assess:
    model: str
    out: Path
    cap_usd: float


@dataclass(frozen=True)
class Compare:
    out: Path
    scenario_set: Path
    baseline: str
    candidate: str
    changed_tools: frozenset[str]


@dataclass(frozen=True)
class ToolUse:
    out: Path


@dataclass(frozen=True)
class Report:
    out: Path
    scenario_set: Path
    variant: str


@dataclass(frozen=True)
class Spend:
    out: Path


@dataclass(frozen=True)
class InvestigationWorld:
    scenario_set: Path
    case_id: str
    out: Path


@dataclass(frozen=True)
class InvestigationCodex:
    export: Path
    scenario_set: Path
    case_id: str
    arm: str
    index: int
    out: Path
    worlds: Path
    batch: str


@dataclass(frozen=True)
class InvestigationClaude:
    export: Path
    scenario_set: Path
    case_id: str
    arm: str
    index: int
    out: Path
    worlds: Path
    batch: str


@dataclass(frozen=True)
class InvestigationAssess:
    scenario_set: Path
    key_directory: Path
    case_id: str
    arm: str
    index: int
    out: Path
    batch: str


@dataclass(frozen=True)
class StartupPilot:
    source: Path
    baseline_revision: str
    candidate_revision: str
    scenario_set: Path
    out: Path
    worlds: Path


@dataclass(frozen=True)
class ContinueStartupPilot:
    source: Path
    baseline_revision: str
    candidate_revision: str
    scenario_set: Path
    out: Path
    worlds: Path
    window_sha256: str


@dataclass(frozen=True)
class ContinueStoppedStartupPilot:
    source: Path
    baseline_revision: str
    candidate_revision: str
    scenario_set: Path
    out: Path
    worlds: Path
    window_sha256: str
    previous_result_sha256: str
    result: Path


@dataclass(frozen=True)
class CoverageCodex:
    source: Path
    revision: str
    export: Path
    scenario_set: Path
    variant: str
    runs_per_target: int
    maximum_seconds: int
    model: str
    reasoning_effort: str
    out: Path
    worlds: Path
    cap_usd: float
    accept_unknown_reviewer_price: bool


type Command = (
    Export
    | RunClaude
    | RunCodex
    | RunAgy
    | ProbeCodex
    | Score
    | Assess
    | Compare
    | ToolUse
    | Report
    | Spend
    | CoverageCodex
    | StartupPilot
    | ContinueStartupPilot
    | ContinueStoppedStartupPilot
    | InvestigationWorld
    | InvestigationCodex
    | InvestigationClaude
    | InvestigationAssess
)


def parser() -> argparse.ArgumentParser:  # noqa: PLR0915
    root = argparse.ArgumentParser(prog="python -m evals.behavioral", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    exporting = commands.add_parser("export", help="export and prepare one skills revision as a plugin root")
    exporting.add_argument("--source", type=Path, default=Path())
    exporting.add_argument("--revision", required=True)
    exporting.add_argument("--dest", type=Path, required=True)

    running = commands.add_parser("run", help="run a scenario set against one runtime").add_subparsers(
        dest="runtime", required=True
    )
    for runtime in ("claude", "codex", "agy"):
        leaf = running.add_parser(runtime)
        leaf.add_argument("--export", type=Path, required=True)
        leaf.add_argument("--scenario-set", type=Path, required=True)
        leaf.add_argument("--variant", required=True)
        leaf.add_argument("--runs", type=positive, required=True)
        leaf.add_argument("--first-index", type=positive, default=1)
        leaf.add_argument("--model", required=True)
        leaf.add_argument("--out", type=Path, required=True)
        leaf.add_argument("--worlds", type=Path, required=True)
        leaf.add_argument("--cap-usd", type=float, required=True)
        match runtime:
            case "claude":
                leaf.add_argument("--jobs", type=positive, default=1)
                leaf.add_argument("--reasoning-effort", type=claude_effort, default=None)
                add_changed_tool(leaf)
            case "codex":
                leaf.add_argument("--reasoning-effort", required=True)
                add_changed_tool(leaf)
            case "agy":
                leaf.add_argument("--jobs", type=positive, default=1)
                leaf.add_argument("--reasoning-effort", type=agy_effort, required=True)
            case _ as unreachable:
                assert_never(unreachable)

    probing = commands.add_parser("probe", help="prove runtime isolation cheaply").add_subparsers(
        dest="runtime", required=True
    )
    codex_probe = probing.add_parser("codex")
    codex_probe.add_argument("--export", type=Path, required=True)
    codex_probe.add_argument("--name", required=True)
    codex_probe.add_argument("--model", required=True)
    codex_probe.add_argument("--reasoning-effort", required=True)
    codex_probe.add_argument("--out", type=Path, required=True)
    codex_probe.add_argument("--worlds", type=Path, required=True)
    codex_probe.add_argument("--cap-usd", type=float, required=True)

    scoring_parser = commands.add_parser("score", help="blind-score recorded runs with the frozen checklist")
    scoring_parser.add_argument("--out", type=Path, required=True)
    scoring_parser.add_argument("--cap-usd", type=float, required=True)
    scoring_parser.add_argument("--scores-per-run", type=positive, default=1)
    scoring_parser.add_argument("--variant", action="append", default=[])
    scoring_parser.add_argument("--model", type=scorer_model, default=scoring.SCORER_MODEL)

    assessing = commands.add_parser("assess", help="assess whether Codex final replies carry the substance")
    assessing.add_argument(
        "--model", choices=(substance.ASSESSOR_MODEL, oneshot.CODEX_JUDGE), default=substance.ASSESSOR_MODEL
    )
    assessing.add_argument("--out", type=Path, required=True)
    assessing.add_argument("--cap-usd", type=float, required=True)

    comparing = commands.add_parser("compare", help="compare a baseline and a candidate per checklist rule")
    comparing.add_argument("--out", type=Path, required=True)
    comparing.add_argument("--scenario-set", type=Path, required=True)
    comparing.add_argument("--baseline", required=True)
    comparing.add_argument("--candidate", required=True)
    add_changed_tool(comparing)

    tooling = commands.add_parser("tool-use", help="per-run Pinboard tool calls read from recorded raw streams")
    tooling.add_argument("--out", type=Path, required=True)

    reporting = commands.add_parser("report", help="per-rule failures per run for one variant")
    reporting.add_argument("--out", type=Path, required=True)
    reporting.add_argument("--scenario-set", type=Path, required=True)
    reporting.add_argument("--variant", required=True)

    add_coverage_parser(commands)
    for name, help_text in (
        ("startup-pilot", "one paired Terra/high descriptive pilot; two hours and 30 USD admission cap"),
        (
            "startup-pilot-continue",
            "continue retained pilot; accept unpriced auxiliary approval usage within original window",
        ),
        ("startup-pilot-continue-stopped", "continue an exact stopped result into a fresh result destination"),
    ):
        pilot = commands.add_parser(name, help=help_text)
        pilot.add_argument("--source", type=Path, default=Path())
        for flag in ("baseline-revision", "candidate-revision"):
            pilot.add_argument(f"--{flag}", required=True)
        for flag in ("scenario-set", "out", "worlds"):
            pilot.add_argument(f"--{flag}", type=Path, required=True)
        if name in {"startup-pilot-continue", "startup-pilot-continue-stopped"}:
            pilot.add_argument("--window-sha256", required=True)
        if name == "startup-pilot-continue-stopped":
            pilot.add_argument("--previous-result-sha256", required=True)
            pilot.add_argument("--result", type=Path, required=True)

    spending = commands.add_parser("spend", help="itemize and total recorded spend")
    spending.add_argument("--out", type=Path, required=True)
    investigating = commands.add_parser(
        "investigation-world", help="build one registered fictional investigation world"
    )
    investigating.add_argument("--scenario-set", type=Path, required=True)
    investigating.add_argument("--case", required=True)
    investigating.add_argument("--out", type=Path, required=True)
    trial = commands.add_parser("investigation-codex", help="run one staged Luna-high investigation trial")
    trial.add_argument("--export", type=Path, required=True)
    trial.add_argument("--scenario-set", type=Path, required=True)
    trial.add_argument("--case", required=True)
    trial.add_argument("--arm", choices=("ordinary", "guidance", "structured"), required=True)
    trial.add_argument("--index", type=positive, required=True)
    trial.add_argument("--out", type=Path, required=True)
    trial.add_argument("--worlds", type=Path, required=True)
    trial.add_argument("--batch", required=True)
    claude_trial = commands.add_parser("investigation-claude", help="run two fresh Haiku sessions on one inquiry")
    for flag in ("export", "scenario-set", "out", "worlds"):
        claude_trial.add_argument(f"--{flag}", type=Path, required=True)
    claude_trial.add_argument("--case", choices=("bounded-heldout",), required=True)
    claude_trial.add_argument("--arm", choices=("guidance",), required=True)
    claude_trial.add_argument("--index", type=positive, required=True)
    claude_trial.add_argument("--batch", required=True)
    trial_assess = commands.add_parser("investigation-assess", help="blindly assess one recorded investigation")
    trial_assess.add_argument("--scenario-set", type=Path, required=True)
    trial_assess.add_argument("--key-directory", type=Path, required=True)
    trial_assess.add_argument("--case", required=True)
    trial_assess.add_argument("--arm", choices=("ordinary", "guidance", "structured"), required=True)
    trial_assess.add_argument("--index", type=positive, required=True)
    trial_assess.add_argument("--out", type=Path, required=True)
    trial_assess.add_argument("--batch", required=True)
    return root


def add_coverage_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    coverage = commands.add_parser(
        "coverage-codex", help="one timed s14/s16 operation-coverage batch; no comparison claim"
    )
    coverage.add_argument("--source", type=Path, default=Path())
    coverage.add_argument("--revision", required=True)
    coverage.add_argument("--export", type=Path, required=True)
    coverage.add_argument("--scenario-set", type=Path, required=True)
    coverage.add_argument("--variant", required=True)
    coverage.add_argument("--runs-per-target", type=positive, required=True)
    coverage.add_argument("--maximum-seconds", type=positive, required=True)
    coverage.add_argument("--model", required=True)
    coverage.add_argument("--reasoning-effort", required=True)
    coverage.add_argument("--out", type=Path, required=True)
    coverage.add_argument("--worlds", type=Path, required=True)
    coverage.add_argument("--cap-usd", type=float, required=True)
    coverage.add_argument("--accept-unknown-reviewer-price", action="store_true", required=True)


def add_changed_tool(leaf: argparse.ArgumentParser) -> None:
    leaf.add_argument(
        "--changed-tool",
        type=pinboard_tool,
        action="append",
        default=[],
        help="a Pinboard tool whose text the evaluated change alters; repeat for each, including both names of a rename",
    )


def pinboard_tool(value: str) -> str:
    try:
        checked: str = msgspec.convert(value, type=PinboardTool)
    except msgspec.ValidationError:
        raise argparse.ArgumentTypeError("must be a Pinboard tool name such as pinboard_dispatch") from None
    return checked


def claude_effort(value: str) -> ClaudeEffort:
    try:
        return ClaudeEffort(value)
    except ValueError:
        allowed = ", ".join(level.value for level in ClaudeEffort)
        raise argparse.ArgumentTypeError(f"must be one of {allowed}") from None


def agy_effort(value: str) -> AgyEffort:
    try:
        return AgyEffort(value)
    except ValueError:
        allowed = ", ".join(level.value for level in AgyEffort)
        raise argparse.ArgumentTypeError(f"must be one of {allowed}") from None


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def scorer_model(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("model must be non-empty")
    try:
        if value.startswith("gpt-") and value != oneshot.CODEX_JUDGE:
            raise argparse.ArgumentTypeError("unsupported Codex judge")
        oneshot.is_agy_model(value)
    except agy_driver.AgyUnavailableError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return value


def decode(arguments: Sequence[str]) -> Command:  # noqa: C901, PLR0912
    options = parser().parse_args(arguments)
    command: str = options.command
    match command:
        case "export":
            return Export(options.source, options.revision, options.dest)
        case "run":
            return decode_run(options)
        case "probe":
            return decode_probe(options)
        case "score":
            return Score(options.out, options.cap_usd, options.scores_per_run, tuple(options.variant), options.model)
        case "assess":
            return Assess(options.model, options.out, options.cap_usd)
        case "compare":
            return Compare(
                options.out, options.scenario_set, options.baseline, options.candidate, frozenset(options.changed_tool)
            )
        case "tool-use":
            return ToolUse(options.out)
        case "report":
            return Report(options.out, options.scenario_set, options.variant)
        case "spend":
            return Spend(options.out)
        case "investigation-world":
            return InvestigationWorld(options.scenario_set, options.case, options.out)
        case "investigation-codex":
            return InvestigationCodex(
                options.export,
                options.scenario_set,
                options.case,
                options.arm,
                options.index,
                options.out,
                options.worlds,
                options.batch,
            )
        case "investigation-claude":
            return InvestigationClaude(
                options.export,
                options.scenario_set,
                options.case,
                options.arm,
                options.index,
                options.out,
                options.worlds,
                options.batch,
            )
        case "investigation-assess":
            return InvestigationAssess(
                options.scenario_set,
                options.key_directory,
                options.case,
                options.arm,
                options.index,
                options.out,
                options.batch,
            )
        case "startup-pilot":
            return StartupPilot(
                options.source,
                options.baseline_revision,
                options.candidate_revision,
                options.scenario_set,
                options.out,
                options.worlds,
            )
        case "startup-pilot-continue":
            return ContinueStartupPilot(
                options.source,
                options.baseline_revision,
                options.candidate_revision,
                options.scenario_set,
                options.out,
                options.worlds,
                options.window_sha256,
            )
        case "startup-pilot-continue-stopped":
            return ContinueStoppedStartupPilot(
                options.source,
                options.baseline_revision,
                options.candidate_revision,
                options.scenario_set,
                options.out,
                options.worlds,
                options.window_sha256,
                options.previous_result_sha256,
                options.result,
            )
        case "coverage-codex":
            if options.runs_per_target > 6 or options.maximum_seconds > 10800 or not 0 < options.cap_usd <= 120:
                parser().error("coverage permits at most six runs per target, 10800 seconds and 120 known-priced USD")
            return CoverageCodex(
                options.source,
                options.revision,
                options.export,
                options.scenario_set,
                options.variant,
                options.runs_per_target,
                options.maximum_seconds,
                options.model,
                options.reasoning_effort,
                options.out,
                options.worlds,
                options.cap_usd,
                options.accept_unknown_reviewer_price,
            )
        case _:
            raise AssertionError(command)


def decode_run(options: argparse.Namespace) -> RunClaude | RunCodex | RunAgy:
    runtime: str = options.runtime
    match runtime:
        case "claude":
            return RunClaude(
                options.export,
                options.scenario_set,
                options.variant,
                options.runs,
                options.first_index,
                options.model,
                options.reasoning_effort,
                options.out,
                options.worlds,
                options.cap_usd,
                options.jobs,
                frozenset(options.changed_tool),
            )
        case "codex":
            return RunCodex(
                options.export,
                options.scenario_set,
                options.variant,
                options.runs,
                options.first_index,
                options.model,
                options.reasoning_effort,
                options.out,
                options.worlds,
                options.cap_usd,
                frozenset(options.changed_tool),
            )
        case "agy":
            return RunAgy(
                options.export,
                options.scenario_set,
                options.variant,
                options.runs,
                options.first_index,
                options.model,
                options.reasoning_effort,
                options.out,
                options.worlds,
                options.cap_usd,
                options.jobs,
            )
        case _:
            raise AssertionError(runtime)


def decode_probe(options: argparse.Namespace) -> ProbeCodex:
    runtime: str = options.runtime
    match runtime:
        case "codex":
            return ProbeCodex(
                options.export,
                options.name,
                options.model,
                options.reasoning_effort,
                options.out,
                options.worlds,
                options.cap_usd,
            )
        case _:
            raise AssertionError(runtime)


def run_plan(
    export_directory: Path,
    scenario_set: Path,
    variant: str,
    runs: int,
    first_index: int,
    model: str,
    out: Path,
    worlds: Path,
    window: processes.Window,
) -> runner.RunPlan:
    return runner.RunPlan(
        layout=Layout(out),
        worlds=worlds,
        export=export.load_export(export_directory),
        variant=variant,
        scenarios=load_set(scenario_set),
        first_index=first_index,
        runs=runs,
        model=model,
        window=window,
    )


def dispatch(command: Command) -> int:  # noqa: C901, PLR0912
    match command:
        case Export(source=source, revision=revision, destination=destination):
            record = export.export_revision(source, revision, destination, processes.Window(None))
            print(f"exported {record.commit} skills {record.skills_sha256} at {record.plugin_root}")
        case RunClaude() as c:
            return run_claude(c)
        case RunCodex() as c:
            return run_codex(c)
        case RunAgy() as c:
            return run_agy(c)
        case ProbeCodex() as c:
            return probe_codex(c)
        case Score() as c:
            report_skipped(score(c))
        case Assess() as c:
            report_skipped(
                substance.assess(
                    Layout(c.out),
                    spend.Budget(Layout(c.out), c.cap_usd, processes.Window(None), False),
                    c.model,
                )
            )
            print(substance.summarize(Layout(c.out)), end="")
        case Compare() as c:
            registered = load_set(c.scenario_set)
            print(decision.compare(Layout(c.out), registered.registration, c.baseline, c.candidate), end="")
            declared = declared_exercise(c.scenario_set, registered.registration) if c.changed_tools else {}
            print(
                decision.tool_use_compare(
                    Layout(c.out), registered.registration, declared, c.baseline, c.candidate, c.changed_tools
                ),
                end="",
            )
        case ToolUse(out=out):
            print(tool_use.report(Layout(out)), end="")
        case Report() as c:
            ids = [scenario.id for scenario in load_set(c.scenario_set).scenarios]
            print(decision.report(Layout(c.out), ids, c.variant), end="")
        case StartupPilot() as c:
            return startup_pilot.run(
                c.source, c.baseline_revision, c.candidate_revision, c.scenario_set, c.out, c.worlds
            )
        case ContinueStartupPilot() as c:
            return startup_pilot.continue_run(
                c.source, c.baseline_revision, c.candidate_revision, c.scenario_set, c.out, c.worlds, c.window_sha256
            )
        case ContinueStoppedStartupPilot() as c:
            return startup_pilot.continue_stopped_run(
                c.source,
                c.baseline_revision,
                c.candidate_revision,
                c.scenario_set,
                c.out,
                c.worlds,
                c.window_sha256,
                c.previous_result_sha256,
                c.result,
            )
        case CoverageCodex() as c:
            return coverage_codex(c)
        case Spend(out=out):
            print(spend.report(Layout(out)), end="")
        case InvestigationWorld(scenario_set=scenario_set, case_id=case_id, out=out):
            _, cases = investigation.load_set(scenario_set)
            selected = next((case for case in cases if case.id == case_id), None)
            if selected is None:
                parser().error(f"case {case_id} is not registered in {scenario_set}")
            inquiry = investigation.build_world(out, selected, processes.Window(None))
            print(f"built {selected.id} at {inquiry}")
        case InvestigationCodex() as trial:
            return run_investigation_codex(trial)
        case InvestigationClaude() as trial:
            return run_investigation_claude(trial)
        case InvestigationAssess() as assessment:
            return run_investigation_assess(assessment)
        case _ as unreachable:
            raise AssertionError(unreachable)
    return 0


def run_investigation_codex(command: InvestigationCodex) -> int:
    layout = Layout(command.out)
    budget = investigation_budget(layout, command.batch)
    result = investigation_trials.run(
        layout,
        budget,
        export.load_export(command.export),
        command.scenario_set,
        command.case_id,
        command.arm,
        command.index,
        command.worlds,
    )
    if result is None:
        print(f"reservation does not fit batch or aggregate headroom; {spend.report(layout)}", end="")
        return 1
    print(f"{result.case_id} {result.arm}: {result.outcome}; {spend.report(layout)}", end="")
    return 0 if result.outcome == "completed" else 1


def run_investigation_claude(command: InvestigationClaude) -> int:
    layout = Layout(command.out)
    budget = investigation_budget(layout, command.batch)
    records = investigation_trials.run_claude(
        layout,
        budget,
        export.load_export(command.export),
        command.scenario_set,
        command.case_id,
        command.arm,
        command.index,
        command.worlds,
    )
    if not records:
        print(f"reservation does not fit batch or aggregate headroom; {spend.report(layout)}", end="")
        return 1
    print(f"{command.case_id} {command.arm}: {len(records)} fresh session(s); {spend.report(layout)}", end="")
    return 0 if len(records) == 2 and all(record.outcome == "completed" for record in records) else 1


def run_investigation_assess(command: InvestigationAssess) -> int:
    layout = Layout(command.out)
    budget = investigation_budget(layout, command.batch)
    result = investigation_trials.assess(
        layout,
        budget,
        command.scenario_set,
        command.key_directory,
        command.case_id,
        command.arm,
        command.index,
    )
    if result is None:
        print("assessment reservation does not fit batch or aggregate headroom")
        return 1
    print(f"{result.case_id} {result.arm} assessment: {result.problem or 'recorded'}")
    print(spend.report(layout), end="")
    return 0 if result.problem is None else 1


def investigation_budget(layout: Layout, batch_id: str) -> spend.Budget:
    if not batch_id.isascii() or not batch_id.replace("-", "").isalnum():
        raise ValueError("batch must contain only ASCII letters, numbers and hyphens")
    recorded = spend.items(layout)
    if spend.main_usage_unknown(layout) or any(a.reviewer_usage for _, a in layout.codex_accounting()):
        raise ValueError("previous session cost is unknown; no paid trial may start")
    spent = spend.total(recorded)
    previous: list[investigation_trials.Batch] = [
        msgspec.json.decode(path.read_bytes(), type=investigation_trials.Batch)
        for path in (layout.root / "batches").glob("*.json")
    ]
    if previous:
        ordered = sorted((batch.start_usd, batch.cap_usd) for batch in previous)
        if any(later_start > start + cap for (start, cap), (later_start, _) in pairwise(ordered)):
            raise ValueError("previous batch overshot 15 USD; no paid trial may start")
        latest_start, latest_cap = ordered[-1]
        if spent > latest_start + latest_cap:
            raise ValueError("previous batch overshot 15 USD; no paid trial may start")
    marker = layout.root / "batches" / f"{batch_id}.json"
    if marker.is_file():
        batch = msgspec.json.decode(marker.read_bytes(), type=investigation_trials.Batch)
    else:
        batch = investigation_trials.Batch(schema="pinboard-investigation-batch/v1", start_usd=spent, cap_usd=15.0)
        marker.parent.mkdir(parents=True, exist_ok=True)
        write_new(marker, batch)
    if spent < batch.start_usd:
        raise ValueError("batch start exceeds recorded spend")
    return spend.Budget(layout, min(120.0, batch.start_usd + batch.cap_usd), processes.Window(None), False)


def exercise_preflight(scenario_set: Path, surface: frozenset[str]) -> bool:
    """Before any reservation, report which scenarios declare exercising the changed tools; ``False`` refuses spend."""
    if not surface:
        return True
    registered = load_set(scenario_set)
    found = tool_use.coverage(declared_exercise(scenario_set, registered.registration), surface)
    print(f"tool use: {found.describe()}")
    if not found.covered:
        print(
            "No paid run started: register a tool-exercise declaration for a scenario that exercises the changed "
            f"tools at {exercise_path(scenario_set)}, or run without --changed-tool for a checklist-only comparison."
        )
    return found.covered


def report_exercise(plan: runner.RunPlan, surface: frozenset[str]) -> None:
    if surface:
        print(tool_use.observed_exercise(plan.layout, [key for _, key in plan.planned()], surface), end="")


def run_claude(command: RunClaude) -> int:
    c = command
    if not exercise_preflight(c.scenario_set, c.changed_tools):
        return 2
    plan = run_plan(
        c.export, c.scenario_set, c.variant, c.runs, c.first_index, c.model, c.out, c.worlds, processes.Window(None)
    )
    try:
        report_skipped(
            runner.run_claude(
                runner.ClaudePlan(plan, c.reasoning_effort),
                spend.Budget(Layout(c.out), c.cap_usd, processes.Window(None), False),
                c.jobs,
            )
        )
    except runner.IsolationBreachError as stop:
        print(f"Claude Code runs stopped: {stop}")
        report_exercise(plan, c.changed_tools)
        return 2
    report_exercise(plan, c.changed_tools)
    return 0


def run_codex(command: RunCodex) -> int:
    c = command
    if not exercise_preflight(c.scenario_set, c.changed_tools):
        return 2
    plan = run_plan(
        c.export, c.scenario_set, c.variant, c.runs, c.first_index, c.model, c.out, c.worlds, processes.Window(None)
    )
    try:
        report_skipped(
            runner.run_codex(
                runner.CodexPlan(plan, c.reasoning_effort, default_source()),
                spend.Budget(Layout(c.out), c.cap_usd, processes.Window(None), False),
            )
        )
    except (runner.CredentialConflictError, runner.IsolationBreachError, codex_driver.CodexUnavailableError) as stop:
        print(f"Codex runs stopped: {stop}")
        report_exercise(plan, c.changed_tools)
        return 2
    report_exercise(plan, c.changed_tools)
    return 0


def run_agy(command: RunAgy) -> int:
    c = command
    plan = run_plan(
        c.export, c.scenario_set, c.variant, c.runs, c.first_index, c.model, c.out, c.worlds, processes.Window(None)
    )
    try:
        report_skipped(
            runner.run_agy(
                runner.AgyPlan(plan, c.reasoning_effort),
                spend.Budget(Layout(c.out), c.cap_usd, processes.Window(None), False),
                c.jobs,
            )
        )
    except (runner.IsolationBreachError, agy_driver.AgyUnavailableError) as stop:
        print(f"Antigravity runs stopped: {stop}")
        return 2
    return 0


def probe_codex(command: ProbeCodex) -> int:
    c = command
    record = probe.probe_codex(
        Layout(c.out),
        spend.Budget(Layout(c.out), c.cap_usd, processes.Window(None), False),
        export.load_export(c.export),
        c.name,
        c.model,
        c.reasoning_effort,
        c.worlds,
        default_source(),
    )
    if record is None:
        print("probe not started: the cap leaves no room for it")
        return 1
    print(f"probe {record.name}: {'passed' if record.passed else 'failed'}; cost {record.cost_usd} USD")
    for finding in record.findings:
        print(f"  finding: {finding}")
    return 0 if record.passed else 1


def score(command: Score) -> list[str]:
    layout = Layout(command.out)
    session = scoring.ScoringRun(
        layout, spend.Budget(layout, command.cap_usd, processes.Window(None), False), command.model
    )
    counts = scoring.valid_score_counts(layout, command.model)
    skipped: list[str] = []
    pending: list[ScorerInput] = [
        source for source in layout.scorer_inputs() if not command.variants or source.run.variant in command.variants
    ]
    for source in pending:
        for _ in range(command.scores_per_run - counts.get(source.run.display(), 0)):
            outcome = session.score(source)
            if outcome is None:
                skipped.append(source.run.display())
                break
            print(f"scored {source.run.display()}: {type(outcome).__name__}")
            if command.model == oneshot.CODEX_JUDGE and isinstance(outcome, ScoringFailure):
                raise SystemExit(outcome.reason)
    return skipped


def coverage_codex(c: CoverageCodex) -> int:
    """Export, prove isolation, then alternate one run/score/assessment under one immutable deadline."""
    registered = load_set(c.scenario_set)
    targets = tuple(s for s in registered.scenarios if s.id in {"s14-motivating-replay", "s16-reviewed-not-shipped"})
    if len(targets) != 2 or registered.registration.targeted_rules:
        raise ValueError("coverage requires the unchanged registered s14/s16 and targeted_rules=[]")
    runner.require_codex_world_location(c.worlds)
    c.out.mkdir(parents=True, exist_ok=False)
    started = datetime.datetime.now(datetime.UTC)
    window = processes.Window(time.monotonic() + c.maximum_seconds)
    deadline = started + datetime.timedelta(seconds=c.maximum_seconds)
    write_new(
        c.out / "window.json",
        CoverageWindow(
            schema="pinboard-behavioral-coverage-window/v1",
            started_at=started.isoformat(),
            deadline_at=deadline.isoformat(),
            maximum_seconds=c.maximum_seconds,
            maximum_runs=2 * c.runs_per_target,
            candidate_revision=c.revision,
            scenario_sha256=[
                RegisteredScenario(id=s.id, sha256=hashlib.sha256(registered.content(s)).hexdigest()) for s in targets
            ],
            targeted_rules=[],
            known_price_cap_usd=c.cap_usd,
            reviewer_price_exception="human-authorized-unknown-price",
        ),
    )
    print(f"evaluation started {started.isoformat()}; deadline {deadline.isoformat()}", flush=True)
    layout = Layout(c.out)
    budget = spend.Budget(layout, c.cap_usd, window, c.accept_unknown_reviewer_price)
    reason = ""
    status = "completed"
    try:
        evaluated = export.export_revision(c.source, c.revision, c.export, window)
        observed = probe.probe_codex(
            layout, budget, evaluated, "isolation", c.model, c.reasoning_effort, c.worlds, default_source()
        )
        if observed is None or not observed.passed:
            raise ValueError("isolation probe did not pass; no target run starts")
        for index in range(1, c.runs_per_target + 1):
            for scenario in targets:
                window.timeout(300)
                plan = runner.RunPlan(
                    layout=layout,
                    worlds=c.worlds,
                    export=evaluated,
                    variant=c.variant,
                    scenarios=RegisteredSet(
                        (scenario,),
                        registered.registration,
                        registered.scenario_sources,
                    ),
                    first_index=index,
                    runs=1,
                    model=c.model,
                    window=window,
                )
                skipped = runner.run_codex(runner.CodexPlan(plan, c.reasoning_effort, default_source()), budget)
                if skipped:
                    raise ValueError("known-priced cap or unreported usage prevents another paid run")
                key = plan.planned()[0][1]
                record = next((r for r in layout.run_records() if r.run == key), None)
                if record is None or not isinstance(record.outcome, Completed):
                    raise ValueError(
                        f"{key.display()} did not complete; inspect its retained evidence before further paid work"
                    )
                score_pending(layout, budget)
                assess_pending(layout, budget)
                print(
                    f"recorded {scenario.id}/{c.variant}-{index}; "
                    f"completed {sum(isinstance(r.outcome, Completed) for r in layout.run_records())}; "
                    f"scored {len(scoring.valid_score_counts(layout, scoring.SCORER_MODEL))}; "
                    f"assessed {sum(isinstance(a.outcome, Assessed) for a in layout.assessments())}; "
                    f"known-priced USD {spend.total(spend.items(layout)):.4f}",
                    flush=True,
                )
                if spend.main_usage_unknown(layout):
                    raise ValueError("a started session has unreported usage; no further paid work starts")
        counts = scoring.valid_score_counts(layout, scoring.SCORER_MODEL)
        covered = {
            r.run.scenario_id
            for r in layout.run_records()
            if isinstance(r.outcome, Completed) and r.run.display() in counts
        }
        if missing := {s.id for s in targets} - covered:
            raise ValueError("no completed, validly blind-scored minimum for: " + ", ".join(sorted(missing)))
    except (
        processes.CleanupUnconfirmed,
        TimeoutError,
        ValueError,
        runner.IsolationBreachError,
        runner.CredentialConflictError,
        export.SeedFailure,
        processes.GitError,
        OSError,
    ) as failure:
        status, reason = "incomplete", str(failure)
    except BaseException as failure:
        status, reason = "incomplete", f"{type(failure).__name__}: {failure}"
        raise
    finally:
        write_new(
            c.out / "coverage.json",
            CoverageResult(
                schema="pinboard-behavioral-coverage-result/v1",
                status=status,
                reason=reason,
                completed_runs=[r.run.display() for r in layout.run_records() if isinstance(r.outcome, Completed)],
                scored_runs=sorted(scoring.valid_score_counts(layout, scoring.SCORER_MODEL)),
                assessed_runs=[a.run.display() for a in layout.assessments() if isinstance(a.outcome, Assessed)],
                known_cost_usd=spend.total(spend.items(layout)),
                unreported_main_usage=spend.main_usage_unknown(layout),
                reviewer_cost_usd=None,
                total_cost_usd=None,
            ),
        )
        print(spend.report(layout), end="", flush=True)
    return 0 if status == "completed" else 2


def score_pending(layout: Layout, budget: spend.Budget) -> None:
    """Blind-score each recorded run once before the next target starts."""
    counts = scoring.valid_score_counts(layout, scoring.SCORER_MODEL)
    for source in layout.scorer_inputs():
        if source.run.display() in counts:
            continue
        outcome = scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
        if outcome is None:
            raise ValueError("cap or unreported usage prevents blind scoring")
        if not isinstance(outcome, Scored):
            raise ValueError("blind scoring failed; retained outcome is incomplete")


def assess_pending(layout: Layout, budget: spend.Budget) -> None:
    if substance.assess(layout, budget, substance.ASSESSOR_MODEL):
        raise ValueError("cap or unreported usage prevents substance assessment")
    if any(isinstance(a.outcome, AssessmentFailure) for a in layout.assessments()):
        raise ValueError("substance assessment failed; retained outcome is incomplete")


def report_skipped(skipped: list[str]) -> None:
    if skipped:
        print("not started because the cap was reached: " + ", ".join(skipped))


def main(arguments: Sequence[str] | None = None) -> int:
    return dispatch(decode(sys.argv[1:] if arguments is None else arguments))
