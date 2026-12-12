"""Spend accounting for one output directory, and the cap guard every paid session passes before it starts.

Spend is always recomputed from the recorded run, scorer, assessment and probe records; nothing else is summed.
Before a session starts, its projected cost (the largest recorded cost of that category in the directory, or a
conservative default before any is recorded) plus the recorded spend and the projections of sessions already in
flight must fit the caller's explicit cap; otherwise the session does not start.
The serialized descriptive pilot instead admits below recorded spend, while retaining the same projections and
deadline/accounting checks. Its explicitly accepted in-flight overshoot does not change formal admission.
"""

import threading
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum
from typing import assert_never, override

from evals.behavioral.layout import Layout
from evals.behavioral.processes import Window
from evals.behavioral.records import ClaudeInvestigationRunRecord, Runtime


class Category(Enum):
    CLAUDE_AGENT_RUN = "agent runs (claude-code)"
    CODEX_AGENT_RUN = "agent runs (codex)"
    ANTIGRAVITY_AGENT_RUN = "agent runs (antigravity)"
    SCORER = "scorer sessions"
    SUBSTANCE_ASSESSMENT = "substance assessments"
    PROBE = "probes"


DEFAULT_PROJECTION_USD = {
    Category.CLAUDE_AGENT_RUN: 2.50,
    Category.CODEX_AGENT_RUN: 5.00,
    Category.ANTIGRAVITY_AGENT_RUN: 2.50,
    Category.SCORER: 0.50,
    Category.SUBSTANCE_ASSESSMENT: 0.40,
    Category.PROBE: 1.00,
}
COMPARISON_CAP_USD = 120.0
JUDGE_START = "codex.started"


@dataclass(frozen=True)
class Item:
    category: Category
    group: str
    usd: float
    unknown: bool


def agent_category(runtime: Runtime) -> Category:
    match runtime:
        case Runtime.CLAUDE_CODE:
            return Category.CLAUDE_AGENT_RUN
        case Runtime.CODEX:
            return Category.CODEX_AGENT_RUN
        case Runtime.ANTIGRAVITY:
            return Category.ANTIGRAVITY_AGENT_RUN
        case _ as unreachable:
            assert_never(unreachable)


def items(layout: Layout) -> list[Item]:
    recorded: list[Item] = []
    accounting_records = dict(layout.codex_accounting())
    for run in layout.run_records():
        file = layout.run_directory(run.run) / "accounting.json"
        if file in accounting_records:
            accounting = accounting_records.pop(file)
            cost, unknown = accounting.main_known_cost_usd, not accounting.main_usage_complete
        else:
            cost, unknown = run.cost_usd(), any(turn.cost_usd is None for turn in run.turns)
        recorded.append(Item(agent_category(run.runtime), run.run.variant, cost, unknown))
    recorded.extend(
        Item(Category.SCORER, session.scorer_model, session.cost_usd or 0.0, session.cost_usd is None)
        for session in layout.scorer_sessions()
    )
    recorded.extend(
        Item(Category.SUBSTANCE_ASSESSMENT, record.assessor_model, record.cost_usd or 0.0, record.cost_usd is None)
        for record in layout.assessments()
    )
    for record in layout.investigation_runs():
        if isinstance(record, ClaudeInvestigationRunRecord):
            recorded.append(
                Item(Category.CLAUDE_AGENT_RUN, record.arm, record.cost_usd or 0.0, record.cost_usd is None)
            )
        else:
            recorded.append(
                Item(
                    Category.CODEX_AGENT_RUN,
                    record.arm,
                    record.accounting.main_known_cost_usd if record.accounting is not None else 0.0,
                    record.accounting is None
                    or not record.accounting.main_usage_complete
                    or bool(record.accounting.reviewer_usage),
                )
            )
    recorded.extend(
        Item(Category.SUBSTANCE_ASSESSMENT, record.assessor_model, record.cost_usd or 0.0, record.cost_usd is None)
        for record in layout.investigation_assessments()
    )
    for probe in layout.probes():
        file = layout.probe_file(probe.name).parent / "accounting.json"
        if file in accounting_records:
            accounting = accounting_records.pop(file)
            cost, unknown = accounting.main_known_cost_usd, not accounting.main_usage_complete
        else:
            cost, unknown = probe.cost_usd or 0.0, probe.cost_usd is None
        recorded.append(Item(Category.PROBE, probe.name, cost, unknown))
    for file, accounting in accounting_records.items():
        category = {
            "runs": Category.CODEX_AGENT_RUN,
            "probes": Category.PROBE,
            "scores": Category.SCORER,
            "assessments": Category.SUBSTANCE_ASSESSMENT,
        }[file.relative_to(layout.root).parts[0]]
        recorded.append(
            Item(category, file.parent.name, accounting.main_known_cost_usd, not accounting.main_usage_complete)
        )
    return recorded


def main_usage_unknown(layout: Layout) -> bool:
    for pattern, final in (("scores/*", "session.json"), ("assessments/*/*", "assessment.json")):
        if any(not (marker.parent / final).is_file() for marker in layout.root.glob(f"{pattern}/{JUDGE_START}")):
            return True
    return any(item.unknown for item in items(layout)) or any(
        not accounting.main_usage_complete for _, accounting in layout.codex_accounting()
    )


