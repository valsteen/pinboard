"""Render structured pause questions and resolutions for Markdown views."""

from typing import assert_never

from pinboard.application import decision_batches
from pinboard.domain import history


def render_questions(decisions: decision_batches.DecisionViews) -> str:
    return "".join(
        f"### {decision.decision_id}\n\n{decision.question}\n\n"
        + "".join(f"- Option: {history.nest_record_text(option, '  ')}\n" for option in decision.options)
        + f"- Recommendation: {history.nest_record_text(decision.recommendation, '  ')}\n"
        + f"- Unblocks: {history.nest_record_text(decision.unblocks, '  ')}\n"
        + f"- Cost of deferring: {history.nest_record_text(decision.deferral_cost, '  ')}\n"
        + _render_decision_provenance(decision)
        + "\n"
        for decision in decisions
    )


def _render_decision_provenance(decision: decision_batches.DecisionView) -> str:
    match decision:
        case decision_batches.HistoricalDecisionView():
            return ""
        case decision_batches.CurrentDecisionView(stop_kind=kind, conflicting_authorities=locators):
            return f"- Stop kind: {kind.value}\n- Conflicting authorities:\n" + "".join(
                f"  - {history.nest_record_text(locator, '    ')}\n" for locator in locators
            )
        case _ as unreachable:
            assert_never(unreachable)


def render_resolutions(resolutions: tuple[decision_batches.DecisionResolution, ...]) -> str:
    rendered: list[str] = []
    for resolution in resolutions:
        match resolution:
            case decision_batches.DecisionAnswer():
                rendered.append(f"### {resolution.decision_id}: answered\n\n{resolution.human_decision}\n\n")
            case decision_batches.DecisionDeferral():
                rendered.append(
                    f"### {resolution.decision_id}: deferred\n\n{resolution.human_decision}\n\n"
                    + f"- Reopen when: {history.nest_record_text(resolution.reopen_condition, '  ')}\n\n"
                )
            case _ as unreachable:
                assert_never(unreachable)
    return "".join(rendered)
