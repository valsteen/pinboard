"""Render structured pause questions and resolutions for Markdown views."""

from typing import assert_never

import msgspec

from pinboard.application import decision_batches
from pinboard.domain import history


def render_questions(decisions: tuple[decision_batches.DecisionView, ...]) -> str:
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
    if isinstance(decision.stop_kind, msgspec.UnsetType) or isinstance(
        decision.conflicting_authorities, msgspec.UnsetType
    ):
        return ""
    return f"- Stop kind: {decision.stop_kind.value}\n- Conflicting authorities:\n" + "".join(
        f"  - {history.nest_record_text(locator, '    ')}\n" for locator in decision.conflicting_authorities
    )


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