def comparison_reasons(layout: Layout) -> list[str]:
    """The caller-named output directory is the spending home, including unsuccessful and orphan sessions."""
    recorded = items(layout)
    reasons = []
    if total(recorded) > COMPARISON_CAP_USD:
        reasons.append(f"comparison spending exceeds {COMPARISON_CAP_USD:g} USD")
    if main_usage_unknown(layout):
        reasons.append("comparison spending has incomplete main/scorer/assessor usage")
    if any(accounting.reviewer_usage for _, accounting in layout.codex_accounting()) or any(
        run.accounting is not None and run.accounting.reviewer_usage
        for run in layout.investigation_runs()
        if not isinstance(run, ClaudeInvestigationRunRecord)
    ):
        reasons.append("comparison reviewer dollar cost is unknown")
    reasons.extend(
        f"comparison Codex accounting is missing for {run.run}"
        for run in layout.run_records()
        if run.runtime is Runtime.CODEX and not (layout.run_directory(run.run) / "accounting.json").is_file()
    )
    # A prepared private session directory without its final record cannot prove that paid work never started.
    for pattern, record_name in (
        ("runs/*/*", "run.json"),
        ("scores/*", "session.json"),
        ("assessments/*/*", "assessment.json"),
        ("probes/*", "probe.json"),
        ("investigations/*/*", "run.json"),
        ("investigation-assessments/*/*", "session.json"),
    ):
        reasons.extend(
            f"incomplete session evidence in {directory.relative_to(layout.root)}"
            for directory in layout.root.glob(pattern)
            if directory.is_dir() and not (directory / record_name).is_file()
        )
    return reasons


def total(recorded: list[Item]) -> float:
    return sum(item.usd for item in recorded)


def projection(category: Category, recorded: list[Item]) -> float:
    costs = [item.usd for item in recorded if item.category is category]
    return max(costs) if costs else DEFAULT_PROJECTION_USD[category]


def report(layout: Layout) -> str:
    recorded = items(layout)
    groups: dict[Category, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for item in recorded:
        groups[item.category][item.group].append(item.usd)
    lines = ["category\tsessions\tusd"]
    for category in Category:
        costs = [usd for values in groups[category].values() for usd in values]
        lines.append(f"{category.value}\t{len(costs)}\t{sum(costs):.4f}")
        lines.extend(
            f"  {group}\t{len(values)}\t{sum(values):.4f}" for group, values in sorted(groups[category].items())
        )
    accounting = [a for _, a in layout.codex_accounting()]
    reviewers = {entry.thread_id: entry for a in accounting for entry in a.reviewer_usage}
    reviewers.update(
        (entry.thread_id, entry)
        for trial in layout.investigation_runs()
        if not isinstance(trial, ClaudeInvestigationRunRecord) and trial.accounting is not None
        for entry in trial.accounting.reviewer_usage
    )
    if reviewers or main_usage_unknown(layout):
        lines.append(f"known-priced total\t{len(recorded)}\t{total(recorded):.4f}")
        for thread, usage in sorted(reviewers.items()):
            lines.append(
                f"reviewer {thread} ({usage.model})\tinput {usage.input_tokens}\tcached {usage.cached_input_tokens}"
                f"\tcache writes {usage.cache_write_input_tokens}\toutput {usage.output_tokens}"
                f"\treasoning {usage.reasoning_output_tokens}\tprice unknown"
            )
        if main_usage_unknown(layout):
            lines.append("started main/scorer/assessor usage incomplete; unreported cost unknown")
        lines.append("total dollars unknown")
    else:
        lines.append(f"total\t{len(recorded)}\t{total(recorded):.4f}")
    return "\n".join(lines) + "\n"


class Budget:
    """Reserve a projected cost before each paid session; refuse a session that would not fit the cap."""

    def __init__(self, layout: Layout, cap_usd: float, window: Window, allow_unknown_reviewer_price: bool) -> None:
        self.layout = layout
        self.window = window
        self.allow_unknown_reviewer_price = allow_unknown_reviewer_price
        self.cap_usd = cap_usd
        self.reserved = 0.0
        self.lock = threading.Lock()

    def reserve(self, category: Category) -> float | None:
        return self._reserve(category, True)

    def _reserve(self, category: Category, require_projection_fit: bool) -> float | None:
        with self.lock:
            self.window.timeout(300)
            if main_usage_unknown(self.layout):
                return None
            if not self.allow_unknown_reviewer_price and any(
                a.reviewer_usage for _, a in self.layout.codex_accounting()
            ):
                return None
            recorded = items(self.layout)
            projected = projection(category, recorded)
            if (
                total(recorded) + self.reserved + projected > self.cap_usd
                if require_projection_fit
                else total(recorded) >= self.cap_usd
            ):
                return None
            self.reserved += projected
            return projected

    def release(self, projected: float) -> None:
        with self.lock:
            self.reserved -= projected


class PilotBudget(Budget):
    """Serialized descriptive pilot admission uses recorded spend; reservations still retain real projections."""

    @override
    def reserve(self, category: Category) -> float | None:
        return self._reserve(category, False)
