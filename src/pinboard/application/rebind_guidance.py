"""State what a selected rebind binds and which review follows it."""

from typing import Final

from pinboard.application import query_models, work_briefs
from pinboard.domain import rebind_decisions

BASE_SYNC_CONDITION: Final = (
    "The reviewed target diverged and ready review covers this candidate. Sync the attempt branch, then "
    f"{rebind_decisions.BASE_SYNC_ROUTE}. {rebind_decisions.EARLY_BASE_SYNC_GUIDANCE} This records no correction return."
)


def replacement_brief_condition(context: query_models.NonterminalAttemptContextFacts) -> str:
    if context.checkpoint_requires_rebind:
        return (
            "Checkpoint accepted. Item authority covers binding the next declared brief, its required review "
            "and dispatch. Proceed in this turn unless an explicit hold, unresolved product or contract decision, "
            "or missing resource permission blocks that step."
        )
    if work_briefs.takes_small_brief(context.work_item.route_facts):
        return (
            "Bind a current accepted pinboard-small-work-brief/v1 brief that matches the current definition; "
            "its owning coordinator delivers it inline."
        )
    return "Bind a current accepted pinboard-work-brief/v6 brief that matches the current definition."
