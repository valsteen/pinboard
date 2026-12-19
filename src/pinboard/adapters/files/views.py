"""Render and replace human-readable views from supplied authoritative facts.

Ordinary and rebuild callers supply readers for exact projection facts, verified
brief content, and the board and map. One board lock covers selection and replacement
of all views. Validation alone supplies complete state
and decoded board history facts to derive every expected byte. This adapter never
reads generated views as authority, decodes briefs or reads the store itself.
"""

import fcntl
import os
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files import html_hold, initiative_history, map_page
from pinboard.adapters.files.errors import FileIOError, ViewRefreshError
from pinboard.adapters.files.file_io import atomic_replace, ensure_child_directory, remove_replaceable_file
from pinboard.adapters.files.models import UnavailableViewRefresh, ViewRefreshResult, ViewWarning
from pinboard.application import (
    decision_batches,
    definition_compatibility,
    design_notes,
    hotspot_map,
    ports,
    pr_reviews,
    query_models,
    released_receipt_compatibility,
    roadmap,
    stored_state,
    unblockers,
    work_brief_models,
)
from pinboard.application.queries import (
    damaged_receipt_message,
    damaged_receipt_recovery,
    decode_recorded_pause_reason,
    project_board_portfolio,
)
from pinboard.domain import authority_models, decision_models, history, work_models
from pinboard.domain.identifiers import AttemptId, HistoryId, WorkItemId

NOTICE = "Generated projection; SQLite is authoritative."


def _dependency_key(value: stored_state.ItemDependency) -> tuple[str, int]:
    return str(value.item_id), value.position


def _render_header(kind: str) -> str:
    return f"---\nkind: {kind}\nauthority: sqlite-v20\n---\n\n> {NOTICE}\n\n"


def _render_decision_questions(decisions: tuple[decision_batches.PauseDecision, ...]) -> str:
    return "".join(
        f"### {decision.decision_id}\n\n{decision.question}\n\n"
        + "".join(f"- Option: {history.nest_record_text(option, '  ')}\n" for option in decision.options)
        + f"- Recommendation: {history.nest_record_text(decision.recommendation, '  ')}\n"
        + f"- Unblocks: {history.nest_record_text(decision.unblocks, '  ')}\n"
        + f"- Cost of deferring: {history.nest_record_text(decision.deferral_cost, '  ')}\n\n"
        for decision in decisions
    )


def _render_decision_resolutions(resolutions: tuple[decision_batches.DecisionResolution, ...]) -> str:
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


def _render_decision_batch(batch: decision_batches.DecisionBatchView | None) -> str:
    if batch is None:
        return ""
    resolution = batch.resolution
    return (
        "## Latest decision batch\n\n"
        + f"{'Pending' if resolution is None else 'Resolved'}; pause receipt {batch.pause_history_id}, "
        + f"{_utc_label(batch.paused_at)}; recorded by {batch.actor_task_id or 'unrecorded'} "
        + f"on {batch.actor_host_id or 'unrecorded'}.\n\n{batch.reason}\n\n"
        + _render_decision_questions(batch.decisions)
        + (
            ""
            if resolution is None
            else f"Resolved in receipt {resolution.resume_history_id}, "
            + f"{_utc_label(resolution.resolved_at)}; recorded by {resolution.actor_task_id or 'unrecorded'} "
            + f"on {resolution.actor_host_id or 'unrecorded'}.\n\n"
            + _render_decision_resolutions(resolution.resolutions)
        )
    )


def _bullets(values: tuple[str, ...]) -> str:
    return "".join(f"- {value}\n" for value in values) or "- None recorded.\n"


def _deferral_label(policy: work_models.ObligationDeferralPolicy) -> str:
    match policy:
        case work_models.ObligationDeferralPolicy.ALLOWED:
            return "deferral allowed"
        case work_models.ObligationDeferralPolicy.FORBIDDEN:
            return "deferral not allowed"
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class _ViewInputs:
    board: query_models.BoardPortfolio
    overview_items: Mapping[str, query_models.OverviewItem]
    dependencies: Mapping[WorkItemId, tuple[work_models.Dependency, ...]]
    definitions: Mapping[WorkItemId, stored_state.ItemDefinitionRevision]


def _project_view_inputs(
    state: stored_state.StoredWorkState, board_history: query_models.BoardHistoryFacts, now: datetime
) -> _ViewInputs:
    board = project_board_portfolio(state, board_history, now)
    dependency_groups: dict[WorkItemId, list[work_models.Dependency]] = {
        item.item_id: [] for item in state.lifecycle.work_items
    }
    for dependency in sorted(state.lifecycle.dependencies, key=_dependency_key):
        dependency_groups[dependency.item_id].append(dependency.target)
    return _ViewInputs(
        board,
        MappingProxyType({value.overview.item_id: value.overview for value in board.items}),
        MappingProxyType({item_id: tuple(dependencies) for item_id, dependencies in dependency_groups.items()}),
        MappingProxyType({definition.item_id: definition for definition in state.lifecycle.definition_revisions}),
    )


def _render_item(
    item: stored_state.StoredWorkItem,
    dependencies: tuple[work_models.Dependency, ...],
    overview_item: query_models.OverviewItem | None,
    definition: stored_state.ItemDefinitionRevision,
    review_history: tuple[stored_state.StoredTransitionReceipt, ...],
    pause_reason: str | None,
    decision_batch: decision_batches.DecisionBatchView | None,
    released_holds: tuple[query_models.ItemReleasedHoldView, ...],
    note: design_notes.DesignNoteMetadata | None,
) -> bytes:
    dependency_reasons = (
        tuple(f"{value.item_id}: {value.reason}" for value in overview_item.dependency_reasons)
        if overview_item is not None
        else tuple(query_models.dependency_label(history.dependency_payload(value)) for value in dependencies)
    )
    origin = None if overview_item is None else overview_item.proposal_origin
    accepted = definition.definition
    replacement = None if overview_item is None else overview_item.planned_replacement
    attempt = overview_item.attempt_id if overview_item is not None else None
    if overview_item is not None and overview_item.state == work_models.WorkState.READY:
        next_step = (
            "Saving this work did not start an attempt. To start it, ask the agent to check current "
            "dependencies and holds, prepare the agreed brief, and obtain start authorization.\n\n"
        )
    elif overview_item is not None:
        next_step = ""
    else:
        next_step = "No current action is recorded for this finished item.\n\n"
    match accepted:
        case work_models.WorkItemDefinition():
            checkpoint_details = (
                "\n### Checkpoints\n\n" + _bullets(tuple(str(value) for value in accepted.checkpoints))
                if accepted.checkpoints
                else ""
            )
            execution_details = (
                "\n### Obligations\n\n"
                + _bullets(tuple(_obligation_text(value) for value in accepted.obligations))
                + checkpoint_details
            )
            policy_details = f"- Checkout policy: {accepted.checkout_policy.value}\n"
            route = accepted.route_facts
            policy_details += (
                "- Route classification: required before route-dependent work\n"
                if route is None
                else f"- Size class: {route.size_class.value}\n"
                f"- Architecture impact: {route.architecture_impact.value}\n"
                f"- External effects: {route.external_effects.value}\n"
                f"- Declares checkpoints: {'yes' if route.declares_checkpoints else 'no'}\n"
            )
            format_details = ""
        case definition_compatibility.HistoricalDefinitionV1():
            execution_details = ""
            policy_details = ""
            format_details = "- Historical definition schema: pinboard-work-item-definition/v1\n"
        case _ as unreachable:
            assert_never(unreachable)
    return (
        _render_header("work-item-view")
        + f"# {accepted.title}\n\n{accepted.objective}\n\n"
        + "## Current position\n\n"
        + f"- State: {overview_item.state.value if overview_item is not None else item.state.value}\n"
        + f"- Current attempt: {attempt or 'none'}\n"
        + (
            ""
            if overview_item is None or overview_item.hold is None
            else f"- What it waits for: {markdown_hold_sentence(overview_item.hold.parts, '')}\n"
        )
        + ("" if pause_reason is None else f"- Pause reason: {history.nest_record_text(pause_reason, '  ')}\n")
        + f"- Dependency eligibility: {'yes' if overview_item is not None and overview_item.eligible else 'no'}\n\n"
        + next_step
        + _render_item_released_holds(released_holds)
        + _render_decision_batch(decision_batch)
        + (
            ""
            if note is None
            else "## Design note (advisory)\n\n"
            f"[Revision {note.note_revision}](../../{note.selector}) for definition "
            f"revision {note.definition_pin.revision}, observed at `{note.observed_base_revision}`.\n\n"
        )
        + "## Original intake context\n\n"
        + "Recorded when this work was saved; original context, not the current plan.\n\n"
        + f"- Next action at intake: {item.next_action if item.next_action is not None else 'none'}\n"
        + f"- Notes at intake: {item.notes if item.notes is not None else 'none'}\n\n"
        + "## Expected result\n\n"
        + f"{accepted.effect}\n\n"
        + f"**What this unlocks:** {accepted.unlock}\n\n"
        + "## Agreed work\n\n"
        + f"**Reason:** {accepted.hypothesis}\n\n"
        + "### Scope\n\n"
        + _bullets(accepted.scope)
        + "\n### Outside scope\n\n"
        + _bullets(accepted.non_scope)
        + "\n### Acceptance criteria\n\n"
        + _bullets(accepted.acceptance_criteria)
        + "\n### Evidence\n\n"
        + _bullets(accepted.evidence)
        + "\n### Dependencies\n\n"
        + _bullets(dependency_reasons)
        + execution_details
        + "\n"
        + pr_reviews.render_review_history(item.item_id, review_history)
        + "\n## Record details\n\n"
        + f"- Item: {item.item_id}\n"
        + f"- Queue position: {item.queue_position if item.queue_position is not None else 'none'}\n"
        + f"- Source: {item.source if item.source is not None else 'none'}\n"
        + f"- Subject revision: {item.subject_revision}\n"
        + f"- Preparation: {overview_item.preparation.status.value if overview_item is not None and overview_item.preparation is not None else 'none'}\n"
        + f"- Proposal source task: {origin.source_task_id if origin is not None else 'none'}\n"
        + f"- Proposal trigger: {origin.trigger if origin is not None else 'none'}\n"
        + f"- Proposal relation: {origin.relation_kind.value if origin is not None else 'none'}\n"
        + f"- Related item: {origin.related_item if origin is not None and origin.related_item is not None else 'none'}\n"
        + f"- Proposal reason: {origin.why_it_matters if origin is not None else 'none'}\n"
        + f"- Proposal disposition: {origin.disposition.value if origin is not None and origin.disposition is not None else 'none'}\n"
        + f"- Disposition reason: {origin.disposition_reason if origin is not None and origin.disposition_reason is not None else 'none'}\n"
        + f"- Planned replacement: {replacement.replacement_item_id if replacement is not None else 'none'}\n"
        + f"- Replacement revision: {replacement.relation_revision if replacement is not None else 'none'}\n"
        + f"- Replacement cost: {replacement.replacement_cost if replacement is not None else 'none'}\n"
        + f"- Temporarily retained: {'yes' if replacement is not None and replacement.temporarily_retained else 'no'}\n"
        + f"- Outcome evidence: {item.outcome_evidence or 'none'}\n"
        + f"- Definition revision: {definition.revision}\n"
        + f"- Definition digest: {definition.digest}\n"
        + format_details
        + policy_details
    ).encode()


def _render_amendment(amendment: stored_state.StoredAttemptAmendment) -> str:
    value = amendment.amendment
    cleared = (
        ""
        if value.cleared_candidate is None
        else f"- Cleared submission: candidate {value.cleared_candidate}, returning the attempt to active\n"
    )
    return (
        f"- Class: {value.amendment_class.value}\n"
        + f"- Change: {history.nest_record_text(value.change, '  ')}\n"
        + f"- Reason: {history.nest_record_text(value.reason, '  ')}\n"
        + f"- Human's words: {history.nest_record_text(value.human_decision, '  ')}\n"
        + cleared
        + f"- Recorded: {amendment.recorded_at.isoformat()} in [history {amendment.history_id}]"
        + f"(../history/{amendment.history_id}.md)\n"
    )


def _render_amendments(
    amendments: tuple[stored_state.StoredAttemptAmendment, ...],
) -> bytes:
    """List original approvals and the exact decision for any explicitly superseded approval."""

    if not amendments:
        return b""
    sections: list[str] = []
    for value in amendments:
        state = ""
        match value.end:
            case stored_state.MigratedAmendmentEnd():
                state = "- Ended before the ledger advanced from sqlite-v15.\n"
            case stored_state.SupersededAmendment(history_id=history_id, human_decision=words):
                state = (
                    f"- Superseded in [history {history_id}](../history/{history_id}.md)\n"
                    f"- Human's superseding words: {history.nest_record_text(words, '  ')}\n"
                )
            case None:
                pass
        sections.append(
            f"\n### Amendment {value.history_id}\n\n"
            f"- Original brief reference: {value.amendment.brief_artifact_ref_id}\n" + _render_amendment(value) + state
        )
    return (
        "\n## Amendments\n\nHuman-approved incidental repairs recorded as part of this attempt's contract "
        "beside the accepted brief when current.\n" + "".join(sections)
    ).encode()


def _render_attempt(
    attempt: stored_state.StoredAttempt,
    item_state: stored_state.StoredWorkItemState,
    attempt_briefs: Mapping[AttemptId, bytes],
    hold: unblockers.HoldDescription | None,
    amendments: tuple[stored_state.StoredAttemptAmendment, ...],
) -> bytes:
    """Render an attempt view: its accepted brief bytes unchanged, or a summary, its amendments and any hold."""

    hold_section = (
        b"" if hold is None else f"\n## On hold\n\n{markdown_hold_sentence(hold.parts, '../items/')}\n".encode()
    )
    hold_section = _render_amendments(amendments) + hold_section
    if (brief := attempt_briefs.get(attempt.attempt_id)) is not None:
        return brief + hold_section
    state = (
        "superseded (item superseded)"
        if item_state == stored_state.StoredWorkItemState.SUPERSEDED
        else "cancelled (item dropped)"
        if item_state == stored_state.StoredWorkItemState.DROPPED
        else attempt.state.value
    )
    return (
        _render_header("work-attempt-view")
        + f"# Attempt {attempt.attempt_id}\n\n"
        + f"- Item: {attempt.item_id}\n"
        + f"- State: {state}\n"
        + f"- Branch: {attempt.branch}\n"
        + f"- Base revision: {attempt.base_revision}\n"
        + f"- Candidate revision: {attempt.candidate_revision or 'none'}\n"
    ).encode() + hold_section


def _render_history_row(receipt: stored_state.StoredTransitionReceipt) -> str:
    outcome_json = bytes(receipt.outcome_payload).decode("utf-8").replace("|", r"\|")
    return (
        f"| {receipt.history_id} | {receipt.project_revision} | {receipt.action_id} | {outcome_json} | "
        f"{receipt.subject_id} | {receipt.committed_at.isoformat()} |\n"
    )


def _render_unblocker(unblocker: work_models.Unblocker, link_prefix: str) -> str:
    match unblocker:
        case work_models.WaitingForItemsToFinish(items=items):
            return "Waiting for these items to finish: " + ", ".join(
                f"[{_markdown_link_text(item)}]({link_prefix}{item}.md)" for item in items
            )
        case work_models.WaitingForHumanDecision(question=question):
            return f"Waiting for a human decision: {question}"
        case work_models.WaitingForOutsideCondition(condition=condition):
            return f"Waiting for an outside condition: {condition}"
        case _ as unreachable:
            assert_never(unreachable)


def _render_item_released_holds(released_holds: tuple[query_models.ItemReleasedHoldView, ...]) -> str:
    if not released_holds:
        return ""
    entries = "".join(
        f"- Receipt [{hold.history_id}](../history/{hold.history_id}.md) at revision {hold.project_revision} "
        f"(`{hold.action_id}`, {_utc_label(hold.committed_at)}): released from {hold.previous_state.value} "
        f"(subject revision {hold.previous_subject_revision}); {_render_unblocker(hold.unblocker, '')}\n"
        for hold in released_holds
    )
    return f"## Released holds\n\n{entries}\n"


def _render_history_released_holds(released_holds: tuple[stored_state.StoredReleasedHold, ...]) -> str:
    if not released_holds:
        return ""
    entries = "".join(
        f"- [{_markdown_link_text(hold.item_id)}](../items/{hold.item_id}.md): released from "
        f"{hold.previous_state.value} (subject revision {hold.previous_subject_revision}); "
        f"{_render_unblocker(hold.unblocker, '../items/')}\n"
        for hold in released_holds
    )
    return f"\n## Released holds\n\n{entries}"


_RELEASED_HOLD_ACTIONS: frozenset[decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind] = (
    frozenset(
        {
            decision_models.ActionKind.BLOCK,
            decision_models.ActionKind.BLOCK_ITEM,
            released_receipt_compatibility.HistoricalActionKind.DEFER,
        }
    )
)


def _render_hold_receipt(receipt: stored_state.StoredTransitionReceipt) -> str:
    """Name what a hold receipt waited for; a hold released before unblockers were required says so."""

    match receipt.input_schema:
        case unblockers.HOLD_RECEIPT_SCHEMA:
            hold = msgspec.json.decode(bytes(receipt.input_payload), type=unblockers.HoldReceiptInput)
            return f"\n## What it waited for\n\n{_render_unblocker(unblockers.unblocker_from_payload(hold.unblocker), '../items/')}\n"
        case unblockers.PLAIN_PAUSE_RECEIPT_SCHEMA:
            pause = msgspec.json.decode(bytes(receipt.input_payload), type=unblockers.PlainPauseReceiptInput)
            return f"\n## What it waited for\n\n{_render_unblocker(unblockers.unblocker_from_payload(pause.unblocker), '../items/')}\n"
        case _ if receipt.action_kind in _RELEASED_HOLD_ACTIONS:
            return (
                "\n## What it waited for\n\nThis hold was recorded before Pinboard required a reason, "
                "so its reason was not recorded at the time.\n"
            )
        case _:
            return ""


def _render_history(
    receipt: stored_state.StoredTransitionReceipt,
    amendment: stored_state.StoredAttemptAmendment | None,
    released_holds: tuple[stored_state.StoredReleasedHold, ...],
) -> bytes:
    decisions = "" if amendment is None else "\n## Amendment\n\n" + _render_amendment(amendment)
    if receipt.input_schema == "pinboard-pause-decisions/v1":
        pause = msgspec.json.decode(bytes(receipt.input_payload), type=decision_batches.PauseDecisionsInput)
        decisions = f"\n## Decision batch\n\n{pause.reason}\n\n" + _render_decision_questions(pause.decisions)
    elif (resolved := decision_batches.read_resume_resolution(receipt)) is not None:
        decisions = (
            f"\n## Recorded decisions\n\nPause receipt [{resolved.pause_history_id}]({resolved.pause_history_id}.md).\n\n"
            + _render_decision_resolutions(resolved.resolutions)
        )
    if decisions:
        decisions += (
            f"Recorded by {receipt.actor_task_id or 'unrecorded'} on {receipt.actor_host_id or 'unrecorded'}.\n"
        )
    return (
        _render_header("work-history-receipt-view")
        + f"# Transition {receipt.history_id}\n\n"
        + "| History | Revision | Action receipt | Recorded outcome | Subject | Committed |\n"
        + "| --- | --- | --- | --- | --- | --- |\n"
        + _render_history_row(receipt)
        + _render_hold_receipt(receipt)
        + _render_history_released_holds(released_holds)
        + decisions
    ).encode()


def _damaged_view_message(damaged: tuple[query_models.DamagedTransitionReceipt, ...]) -> str:
    return " ".join(damaged_receipt_message(value) for value in damaged)


BOARD_MARKDOWN = "board.md"
BOARD_HTML = "board.html"
MAP_HTML = "map.html"
BOARD_LOCK = "board.lock"


def board_pages(work_root: Path) -> query_models.BoardPages:
    """Name both board projections under the selected work root, whether or not a refresh has written them yet."""

    view_root = work_root / "views"
    return query_models.BoardPages(str(view_root / BOARD_MARKDOWN), str(view_root / BOARD_HTML))


class _BoardGroup(Enum):
    IN_PROGRESS = "In progress"
    CAN_START_NOW = "Can start now"
    WAITING_ON_OTHER_WORK = "Waiting on other work"
    ON_HOLD = "On hold"
    CANNOT_PROCEED = "Cannot proceed"


def _status_group(status: roadmap.LiveStatus) -> _BoardGroup:
    match status:
        case roadmap.InProgress():
            return _BoardGroup.IN_PROGRESS
        case roadmap.CanStartNow():
            return _BoardGroup.CAN_START_NOW
        case roadmap.WaitingOnOtherWork():
            return _BoardGroup.WAITING_ON_OTHER_WORK
        case roadmap.OnHold():
            return _BoardGroup.ON_HOLD
        case roadmap.CannotProceed():
            return _BoardGroup.CANNOT_PROCEED
        case _ as unreachable:
            assert_never(unreachable)


def _status_key(status: roadmap.LiveStatus) -> str:
    match status:
        case roadmap.InProgress():
            return "in-progress"
        case roadmap.CanStartNow():
            return "can-start-now"
        case roadmap.WaitingOnOtherWork():
            return "waiting-on-other-work"
        case roadmap.OnHold():
            return "on-hold"
        case roadmap.CannotProceed():
            return "cannot-proceed"
        case _ as unreachable:
            assert_never(unreachable)


def _status_label(status: roadmap.LiveStatus) -> str:
    match status:
        case roadmap.InProgress(preparing=preparing):
            return "being prepared" if preparing else "in progress"
        case roadmap.CanStartNow():
            return "can start now"
        case roadmap.WaitingOnOtherWork():
            return "waiting"
        case roadmap.OnHold():
            return "on hold"
        case roadmap.CannotProceed():
            return "cannot proceed"
        case _ as unreachable:
            assert_never(unreachable)


def _active_preparation(
    state: work_models.WorkState, preparation: query_models.PreparationStatusView | None
) -> query_models.PreparationStatusView | None:
    if (
        state == work_models.WorkState.READY
        and preparation is not None
        and preparation.status == authority_models.PreparationLeaseStatus.ACTIVE
    ):
        return preparation
    return None


def _board_next_step(
    state: work_models.WorkState,
    hold: unblockers.HoldDescription | None,
    preparation: query_models.PreparationStatusView | None,
) -> str:
    if (
        state in {work_models.WorkState.PAUSED, work_models.WorkState.BLOCKED}
        and hold is not None
        and hold.resume_needed
    ):
        return "What it waited for is ready to resume: resume it when its recorded hold is resolved."
    if _active_preparation(state, preparation) is not None:
        return "Preparation is in progress: let the preparing agent finish the agreed brief, or check its preparation authority."
    match state:
        case work_models.WorkState.READY:
            return (
                "Start it: check its dependencies and holds, prepare the agreed brief, and obtain start authorization."
            )
        case work_models.WorkState.ACTIVE:
            return "Let its active attempt continue, or check its progress."
        case work_models.WorkState.PAUSED:
            return "Read what it waits for and resume it once that is resolved."
        case work_models.WorkState.REVIEW:
            return "Have its submitted candidate reviewed independently and decide on the verdict."
        case work_models.WorkState.BLOCKED:
            return "Read what it waits for and resume it once that is resolved."
        case _ as unreachable:
            assert_never(unreachable)


def _board_groups(
    items: tuple[query_models.BoardItem, ...], projection: roadmap.Projection
) -> tuple[tuple[_BoardGroup, tuple[query_models.BoardItem, ...]], ...]:
    """Partition live items into the five status groups while keeping saved order within each."""

    return tuple(
        (
            group,
            tuple(
                item for item in items if _status_group(projection.statuses[WorkItemId(item.overview.item_id)]) is group
            ),
        )
        for group in _BoardGroup
    )


def _board_footer() -> str:
    return (
        'Read-only snapshot of the ledger; reload after the board changes. "Can start now" means every prerequisite '
        "is finished and nothing holds the item; starting still takes an agreed brief and your go-ahead. Delivered "
        "means the item completed, not that it is deployed. Whether an initiative met its goal is a separate, dated "
        "human assessment."
    )


def _utc_instant(value: datetime) -> str:
    """Name a stored time as a UTC instant that a browser parses and that never depends on the process timezone."""

    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_label(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _markdown_link_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def markdown_hold_sentence(parts: tuple[unblockers.SentencePart, ...], link_prefix: str) -> str:
    """Render the shared hold sentence as Markdown, linking each waited-for item's generated view."""

    def link(item_id: WorkItemId) -> str:
        return f"[{_markdown_link_text(item_id)}]({link_prefix}{item_id}.md)"

    return unblockers.render_sentence(parts, unblockers.sentence_text_identity, link)


def _initiatives_by_item(
    projection: roadmap.Projection,
) -> Mapping[WorkItemId, tuple[tuple[str, str], ...]]:
    mapping: dict[WorkItemId, list[tuple[str, str]]] = {}
    for initiative in projection.facts.initiatives:
        title = initiative.revisions[-1].definition.title
        for member in initiative.memberships:
            if member.removed is None:
                mapping.setdefault(member.item_id, []).append((str(initiative.initiative_id), title))
    return MappingProxyType({item_id: tuple(entries) for item_id, entries in mapping.items()})


def _unfinished_prerequisite_refs(
    item_id: WorkItemId,
    projection: roadmap.Projection,
    live_item_ids: frozenset[str],
    titles: Mapping[WorkItemId, str],
) -> tuple[_BoardPageReference, ...]:
    refs: list[_BoardPageReference] = []
    seen: set[tuple[WorkItemId, str | None]] = set()
    for condition in projection.dependency_conditions.get(item_id, ()):
        if condition.fate.satisfied:
            continue
        prereq_id = work_models.dependency_item(condition.target)
        checkpoint_id = (
            str(condition.target.checkpoint_id)
            if isinstance(condition.target, work_models.CheckpointDependency)
            else None
        )
        key = (prereq_id, checkpoint_id)
        if key in seen:
            continue
        seen.add(key)
        prereq_status = projection.statuses.get(prereq_id)
        if prereq_status is not None:
            s_key = _status_key(prereq_status)
            s_label = _status_label(prereq_status)
        else:
            s_key = "cannot-proceed"
            s_label = "unavailable"
        refs.append(
            _BoardPageReference(
                str(prereq_id),
                titles.get(prereq_id, str(prereq_id)),
                s_key,
                s_label,
                str(prereq_id) in live_item_ids,
                checkpoint_id,
            )
        )
    return tuple(refs)


def _unlock_refs(
    item_id: WorkItemId,
    projection: roadmap.Projection,
    live_item_ids: frozenset[str],
    titles: Mapping[WorkItemId, str],
) -> tuple[_BoardPageReference, ...]:
    refs: list[_BoardPageReference] = []
    for dependent_id in projection.direct_dependents.get(item_id, ()):
        dep_status = projection.statuses.get(dependent_id)
        if dep_status is None:
            continue
        refs.append(
            _BoardPageReference(
                str(dependent_id),
                titles.get(dependent_id, str(dependent_id)),
                _status_key(dep_status),
                _status_label(dep_status),
                str(dependent_id) in live_item_ids,
                None,
            )
        )
    return tuple(refs)


def _page_initiatives(
    projection: roadmap.Projection,
    live_item_ids: frozenset[str],
    titles: Mapping[WorkItemId, str],
) -> tuple[_BoardPageInitiative, ...]:
    items_by_id = {item.item_id: item for item in projection.facts.items}
    result: list[_BoardPageInitiative] = []
    for initiative in projection.facts.initiatives:
        revision = initiative.revisions[-1]
        definition = revision.definition
        current = tuple(member.item_id for member in initiative.memberships if member.removed is None)
        judgment = roadmap.latest_assessment_label(initiative)
        member_counts = roadmap.counts(tuple(items_by_id[item_id] for item_id in current if item_id in items_by_id))
        total = member_counts.delivered + member_counts.unfinished + member_counts.cancelled + member_counts.superseded
        remaining_ids = tuple(
            item.item_id
            for item in projection.facts.items
            if item.item_id in current and roadmap.is_unfinished(item.state)
        )
        group_counts: dict[_BoardGroup, int] = dict.fromkeys(_BoardGroup, 0)
        remaining_refs: list[_BoardPageReference] = []
        for item_id in remaining_ids:
            status = projection.statuses.get(item_id)
            if status is None:
                continue
            group = _status_group(status)
            group_counts[group] += 1
            remaining_refs.append(
                _BoardPageReference(
                    str(item_id),
                    titles.get(item_id, str(item_id)),
                    _status_key(status),
                    _status_label(status),
                    str(item_id) in live_item_ids,
                    None,
                )
            )
        breakdown = tuple(
            _BoardPageStatusCount(
                group.value,
                group.value.lower().replace(" ", "-"),
                group.value.lower(),
                group_counts[group],
            )
            for group in _BoardGroup
            if group_counts[group] > 0
        )
        result.append(
            _BoardPageInitiative(
                str(initiative.initiative_id),
                definition.title,
                definition.goal,
                definition.rationale,
                definition.success_signal,
                judgment,
                definition.project_references,
                member_counts.delivered,
                member_counts.unfinished,
                member_counts.cancelled,
                member_counts.superseded,
                total,
                breakdown,
                tuple(remaining_refs),
            )
        )
    return tuple(result)


def _render_markdown_entry(
    item: query_models.BoardItem,
    projection: roadmap.Projection,
    live_item_ids: frozenset[str],
    titles: Mapping[WorkItemId, str],
    initiatives_map: Mapping[WorkItemId, tuple[tuple[str, str], ...]],
    off_roadmap_set: frozenset[WorkItemId],
) -> str:
    item_id = WorkItemId(item.overview.item_id)
    status = projection.statuses[item_id]
    item_inits = initiatives_map.get(item_id, ())
    tags = (
        "Off-roadmap"
        if item_id in off_roadmap_set
        else " · ".join(title for _, title in item_inits)
        if item_inits
        else "No initiative"
    )
    lines = [
        f"- [`{item.overview.item_id}`](items/{item.overview.item_id}.md) ({tags}) · changed {_utc_label(item.updated_at)}",
        f"  {item.overview.label}",
    ]
    if (preparation := _active_preparation(item.overview.state, item.overview.preparation)) is not None:
        lines.append(
            f"  - being prepared · {preparation.task_id} on {preparation.host_id}, "
            f"lease expires {_utc_label(datetime.fromisoformat(preparation.expires_at))}"
        )
    elif item.attempt is not None:
        condition_view = _condition(item.attempt.condition)
        cp_title = (
            item.attempt.checkpoint.title
            if isinstance(item.attempt.checkpoint, query_models.BoardCheckpoint)
            else "Current brief unreadable"
        )
        lines.append(f"  - {cp_title} · {condition_view.label}")
    lines.extend(_render_markdown_status_details(item, item_id, status, projection, live_item_ids, titles))
    unlocks = _unlock_refs(item_id, projection, live_item_ids, titles)
    if unlocks:
        noun = "item" if len(unlocks) == 1 else "items"
        lines.append(f"  - Unlocks {len(unlocks)} {noun}:")
        for ref in unlocks:
            lines.append(f"    - [`{ref.item_id}`](items/{ref.item_id}.md) ({ref.status_label})")
            lines.append(f"      {ref.title}")
    if item.attempt is not None and item.attempt.decision_batch is not None:
        lines.append("  " + history.nest_record_text(_render_decision_batch(item.attempt.decision_batch), "  "))
    return "\n".join(lines) + "\n"


def _render_markdown_status_details(
    item: query_models.BoardItem,
    item_id: WorkItemId,
    status: roadmap.LiveStatus,
    projection: roadmap.Projection,
    live_item_ids: frozenset[str],
    titles: Mapping[WorkItemId, str],
) -> list[str]:
    lines: list[str] = []
    match status:
        case roadmap.WaitingOnOtherWork():
            waits_for = _unfinished_prerequisite_refs(item_id, projection, live_item_ids, titles)
            if waits_for:
                lines.append("  - Waits for:")
                for ref in waits_for:
                    cp = f" (checkpoint {ref.checkpoint_id})" if ref.checkpoint_id is not None else ""
                    lines.append(f"    - [`{ref.item_id}`](items/{ref.item_id}.md){cp} ({ref.status_label})")
                    lines.append(f"      {ref.title}")
        case roadmap.OnHold():
            if item.overview.hold is not None:
                lines.append(f"  - {markdown_hold_sentence(item.overview.hold.parts, 'items/')}")
        case roadmap.CannotProceed(reason=reason):
            lines.append(f"  - {roadmap.cannot_proceed_text(reason)}")
        case roadmap.InProgress() | roadmap.CanStartNow():
            pass
        case _ as unreachable:
            assert_never(unreachable)
    return lines


def _render_markdown_initiatives(
    projection: roadmap.Projection, live_item_ids: frozenset[str], titles: Mapping[WorkItemId, str]
) -> str:
    initiative_lines: list[str] = []
    for initiative in _page_initiatives(projection, live_item_ids, titles):
        breakdown = (
            ", ".join(f"{entry.count} {entry.label}" for entry in initiative.remaining_by_status)
            if initiative.remaining_by_status
            else "none remaining"
        )
        extra = [
            *(f"{initiative.cancelled} cancelled" for _ in (1,) if initiative.cancelled),
            *(f"{initiative.superseded} superseded" for _ in (1,) if initiative.superseded),
        ]
        extra_suffix = f" ({', '.join(extra)})" if extra else ""
        refs = (
            f"  - Project references: {', '.join(initiative.project_references)}\n"
            if initiative.project_references
            else ""
        )
        initiative_lines.append(
            f"- **{initiative.title}** — {initiative.delivered} of {initiative.total} delivered{extra_suffix}; "
            f"remaining: {breakdown}\n"
            f"  - Goal: {initiative.goal}\n"
            f"  - Rationale: {initiative.rationale}\n"
            f"  - Success signal: {initiative.success_signal}\n"
            f"  - Goal assessment: {initiative.goal_assessment}\n" + refs
        )
    return f"## Initiatives\n\n{''.join(initiative_lines) or '- None.\n'}\n"


def _render_board_markdown(board: query_models.BoardPortfolio, projection: roadmap.Projection) -> bytes:
    live_item_ids = frozenset(item.overview.item_id for item in board.items)
    titles = {item.item_id: item.title for item in projection.facts.items}
    titles.update({WorkItemId(item.overview.item_id): item.overview.label for item in board.items})
    initiatives_map = _initiatives_by_item(projection)
    off_roadmap_set = frozenset(projection.off_roadmap)
    sections = [
        f"## {group.value} ({len(grouped)})\n\n"
        + (
            "".join(
                _render_markdown_entry(item, projection, live_item_ids, titles, initiatives_map, off_roadmap_set)
                for item in grouped
            )
            or "- None.\n"
        )
        + "\n"
        for group, grouped in _board_groups(board.items, projection)
    ]
    updated = (
        "" if board.updated_at is None else f"Updated {_utc_label(board.updated_at)}, when the newest item changed. "
    )
    return (
        _render_header("work-board-view")
        + "# Board\n\n"
        + updated
        + f"[{BOARD_HTML}]({BOARD_HTML}) adds filtering, the dependency tree, expandable item details and initiative history.\n\n"
        + "".join(sections)
        + _render_markdown_initiatives(projection, live_item_ids, titles)
        + f"---\n\n{_board_footer()}\n"
    ).encode()


class _BoardPageDependency(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    reason: str
    on_board: bool
    unsatisfied: bool


class _BoardPageReference(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    title: str
    status_key: str
    status_label: str
    on_board: bool
    checkpoint_id: str | None


class _BoardPageItemInitiative(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    initiative_id: str
    title: str


class _BoardPageStatusCount(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    group: str
    status_key: str
    label: str
    count: int


class _BoardPageInitiative(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    initiative_id: str
    title: str
    goal: str
    rationale: str
    success_signal: str
    goal_assessment: str
    project_references: tuple[str, ...]
    delivered: int
    unfinished: int
    cancelled: int
    superseded: int
    total: int
    remaining_by_status: tuple[_BoardPageStatusCount, ...]
    remaining_items: tuple[_BoardPageReference, ...]


class _BoardPageTreePointer(msgspec.Struct, tag="pointer", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    item_id: str
    shown_under: str


class _BoardPageTreeNode(msgspec.Struct, tag="node", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    item_id: str
    unlock_count: int
    children: tuple[_BoardPageTreeNode | _BoardPageTreePointer, ...]


class _BoardPageTree(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    roots: tuple[_BoardPageTreeNode, ...]
    independent: tuple[str, ...]


class _BoardPageHold(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The shared hold sentence, with each waited-for item as a link part."""

    parts: tuple[html_hold.Part, ...]
    resume_needed: bool


class _BoardPageCondition(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One recorded condition: its kind, label, the time and the record that time comes from, and recorded text."""

    kind: str
    label: str
    at: str | None
    time_source: str | None
    text: str | None
    absence: str | None


class _BoardPageRecordedRemainingWork(
    msgspec.Struct, tag="recorded", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    text: str


class _BoardPageFinalCheckpoint(msgspec.Struct, tag="final", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class _BoardPageCheckpoint(msgspec.Struct, tag="checkpoint", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    checkpoint_id: str
    title: str
    brief_revision: int
    brief_accepted_at: str
    remaining_work: (
        _BoardPageRecordedRemainingWork | _BoardPageFinalCheckpoint | work_brief_models.FinalHumanStepsDisposition
    )


class _BoardPageUnreadableBrief(
    msgspec.Struct, tag="unreadable-brief", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: str
    message: str


class _BoardPageMilestone(msgspec.Struct, tag="accepted", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    history_id: int
    accepted_at: str
    checkpoint_id: str
    evidence: str


class _BoardPageUnreadableMilestone(
    msgspec.Struct, tag="unreadable", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    history_id: int
    committed_at: str
    defect: str


class _BoardPageNextStep(msgspec.Struct, tag="next-step", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    text: str


class _BoardPageStanding(msgspec.Struct, tag="attempt", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    checkpoint: _BoardPageCheckpoint | _BoardPageUnreadableBrief
    condition: _BoardPageCondition
    milestones: tuple[_BoardPageMilestone | _BoardPageUnreadableMilestone, ...]
    decision_batch: decision_batches.DecisionBatchView | None


class _BoardPageTextChange(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: str
    before: str | None
    after: str | None


class _BoardPageListChange(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: str
    added: tuple[str, ...]
    removed: tuple[str, ...]


class _BoardPageObligationChange(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    before: str
    after: str


class _BoardPageScopeChanges(msgspec.Struct, tag="changes", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    texts: tuple[_BoardPageTextChange, ...]
    lists: tuple[_BoardPageListChange, ...]
    obligations_added: tuple[str, ...]
    obligations_removed: tuple[str, ...]
    obligations_changed: tuple[_BoardPageObligationChange, ...]


class _BoardPageOriginalScope(
    msgspec.Struct, tag="original", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    pass


class _BoardPageScopeRevision(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: int
    accepted_at: str
    reason: str
    changes: _BoardPageScopeChanges | _BoardPageOriginalScope


class _BoardPageScope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The current accepted definition; a field its stored schema lacks is null."""

    revision: int
    objective: str
    hypothesis: str
    scope: tuple[str, ...]
    non_scope: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    obligations: tuple[str, ...] | None
    evidence: tuple[str, ...]
    checkout_policy: str | None
    route_facts: history.RouteFactsPayload | None


class _BoardPagePreparation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Active non-expired preparation authority held on a ready item."""

    task_id: str
    host_id: str
    expires_at: str


class _BoardPageItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    title: str
    state: str
    group: str
    status_key: str
    status_label: str
    updated_at: str
    effect: str
    unlock: str
    initiatives: tuple[_BoardPageItemInitiative, ...]
    off_roadmap: bool
    waits_for: tuple[_BoardPageReference, ...]
    unlocks: tuple[_BoardPageReference, ...]
    cannot_proceed: str | None
    dependencies: tuple[_BoardPageDependency, ...]
    hold: _BoardPageHold | None
    preparation: _BoardPagePreparation | None
    standing: _BoardPageNextStep | _BoardPageStanding
    intake_next_action: str | None
    intake_notes: str | None
    scope_revisions: tuple[_BoardPageScopeRevision, ...]
    scope: _BoardPageScope


class _BoardPageTotals(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    delivered: int
    unfinished: int
    cancelled: int
    superseded: int


class _BoardPage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-board-page/v4"]
    totals: _BoardPageTotals
    notice: str
    updated_at: str | None
    footer: str
    groups: tuple[str, ...]
    items: tuple[_BoardPageItem, ...]
    tree: _BoardPageTree
    initiatives: tuple[_BoardPageInitiative, ...]
    has_unassigned: bool
    has_off_roadmap: bool


def _unsatisfied_first(dependencies: tuple[_BoardPageDependency, ...]) -> tuple[_BoardPageDependency, ...]:
    """List dependencies that still apply before solved ones, keeping stored order within each group."""

    return tuple(value for value in dependencies if value.unsatisfied) + tuple(
        value for value in dependencies if not value.unsatisfied
    )


def _condition(  # noqa: C901, PLR0912 - one exhaustive presentation of the closed condition family
    condition: query_models.BoardCondition,
) -> _BoardPageCondition:
    """Present a recorded condition with the record its time comes from, and name absent text as absent."""

    match condition:
        case query_models.ActivatedCondition(at=at):
            return _BoardPageCondition(
                "activated", "Attempt started", _utc_instant(at), "Activation receipt committed", None, None
            )
        case query_models.ResumedCondition(at=at):
            return _BoardPageCondition("resumed", "Resumed", _utc_instant(at), "Resume receipt committed", None, None)
        case query_models.PausedCondition(at=at, reason=reason):
            return _BoardPageCondition(
                "paused",
                "Paused",
                _utc_instant(at),
                "Pause receipt committed",
                reason,
                "No pause reason is recorded." if reason is None else None,
            )
        case query_models.BlockedCondition(at=at, reason_recorded=reason_recorded):
            return _BoardPageCondition(
                "blocked",
                "Blocked",
                _utc_instant(at),
                "Block receipt committed",
                None,
                None
                if reason_recorded
                else "This hold was recorded before Pinboard required a reason, so its reason was not recorded at the time.",
            )
        case query_models.ReboundCondition(at=at, attempt_state=attempt_state, pause_reason=reason):
            paused = attempt_state == work_models.AttemptState.PAUSED
            return _BoardPageCondition(
                "rebound",
                "Rebound to a new brief, still paused" if paused else "Rebound to a new brief",
                _utc_instant(at),
                "Rebind receipt committed",
                reason,
                "No pause reason is recorded." if paused and reason is None else None,
            )
        case query_models.SubmittedForReviewCondition(at=at):
            return _BoardPageCondition(
                "submitted", "Submitted for review", _utc_instant(at), "Submission receipt committed", None, None
            )
        case query_models.ReviewedReadyCondition(ready_at=ready_at):
            return _BoardPageCondition(
                "reviewed-ready",
                "Reviewed ready, waiting for acceptance",
                _utc_instant(ready_at),
                "Ready review record accepted",
                None,
                None,
            )
        case query_models.ReturnedCondition(at=at, reason=reason):
            return _BoardPageCondition(
                "returned", "Returned for correction", _utc_instant(at), "Return receipt committed", reason, None
            )
        case query_models.RetainedReturnedCondition(at=at, reason=reason):
            return _BoardPageCondition(
                "returned",
                "Returned for correction",
                _utc_instant(at),
                "Return receipt committed",
                reason,
                "No return reason is recorded." if reason is None else None,
            )
        case query_models.ContinuedCondition(at=at, evidence=evidence):
            return _BoardPageCondition(
                "continued",
                "Review accepted, work continues",
                _utc_instant(at),
                "Acceptance receipt committed",
                evidence,
                "No acceptance evidence is recorded." if evidence is None else None,
            )
        case query_models.AmendedFromReviewCondition(at=at, amendment_class=amendment_class, change=change):
            return _BoardPageCondition(
                "amended",
                f"Candidate being amended ({amendment_class.value})",
                _utc_instant(at),
                "Amendment receipt committed",
                change,
                None,
            )
        case query_models.CheckpointAcceptedCondition(at=at, checkpoint=checkpoint, evidence=evidence):
            return _BoardPageCondition(
                "checkpoint-accepted",
                f"Checkpoint {checkpoint} accepted",
                _utc_instant(at),
                "Checkpoint acceptance receipt committed",
                evidence,
                None,
            )
        case query_models.RetainedCheckpointAcceptedCondition(at=at, checkpoint=checkpoint, evidence=evidence):
            return _BoardPageCondition(
                "checkpoint-accepted",
                "Checkpoint accepted" if checkpoint is None else f"Checkpoint {checkpoint} accepted",
                _utc_instant(at),
                "Checkpoint acceptance receipt committed",
                evidence,
                "No acceptance evidence is recorded." if evidence is None else None,
            )
        case query_models.RecordedActionCondition(at=at, action_kind=action_kind):
            return _BoardPageCondition(
                "recorded-action",
                f"Latest recorded action: {action_kind.value}",
                _utc_instant(at),
                "Receipt committed",
                None,
                None,
            )
        case query_models.UnreadableCondition(history_id=history_id, at=at, defect=defect):
            return _BoardPageCondition(
                "unreadable",
                f"Unreadable recorded condition (history {history_id})",
                _utc_instant(at),
                "Receipt committed",
                None,
                defect,
            )
        case query_models.NoReceiptCondition():
            return _BoardPageCondition(
                "no-receipt",
                "No receipt is recorded at this attempt's latest revision",
                None,
                None,
                None,
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _page_checkpoint(
    checkpoint: query_models.BoardCheckpoint | query_models.UnreadableBrief,
) -> _BoardPageCheckpoint | _BoardPageUnreadableBrief:
    match checkpoint:
        case query_models.UnreadableBrief(attempt_id=attempt_id, message=message):
            return _BoardPageUnreadableBrief(str(attempt_id), message)
        case query_models.BoardCheckpoint(remaining_work=remaining_work):
            remaining: (
                _BoardPageRecordedRemainingWork
                | _BoardPageFinalCheckpoint
                | work_brief_models.FinalHumanStepsDisposition
            )
            match remaining_work:
                case query_models.RecordedRemainingWork(text=text):
                    remaining = _BoardPageRecordedRemainingWork(text)
                case query_models.FinalCheckpoint():
                    remaining = _BoardPageFinalCheckpoint()
                case work_brief_models.FinalHumanStepsDisposition() as final_steps:
                    remaining = final_steps
                case _ as unreachable:
                    assert_never(unreachable)
            return _BoardPageCheckpoint(
                checkpoint.checkpoint_id,
                checkpoint.title,
                checkpoint.brief_revision,
                _utc_instant(checkpoint.brief_accepted_at),
                remaining,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _standing(item: query_models.BoardItem) -> _BoardPageNextStep | _BoardPageStanding:
    attempt = item.attempt
    if attempt is None:
        return _BoardPageNextStep(_board_next_step(item.overview.state, item.overview.hold, item.overview.preparation))
    return _BoardPageStanding(
        _page_checkpoint(attempt.checkpoint),
        _condition(attempt.condition),
        tuple(
            _BoardPageMilestone(
                int(value.history_id), _utc_instant(value.accepted_at), value.checkpoint_id, value.evidence
            )
            if isinstance(value, query_models.BoardMilestone)
            else _BoardPageUnreadableMilestone(int(value.history_id), _utc_instant(value.committed_at), value.defect)
            for value in attempt.milestones
        ),
        attempt.decision_batch,
    )


def _text_field_label(field: query_models.DefinitionTextField) -> str:
    match field:
        case query_models.DefinitionTextField.TITLE:
            return "Title"
        case query_models.DefinitionTextField.OBJECTIVE:
            return "Objective"
        case query_models.DefinitionTextField.HYPOTHESIS:
            return "Reason"
        case query_models.DefinitionTextField.EFFECT:
            return "Expected result"
        case query_models.DefinitionTextField.UNLOCK:
            return "What this unlocks"
        case query_models.DefinitionTextField.CHECKOUT_POLICY:
            return "Checkout policy"
        case _ as unreachable:
            assert_never(unreachable)


def _list_field_label(field: query_models.DefinitionListField) -> str:
    match field:
        case query_models.DefinitionListField.SCOPE:
            return "Scope"
        case query_models.DefinitionListField.NON_SCOPE:
            return "Outside scope"
        case query_models.DefinitionListField.ACCEPTANCE_CRITERIA:
            return "Acceptance criteria"
        case query_models.DefinitionListField.EVIDENCE:
            return "Evidence"
        case query_models.DefinitionListField.DEPENDENCIES:
            return "Dependencies"
        case query_models.DefinitionListField.CHECKPOINTS:
            return "Checkpoints"
        case _ as unreachable:
            assert_never(unreachable)


def _obligation_text(value: work_models.DefinitionObligation | history.WorkObligationPayload) -> str:
    origin = ""
    if (
        isinstance(value, work_models.CarriedWorkObligation | history.OriginObligationPayload)
        and value.origin is not None
    ):
        origin = f" [origin: {value.origin.item_id}@{value.origin.definition_revision}/obligation/{value.origin.obligation_id}]"
    return f"{value.obligation_id} ({_deferral_label(value.deferral_policy)}): {value.statement}{origin}"


def _scope_revision(value: query_models.BoardScopeRevision) -> _BoardPageScopeRevision:
    changes = value.changes
    match changes:
        case query_models.OriginalScope():
            page_changes: _BoardPageScopeChanges | _BoardPageOriginalScope = _BoardPageOriginalScope()
        case query_models.ScopeRevisionChanges():
            page_changes = _BoardPageScopeChanges(
                tuple(
                    _BoardPageTextChange(_text_field_label(change.field), change.before, change.after)
                    for change in changes.texts
                ),
                tuple(
                    _BoardPageListChange(_list_field_label(change.field), change.added, change.removed)
                    for change in changes.lists
                ),
                tuple(_obligation_text(obligation) for obligation in changes.obligations_added),
                tuple(_obligation_text(obligation) for obligation in changes.obligations_removed),
                tuple(
                    _BoardPageObligationChange(_obligation_text(change.before), _obligation_text(change.after))
                    for change in changes.obligations_changed
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
    return _BoardPageScopeRevision(value.revision, _utc_instant(value.accepted_at), value.reason, page_changes)


def _page_scope(item: query_models.BoardItem) -> _BoardPageScope:
    definition = item.definition
    match definition:
        case history.WorkItemDefinitionPayload() | history.ClassifiedWorkItemDefinitionPayload():
            obligations: tuple[str, ...] | None = tuple(_obligation_text(value) for value in definition.obligations)
            checkout_policy: str | None = definition.checkout_policy.value
        case definition_compatibility.HistoricalDefinitionV1():
            obligations = None
            checkout_policy = None
        case _ as unreachable:
            assert_never(unreachable)
    return _BoardPageScope(
        item.scope_revisions[-1].revision,
        definition.objective,
        definition.hypothesis,
        definition.scope,
        definition.non_scope,
        definition.acceptance_criteria,
        obligations,
        definition.evidence,
        checkout_policy,
        definition.route_facts if isinstance(definition, history.ClassifiedWorkItemDefinitionPayload) else None,
    )


def _page_hold(hold: unblockers.HoldDescription | None, live_item_ids: frozenset[str]) -> _BoardPageHold | None:
    if hold is None:
        return None
    return _BoardPageHold(html_hold.sentence_parts(hold, live_item_ids), hold.resume_needed)


def _page_preparation(
    state: work_models.WorkState, preparation: query_models.PreparationStatusView | None
) -> _BoardPagePreparation | None:
    active = _active_preparation(state, preparation)
    if active is None:
        return None
    return _BoardPagePreparation(
        active.task_id, active.host_id, _utc_instant(datetime.fromisoformat(active.expires_at))
    )


def _page_tree_node(node: roadmap.TreeNode) -> _BoardPageTreeNode:
    children: list[_BoardPageTreeNode | _BoardPageTreePointer] = []
    for child in node.children:
        match child:
            case roadmap.TreeNode():
                children.append(_page_tree_node(child))
            case roadmap.TreePointer(item_id=item_id, shown_under=shown_under):
                children.append(_BoardPageTreePointer(str(item_id), str(shown_under)))
            case _ as unreachable:
                assert_never(unreachable)
    return _BoardPageTreeNode(str(node.item_id), node.unlock_count, tuple(children))


def _page_tree(tree: roadmap.DependencyTree) -> _BoardPageTree:
    return _BoardPageTree(
        tuple(_page_tree_node(root) for root in tree.roots),
        tuple(str(item_id) for item_id in tree.independent),
    )


def _board_page_item(
    value: query_models.BoardItem,
    live_item_ids: frozenset[str],
    projection: roadmap.Projection,
    initiatives_map: Mapping[WorkItemId, tuple[tuple[str, str], ...]],
    off_roadmap_set: frozenset[WorkItemId],
    titles: Mapping[WorkItemId, str],
) -> _BoardPageItem:
    item = value.overview
    item_id = WorkItemId(item.item_id)
    status = projection.statuses[item_id]
    waits_for = (
        _unfinished_prerequisite_refs(item_id, projection, live_item_ids, titles)
        if isinstance(status, roadmap.WaitingOnOtherWork)
        else ()
    )
    cannot_proceed = roadmap.cannot_proceed_text(status.reason) if isinstance(status, roadmap.CannotProceed) else None
    return _BoardPageItem(
        item.item_id,
        item.label,
        item.state.value,
        _status_group(status).value,
        _status_key(status),
        _status_label(status),
        _utc_instant(value.updated_at),
        item.effect,
        item.unlock,
        tuple(_BoardPageItemInitiative(init_id, title) for init_id, title in initiatives_map.get(item_id, ())),
        item_id in off_roadmap_set,
        waits_for,
        _unlock_refs(item_id, projection, live_item_ids, titles),
        cannot_proceed,
        _unsatisfied_first(
            tuple(
                _BoardPageDependency(
                    dependency.item_id,
                    dependency.reason,
                    dependency.item_id in live_item_ids,
                    dependency.target in item.unsatisfied_dependencies,
                )
                for dependency in item.dependency_reasons
            )
        ),
        _page_hold(item.hold, live_item_ids),
        _page_preparation(item.state, item.preparation),
        _standing(value),
        item.next_action,
        item.notes,
        tuple(_scope_revision(revision) for revision in value.scope_revisions),
        _page_scope(value),
    )


def _board_page_data(board: query_models.BoardPortfolio, projection: roadmap.Projection) -> bytes:
    """Encode page data as JSON that cannot close its script element or break a JavaScript string."""

    live_item_ids = frozenset(item.overview.item_id for item in board.items)
    titles = {item.item_id: item.title for item in projection.facts.items}
    titles.update({WorkItemId(item.overview.item_id): item.overview.label for item in board.items})
    initiatives_map = _initiatives_by_item(projection)
    off_roadmap_set = frozenset(projection.off_roadmap)
    page_items = tuple(
        _board_page_item(value, live_item_ids, projection, initiatives_map, off_roadmap_set, titles)
        for value in board.items
    )
    totals = projection.totals
    page = _BoardPage(
        "pinboard-board-page/v4",
        _BoardPageTotals(totals.delivered, totals.unfinished, totals.cancelled, totals.superseded),
        NOTICE,
        None if board.updated_at is None else _utc_instant(board.updated_at),
        _board_footer(),
        tuple(group.value for group in _BoardGroup),
        page_items,
        _page_tree(projection.tree),
        _page_initiatives(projection, live_item_ids, titles),
        any(not item.initiatives and not item.off_roadmap for item in page_items),
        any(item.off_roadmap for item in page_items),
    )
    return (
        msgspec.json.encode(page)
        .replace(b"&", b"\\u0026")
        .replace(b"<", b"\\u003c")
        .replace(b">", b"\\u003e")
        .replace("\u2028".encode(), b"\\u2028")
        .replace("\u2029".encode(), b"\\u2029")
    )


_BOARD_PAGE_HEAD = """<!doctype html>
<!-- Generated projection; SQLite is authoritative. -->
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pinboard board</title>
<style>
:root { color-scheme: light dark;
  --bg: light-dark(#fbfbfa, #171716); --fg: light-dark(#1d1d1b, #ececea);
  --muted: light-dark(#6a6a64, #a2a29b); --line: light-dark(#deded8, #353532);
  --card: light-dark(#ffffff, #20201f); --accent: light-dark(#2f5fb3, #8fb0ea);
  --add: light-dark(#2e7d32, #7cc47f); --remove: light-dark(#b3261e, #f28b82);
  --s-progress: light-dark(#9a6700, #e3b341); --s-start: light-dark(#1a7f37, #56d364);
  --s-waiting: light-dark(#6a6a64, #a2a29b); --s-hold: light-dark(#6f42c1, #d2a8ff);
  --s-cannot: light-dark(#b3261e, #f28b82); }
:root:has(#theme-light:checked) { color-scheme: light; }
:root:has(#theme-dark:checked) { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; padding: clamp(1rem, 2.5vw, 2rem); background: var(--bg); color: var(--fg);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }
header, .controls, main, footer { max-width: 980px; margin: 0 auto; }
header { display: flex; flex-wrap: wrap; gap: 0.5rem 1.25rem; align-items: baseline; justify-content: space-between;
  margin-bottom: 1rem; }
.header-title { display: flex; flex-wrap: wrap; gap: 0.35rem 0.75rem; align-items: baseline; }
h1 { font-size: 1.35rem; margin: 0; }
h2 { font-size: 1.05rem; margin: 2rem 0 0.65rem; display: flex; align-items: baseline; gap: 0.5rem; }
h2 .n { color: var(--muted); font-weight: 400; font-size: 0.92rem; }
h3 { font-size: 0.95rem; margin: 0.85rem 0 0.3rem; }
h4 { font-size: 0.9rem; margin: 0.65rem 0 0.25rem; }
.theme { display: inline-flex; flex-wrap: wrap; gap: 0.35rem 0.85rem; border: none; padding: 0; margin: 0;
  font-size: 0.86rem; color: var(--muted); }
.theme legend { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
.theme label { cursor: pointer; white-space: nowrap; }
.theme input { accent-color: var(--accent); }
.controls { display: flex; flex-wrap: wrap; gap: 0.5rem 0.75rem; align-items: center; margin-bottom: 0.6rem; }
.view-switch { display: inline-flex; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
.view-switch button { font: inherit; font-size: 0.88rem; padding: 0.35rem 0.75rem; border: none;
  background: transparent; color: var(--muted); cursor: pointer; }
.view-switch button.active { background: var(--card); color: var(--fg); font-weight: 600;
  box-shadow: inset 0 0 0 1px var(--line); }
.controls input, .controls select { font: inherit; font-size: 0.9rem; padding: 0.38rem 0.65rem;
  border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); }
.controls input { flex: 1 1 220px; min-width: 160px; }
.summary-bar { max-width: 980px; margin: 0 auto 0.5rem; display: flex; flex-wrap: wrap; gap: 0.25rem 0.9rem;
  justify-content: flex-end; font-size: 0.86rem; color: var(--muted); }
.summary-bar strong { color: var(--fg); font-weight: 600; }
.notice, .count, .empty, .context, .when { color: var(--muted); font-size: 0.86rem; }
.entry { border-top: 1px solid var(--line); padding: 0.75rem 0; }
.entry.target-highlight { background: color-mix(in srgb, var(--accent) 10%, transparent); border-radius: 6px;
  padding-left: 0.5rem; padding-right: 0.5rem; }
.entry-head { display: flex; flex-wrap: wrap; gap: 0.2rem 0.75rem; align-items: baseline; justify-content: space-between; }
.id { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.88rem; font-weight: 600;
  overflow-wrap: anywhere; text-decoration: none; color: var(--fg); }
a.id:hover { color: var(--accent); text-decoration: underline; }
.side { color: var(--muted); font-size: 0.83rem; display: flex; flex-wrap: wrap; gap: 0.2rem 0.45rem;
  align-items: baseline; justify-content: flex-end; }
.tag { color: var(--muted); }
.tag-off-roadmap { color: var(--s-hold); }
.entry-title { margin: 0.22rem 0 0 1rem; overflow-wrap: anywhere; }
.now-line { margin: 0.3rem 0 0 1rem; font-size: 0.88rem; color: var(--muted); overflow-wrap: anywhere; }
.deps { margin: 0.45rem 0 0 1rem; padding-left: 0.85rem; border-left: 2px solid var(--line); }
.deps > .label, .deps > summary { font-size: 0.84rem; color: var(--muted); cursor: pointer; }
.deps > .label { display: block; margin-bottom: 0.25rem; cursor: default; }
.deps ul { list-style: none; margin: 0.25rem 0 0; padding: 0; }
.deps li { padding: 0.25rem 0; }
.deps li p { margin: 0.12rem 0 0; color: var(--muted); font-size: 0.9rem; overflow-wrap: anywhere; }
.deps .reason-text { margin: 0.15rem 0 0; font-size: 0.9rem; overflow-wrap: anywhere; }
.status-badge { font-size: 0.82rem; font-weight: 500; margin-left: 0.45rem; }
.s-in-progress { color: var(--s-progress); }
.s-can-start-now { color: var(--s-start); }
.s-waiting-on-other-work { color: var(--s-waiting); }
.s-on-hold { color: var(--s-hold); }
.s-cannot-proceed { color: var(--s-cannot); }
.checkpoint-tag { color: var(--muted); font-size: 0.82rem; margin-left: 0.35rem; }
details.item-detail { margin: 0.35rem 0 0 1rem; }
details.item-detail > summary { cursor: pointer; font-size: 0.83rem; color: var(--muted); width: fit-content; }
details.item-detail[open] > summary { margin-bottom: 0.4rem; }
.body { padding: 0.65rem 0.85rem; background: var(--card); border: 1px solid var(--line); border-radius: 6px;
  overflow-wrap: anywhere; }
.body p { margin: 0.35rem 0; }
.body ul, .body ol { margin: 0.25rem 0; padding-left: 1.25rem; }
.unreadable { border-left: 3px solid var(--remove); padding: 0.15rem 0.5rem; }
details.section { margin: 0.5rem 0; }
details.section > summary { cursor: pointer; font-weight: 600; font-size: 0.9rem; }
.rev-entry { border-top: 1px solid var(--line); padding: 0.4rem 0; }
.rev-head { display: flex; flex-wrap: wrap; gap: 0 0.6rem; align-items: baseline; font-size: 0.86rem; }
.entry-kind { font-weight: 600; }
.added { color: var(--add); }
.removed { color: var(--remove); }
.record { margin: 0.35rem 0; }
.record .lead { font-weight: 600; }
.record .detail p { margin: 0.15rem 0; }
.record .detail ul, .record .detail ol { margin: 0.15rem 0 0.35rem; padding-left: 1.35rem; }
.record .label { color: var(--add); font-weight: 600; margin-right: 0.25rem; }
.record .references { color: var(--muted); font-size: 0.8rem; }
code.inline { font-size: 0.86em; padding: 0 0.2rem; border-radius: 3px;
  background: color-mix(in srgb, var(--line) 55%, transparent); }
.stamp { cursor: pointer; border-bottom: 1px dotted currentColor; }
a { color: var(--accent); }
/* Tree view */
.tree-intro { color: var(--muted); font-size: 0.9rem; margin: 0 0 1rem; }
.tree-branch { margin: 0.45rem 0; }
.tree-branch > summary { cursor: pointer; list-style: none; display: block; }
.tree-branch > summary::-webkit-details-marker { display: none; }
.tree-children { border-left: 1px solid var(--line); margin: 0.25rem 0 0.25rem 0.45rem; padding-left: 0.95rem; }
.tree-line { display: flex; flex-wrap: wrap; gap: 0.2rem 0.65rem; align-items: baseline; justify-content: space-between; }
.tree-left { display: flex; flex-wrap: wrap; gap: 0.2rem 0.5rem; align-items: baseline; }
.tree-marker { color: var(--muted); font-size: 0.78rem; width: 0.9rem; display: inline-block; text-align: center; }
.tree-title { margin: 0.15rem 0 0.35rem 1.4rem; overflow-wrap: anywhere; }
.tree-leaf { margin: 0.35rem 0; }
.tree-pointer { margin: 0.3rem 0; font-size: 0.88rem; color: var(--muted); }
.unlock-pill { color: var(--muted); font-size: 0.82rem; }
.unlock-pill strong { color: var(--fg); }
.dimmed { opacity: 0.3; }
/* Initiatives */
#initiatives { margin-top: 2.5rem; padding-top: 1rem; border-top: 1px solid var(--line); }
.initiatives-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 0.5rem; }
details.initiative-line { border-top: 1px solid var(--line); padding: 0.55rem 0; }
details.initiative-line > summary { cursor: pointer; display: flex; flex-wrap: wrap; gap: 0.25rem 0.85rem;
  align-items: baseline; justify-content: space-between; }
.init-name { font-weight: 600; }
.init-stats { color: var(--muted); font-size: 0.86rem; }
.init-body { margin: 0.5rem 0 0.25rem 1rem; padding-left: 0.85rem; border-left: 2px solid var(--line);
  font-size: 0.92rem; }
.init-body p { margin: 0.3rem 0; overflow-wrap: anywhere; }
.init-items { list-style: none; padding: 0; margin: 0.35rem 0; }
.init-items li { padding: 0.2rem 0; }
.init-items li p { margin: 0.1rem 0 0; color: var(--muted); font-size: 0.88rem; }
footer { margin-top: 2.5rem; padding-top: 1rem; border-top: 1px solid var(--line); color: var(--muted);
  font-size: 0.86rem; }
</style>
</head>
<body>
<header>
<div class="header-title">
<h1>Board</h1>
<a href="map.html">Effort map</a>
<span id="board-meta" class="when"></span>
</div>
<fieldset class="theme"><legend>Theme</legend>
<label><input type="radio" name="theme" id="theme-system" value="system" checked> System</label>
<label><input type="radio" name="theme" id="theme-light" value="light"> Light</label>
<label><input type="radio" name="theme" id="theme-dark" value="dark"> Dark</label>
</fieldset>
</header>
<div class="controls">
<div class="view-switch" role="tablist" aria-label="Board view">
<button id="btn-status" type="button" role="tab" aria-selected="true" class="active">By status</button>
<button id="btn-tree" type="button" role="tab" aria-selected="false">Dependency tree</button>
</div>
<input id="filter-text" type="search" placeholder="Filter by id or text" aria-label="Filter by id or text">
<select id="filter-initiative" aria-label="Filter by initiative"><option value="">All initiatives</option></select>
</div>
<div id="summary-bar" class="summary-bar"></div>
<main>
<div id="status-view"></div>
<div id="tree-view" hidden></div>
<section id="initiatives"></section>
</main>
<footer id="board-footer"></footer>
<noscript><p>Open <a href="board.md">board.md</a> for the live work list. Enable JavaScript for the interactive board, including inline initiative history and Off-roadmap history.</p></noscript>
<script id="board-data" type="application/json">"""

_BOARD_PAGE_TAIL = """<script>
(function () {
  "use strict";
  var data = JSON.parse(document.getElementById("board-data").textContent);
  var statusView = document.getElementById("status-view");
  var treeView = document.getElementById("tree-view");
  var initiativesSection = document.getElementById("initiatives");
  var summaryBar = document.getElementById("summary-bar");
  var textInput = document.getElementById("filter-text");
  var initSelect = document.getElementById("filter-initiative");
  var btnStatus = document.getElementById("btn-status");
  var btnTree = document.getElementById("btn-tree");
  var itemsById = {};
  data.items.forEach(function (item) { itemsById[item.item_id] = item; });
  var statusSections = [];
  var treeRows = [];
  var stamps = [];
  var absoluteVisible = false;
  var activeView = "status";

  function node(tag, className, content) {
    var element = document.createElement(tag);
    if (className) { element.className = className; }
    if (content !== undefined && content !== null) { element.textContent = content; }
    return element;
  }

  function safeLink(target, label, className) {
    var allowed = /^(https?:|file:|[^:]*$)/.test(target);
    if (!allowed) { return node("span", className || null, label); }
    var a = node("a", className || null, label);
    a.href = target;
    return a;
  }

  function relativeAge(instant) {
    var diff = Math.floor((Date.now() - Date.parse(instant)) / 1000);
    var future = diff < 0;
    var seconds = Math.abs(diff);
    var units = [["year", 31536000], ["month", 2592000], ["day", 86400], ["hour", 3600], ["minute", 60]];
    for (var index = 0; index < units.length; index += 1) {
      if (seconds >= units[index][1]) {
        var amount = Math.floor(seconds / units[index][1]);
        var label = amount + " " + units[index][0] + (amount === 1 ? "" : "s");
        return future ? "in " + label : label + " ago";
      }
    }
    return future ? "in under a minute" : "just now";
  }

  function localTime(instant) {
    return new Date(instant).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "long" });
  }

  function renderStamps() {
    stamps.forEach(function (entry) {
      var relative = relativeAge(entry.instant);
      var absolute = localTime(entry.instant);
      entry.element.textContent = absoluteVisible ? absolute : relative;
      entry.element.title = entry.source + ": " + (absoluteVisible ? relative : absolute);
    });
  }

  function swapStamps(event) {
    event.preventDefault();
    event.stopPropagation();
    absoluteVisible = !absoluteVisible;
    renderStamps();
  }

  function stamp(className, instant, source) {
    var time = node("time", className);
    time.dateTime = instant;
    time.tabIndex = 0;
    time.setAttribute("role", "button");
    time.addEventListener("click", swapStamps);
    time.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " ") { swapStamps(event); }
    });
    stamps.push({ element: time, instant: instant, source: source });
    return time;
  }

  function field(parent, label, value) {
    var row = node("p");
    row.appendChild(node("strong", null, label + ": "));
    row.appendChild(document.createTextNode(value));
    parent.appendChild(row);
  }

  function inline(parent, value) {
    value.split(/(`[^`]+`)/).forEach(function (part) {
      if (/^`[^`]+`$/.test(part)) { parent.appendChild(node("code", "inline", part.slice(1, -1))); }
      else if (part) { parent.appendChild(document.createTextNode(part)); }
    });
    return parent;
  }

  function labelled(parent, value) {
    var match = value.match(/^([A-Z][A-Za-z ]{1,30}):(\\s.*)?$/);
    if (!match) { return inline(parent, value); }
    parent.appendChild(node("span", "label", match[1] + ":"));
    if (match[2]) { inline(parent, match[2]); }
    return parent;
  }

  function lightDetail(value) {
    var root = node("div", "detail");
    var list = null;
    value.split("\\n").forEach(function (line) {
      var bullet = line.match(/^- (.*)$/);
      var numbered = line.match(/^(\\d+)\\. (.*)$/);
      if (bullet || numbered) {
        var kind = bullet ? "ul" : "ol";
        if (!list || list.tagName.toLowerCase() !== kind) { list = node(kind); root.appendChild(list); }
        labelled(list.appendChild(node("li")), bullet ? bullet[1] : numbered[2]);
        return;
      }
      list = null;
      if (line.trim()) { labelled(root.appendChild(node("p")), line); }
    });
    return root;
  }

  function recordText(parent, value) {
    var box = node("div", "record");
    var lines = value.split("\\n");
    if (lines.length === 1) {
      box.appendChild(node("p", null, value));
      parent.appendChild(box);
      return;
    }
    box.appendChild(node("p", "lead", lines[0]));
    var rest = lines.slice(1).join("\\n").replace(/^\\n+/, "");
    var references = null;
    var match = rest.match(/\\n*(References: [^\\n]*)$/);
    if (match) { references = match[1]; rest = rest.slice(0, match.index); }
    if (rest) { box.appendChild(lightDetail(rest)); }
    if (references) { box.appendChild(node("p", "references", references)); }
    parent.appendChild(box);
  }

  function firstLine(value) { return value.split("\\n")[0]; }

  function conditionTime(parent, condition) {
    if (condition.at) {
      parent.appendChild(document.createTextNode(" "));
      parent.appendChild(stamp("stamp", condition.at, condition.time_source));
    }
  }

  function switchView(view) {
    activeView = view;
    statusView.hidden = view !== "status";
    treeView.hidden = view !== "tree";
    btnStatus.classList.toggle("active", view === "status");
    btnTree.classList.toggle("active", view === "tree");
    btnStatus.setAttribute("aria-selected", view === "status" ? "true" : "false");
    btnTree.setAttribute("aria-selected", view === "tree" ? "true" : "false");
  }

  function jumpToItem(itemId) {
    switchView("status");
    var target = document.getElementById("item-" + itemId);
    if (!target) { return; }
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.classList.add("target-highlight");
    window.setTimeout(function () { target.classList.remove("target-highlight"); }, 1800);
  }

  function inPageLink(itemId, onBoard, className) {
    var link = node("a", className || "id", itemId);
    if (onBoard) {
      link.href = "#item-" + itemId;
      link.addEventListener("click", function (event) {
        event.preventDefault();
        event.stopPropagation();
        jumpToItem(itemId);
      });
    } else {
      link.href = "items/" + encodeURIComponent(itemId) + ".md";
    }
    return link;
  }

  function holdSentence(parent, hold) {
    hold.parts.forEach(function (part) {
      if (part.kind === "text") {
        parent.appendChild(document.createTextNode(part.text));
        return;
      }
      parent.appendChild(inPageLink(part.item_id, part.on_board, null));
    });
  }

  function holdText(hold) {
    return hold.parts.map(function (part) { return part.kind === "text" ? part.text : part.item_id; }).join("");
  }

  function itemTags(parent, item) {
    if (item.off_roadmap) {
      parent.appendChild(node("span", "tag tag-off-roadmap", "Off-roadmap"));
    } else if (item.initiatives.length) {
      item.initiatives.forEach(function (init, idx) {
        if (idx > 0) { parent.appendChild(document.createTextNode(" \\u00b7 ")); }
        parent.appendChild(node("span", "tag", init.title));
      });
    } else {
      parent.appendChild(node("span", "tag", "No initiative"));
    }
  }

  function itemGroups(item) {
    if (item.off_roadmap) { return ["__off_roadmap__"]; }
    if (item.initiatives.length) {
      return item.initiatives.map(function (init) { return init.initiative_id; });
    }
    return ["__unassigned__"];
  }

  function itemSearchText(item) {
    var standingText = item.standing.kind === "attempt" ? [item.standing.condition.label].concat(
      item.standing.checkpoint.kind === "checkpoint" ? [item.standing.checkpoint.title] : []) : [item.standing.text];
    return [item.item_id, item.title, item.state, item.group, item.status_label, item.effect, item.unlock]
      .concat(item.initiatives.map(function (i) { return i.title + " " + i.initiative_id; }))
      .concat(item.off_roadmap ? ["off-roadmap"] : [])
      .concat(standingText)
      .concat(item.preparation ? ["being prepared", "preparing", item.preparation.task_id, item.preparation.host_id] : [])
      .concat(item.hold ? [holdText(item.hold)] : [])
      .concat(item.cannot_proceed ? [item.cannot_proceed] : [])
      .concat(item.dependencies.map(function (value) { return value.item_id + " " + value.reason; }))
      .join(" ").toLowerCase();
  }

  function entryHead(parent, label, instant, source) {
    var head = node("div", "rev-head");
    head.appendChild(node("span", "entry-kind", label));
    head.appendChild(stamp("stamp", instant, source));
    parent.appendChild(head);
    return head;
  }

  function whereItStands(body, item) {
    if (item.hold) {
      body.appendChild(node("h3", null, "What it waits for"));
      var waits = node("p");
      holdSentence(waits, item.hold);
      body.appendChild(waits);
    }
    if (item.cannot_proceed) {
      body.appendChild(node("h3", null, "Why it cannot proceed"));
      body.appendChild(node("p", null, item.cannot_proceed));
    }
    if (item.preparation) {
      body.appendChild(node("h3", null, "Preparation"));
      var prep = node("p");
      prep.appendChild(node("strong", null, "Being prepared: "));
      prep.appendChild(document.createTextNode(item.preparation.task_id + " on " + item.preparation.host_id +
        " \\u00b7 lease expires "));
      prep.appendChild(stamp("stamp", item.preparation.expires_at, "Preparation lease expires"));
      body.appendChild(prep);
      body.appendChild(node("p", "context", "\\u201c" + item.state +
        "\\u201d is the recorded state; an active preparation lease is held for brief preparation."));
    }
    var standing = item.standing;
    if (standing.kind !== "attempt") {
      field(body, "Next step", standing.text);
      return;
    }
    body.appendChild(node("h3", null, "Where it stands"));
    var checkpoint = standing.checkpoint;
    if (checkpoint.kind === "checkpoint") {
      var current = node("p");
      current.appendChild(node("strong", null, "Current checkpoint: "));
      current.appendChild(document.createTextNode(checkpoint.title + " "));
      current.appendChild(node("code", "inline", checkpoint.checkpoint_id));
      body.appendChild(current);
      var when = node("p", "when");
      when.appendChild(document.createTextNode("Brief revision " + checkpoint.brief_revision + " accepted "));
      when.appendChild(stamp("stamp", checkpoint.brief_accepted_at, "Brief revision accepted"));
      body.appendChild(when);
    } else {
      body.appendChild(node("p", "unreadable", "The current brief of attempt " + checkpoint.attempt_id +
        " is unreadable, so its checkpoint is not shown: " + checkpoint.message));
    }
    var condition = node("p");
    condition.appendChild(node("strong", null, standing.condition.label));
    conditionTime(condition, standing.condition);
    body.appendChild(condition);
    if (standing.condition.text) {
      recordText(body, standing.condition.text);
    } else if (standing.condition.absence) {
      body.appendChild(node("p", "empty", standing.condition.absence));
    }
    body.appendChild(node("p", "context", "\\u201c" + item.state + "\\u201d is the recorded state; it does not say " +
      "whether an agent is running right now."));
  }

  function remainingWork(body, standing) {
    if (standing.kind !== "attempt" || standing.checkpoint.kind !== "checkpoint") { return; }
    var remaining = standing.checkpoint.remaining_work;
    if (remaining.kind === "final-human-steps") {
      body.appendChild(node("h3", null, "Final human steps"));
      remaining.steps.forEach(function (step) { recordText(body, step.step_id + " \\u2014 " + step.description); });
      return;
    }
    body.appendChild(node("h3", null, "Recorded remaining work"));
    if (remaining.kind === "final") {
      body.appendChild(node("p", "empty", "The current brief records no further checkpoint after this one."));
      return;
    }
    body.appendChild(node("p", "context", "Recorded in the current brief; not a schedule or checklist."));
    recordText(body, remaining.text);
  }

  function decisionBatch(body, standing) {
    if (standing.kind !== "attempt" || !standing.decision_batch) { return; }
    var batch = standing.decision_batch;
    body.appendChild(node("h3", null, "Latest decision batch"));
    entryHead(body, batch.resolution ? "Resolved" : "Pending", batch.paused_at, "Decision batch paused");
    field(body, "Recorded by", (batch.actor_task_id || "unrecorded") + " on " + (batch.actor_host_id || "unrecorded"));
    recordText(body, batch.reason);
    batch.decisions.forEach(function (decision) {
      body.appendChild(node("h4", null, decision.decision_id));
      recordText(body, decision.question);
      decision.options.forEach(function (option) { recordText(body, "Option: " + option); });
      recordText(body, "Recommendation: " + decision.recommendation);
      recordText(body, "Unblocks: " + decision.unblocks);
      recordText(body, "Cost of deferring: " + decision.deferral_cost);
    });
    if (batch.resolution) {
      var resolved = batch.resolution;
      entryHead(body, "Recorded decisions", resolved.resolved_at, "Decision batch resolved");
      field(body, "Recorded by", (resolved.actor_task_id || "unrecorded") + " on " + (resolved.actor_host_id || "unrecorded"));
      resolved.resolutions.forEach(function (resolution) {
        var label;
        if (resolution.kind === "answer") { label = "answered"; }
        else if (resolution.kind === "defer") { label = "deferred"; }
        else { throw new Error("Unsupported decision resolution: " + resolution.kind); }
        body.appendChild(node("h4", null, resolution.decision_id + ": " + label));
        recordText(body, resolution.human_decision);
        if (resolution.kind === "defer") { recordText(body, "Reopen when: " + resolution.reopen_condition); }
      });
    }
  }

  function collapsibleSection(body, title, build) {
    var details = node("details", "section");
    details.appendChild(node("summary", null, title));
    var inner = node("div");
    details.appendChild(inner);
    var built = false;
    details.addEventListener("toggle", function () {
      if (details.open && !built) { build(inner); built = true; renderStamps(); }
    });
    body.appendChild(details);
  }

  function milestones(inner, standing) {
    inner.appendChild(node("p", "context", "Recorded checkpoint acceptances of the current attempt, newest first. " +
      "Acceptance is not integration: whether a change reached the target branch is not part of this record. " +
      "Acceptances recorded in the older transition-receipt/v1 format are not listed."));
    if (!standing.milestones.length) {
      inner.appendChild(node("p", "empty", "No checkpoint acceptance is recorded for the current attempt."));
    }
    standing.milestones.forEach(function (milestone) {
      var entry = node("div", "rev-entry");
      if (milestone.kind === "accepted") {
        var head = entryHead(entry, "Accepted", milestone.accepted_at, "Checkpoint acceptance receipt committed");
        head.appendChild(node("code", "inline", milestone.checkpoint_id));
        recordText(entry, milestone.evidence);
      } else {
        entryHead(entry, "Unreadable acceptance (history " + milestone.history_id + ")", milestone.committed_at,
          "Receipt committed");
        entry.appendChild(node("p", "empty", milestone.defect));
      }
      inner.appendChild(entry);
    });
  }

  function changeRow(list, className, sign, label, value) {
    var entry = node("li");
    entry.appendChild(node("span", className, sign + " " + label + ": "));
    entry.appendChild(document.createTextNode(value === null ? "(not in this schema)" : value));
    list.appendChild(entry);
  }

  function scopeChanges(inner, item) {
    inner.appendChild(node("p", "context", "Each accepted definition revision, newest first, with its recorded " +
      "reason and the fields that changed from the previous revision."));
    item.scope_revisions.slice().reverse().forEach(function (revision) {
      var entry = node("div", "rev-entry");
      var original = revision.changes.kind === "original";
      entryHead(entry, "Revision " + revision.revision + (original ? " (original scope)" : ""), revision.accepted_at,
        "Definition revision accepted");
      recordText(entry, revision.reason);
      if (!original) {
        var changes = revision.changes;
        var list = node("ul");
        changes.texts.forEach(function (value) {
          changeRow(list, "removed", "\\u2212", value.field + " was", value.before);
          changeRow(list, "added", "+", value.field + " now", value.after);
        });
        changes.lists.forEach(function (value) {
          value.added.forEach(function (entryText) { changeRow(list, "added", "+", value.field, entryText); });
          value.removed.forEach(function (entryText) { changeRow(list, "removed", "\\u2212", value.field, entryText); });
        });
        changes.obligations_added.forEach(function (value) { changeRow(list, "added", "+", "Obligation", value); });
        changes.obligations_removed.forEach(function (value) {
          changeRow(list, "removed", "\\u2212", "Obligation", value);
        });
        changes.obligations_changed.forEach(function (value) {
          changeRow(list, "removed", "\\u2212", "Obligation was", value.before);
          changeRow(list, "added", "+", "Obligation now", value.after);
        });
        if (!list.childNodes.length) { list.appendChild(node("li", "empty", "No field changed.")); }
        entry.appendChild(list);
      }
      inner.appendChild(entry);
    });
  }

  function fullScope(inner, item) {
    var scope = item.scope;
    function listSection(title, values) {
      inner.appendChild(node("h3", null, title));
      if (values === null) { inner.appendChild(node("p", "empty", "Not part of this definition schema.")); return; }
      if (!values.length) { inner.appendChild(node("p", "empty", "None recorded.")); return; }
      var list = node("ul");
      values.forEach(function (value) { list.appendChild(node("li", null, value)); });
      inner.appendChild(list);
    }
    inner.appendChild(node("p", "context", "The current accepted definition, revision " + scope.revision + "."));
    field(inner, "Objective", scope.objective);
    field(inner, "Reason", scope.hypothesis);
    listSection("Scope", scope.scope);
    listSection("Outside scope", scope.non_scope);
    listSection("Acceptance criteria", scope.acceptance_criteria);
    listSection("Obligations", scope.obligations);
    listSection("Evidence", scope.evidence);
    if (scope.checkout_policy !== null) { field(inner, "Checkout policy", scope.checkout_policy); }
    if (scope.route_facts !== null) {
      field(inner, "Size class", scope.route_facts.size_class);
      field(inner, "Architecture impact", scope.route_facts.architecture_impact);
      field(inner, "External effects", scope.route_facts.external_effects);
      field(inner, "Declares checkpoints", scope.route_facts.declares_checkpoints ? "yes" : "no");
    } else { field(inner, "Route classification", "required before route-dependent work"); }
  }

  function buildDetailBody(body, item) {
    whereItStands(body, item);
    remainingWork(body, item.standing);
    decisionBatch(body, item.standing);
    field(body, "Expected result", item.effect);
    field(body, "What this unlocks", item.unlock);
    body.appendChild(node("h3", null, "Dependencies"));
    if (item.dependencies.length) {
      var list = node("ul");
      item.dependencies.forEach(function (value) {
        var li = node("li");
        if (value.on_board) {
          li.appendChild(inPageLink(value.item_id, true, null));
        } else {
          li.appendChild(document.createTextNode(value.item_id +
            (value.unsatisfied ? " (unsatisfied; no longer live)" : " (no longer live)")));
        }
        li.appendChild(document.createTextNode(": " + value.reason));
        list.appendChild(li);
      });
      body.appendChild(list);
    } else {
      body.appendChild(node("p", "empty", "None recorded."));
    }
    if (item.intake_next_action || item.intake_notes) {
      body.appendChild(node("h3", null, "Original intake context"));
      body.appendChild(node("p", "context", "Recorded when this work was saved; original context, not the current plan."));
      if (item.intake_next_action) { field(body, "Next action at intake", item.intake_next_action); }
      if (item.intake_notes) { field(body, "Notes at intake", item.intake_notes); }
    }
    if (item.standing.kind === "attempt") {
      collapsibleSection(body, "Accepted milestones \\u00b7 " + item.standing.milestones.length, function (inner) {
        milestones(inner, item.standing);
      });
    }
    collapsibleSection(body, "Scope changes \\u00b7 " + item.scope_revisions.length + " revision" +
      (item.scope_revisions.length === 1 ? "" : "s"), function (inner) { scopeChanges(inner, item); });
    collapsibleSection(body, "Full accepted scope", function (inner) { fullScope(inner, item); });
    var fileLink = node("p");
    fileLink.appendChild(safeLink("items/" + encodeURIComponent(item.item_id) + ".md", "Open item Markdown view"));
    body.appendChild(fileLink);
  }

  function refListItem(ref) {
    var li = node("li");
    li.appendChild(inPageLink(ref.item_id, ref.on_board, "id"));
    if (ref.checkpoint_id) {
      li.appendChild(node("span", "checkpoint-tag", "checkpoint " + ref.checkpoint_id));
    }
    li.appendChild(node("span", "status-badge s-" + ref.status_key, ref.status_label));
    li.appendChild(node("p", null, ref.title));
    return li;
  }

  function buildStatusEntry(item) {
    var entry = node("article", "entry");
    entry.id = "item-" + item.item_id;
    var head = node("div", "entry-head");
    head.appendChild(safeLink("items/" + encodeURIComponent(item.item_id) + ".md", item.item_id, "id"));
    var side = node("span", "side");
    itemTags(side, item);
    side.appendChild(document.createTextNode(" \\u00b7 changed "));
    side.appendChild(stamp("stamp", item.updated_at, "Item record changed"));
    head.appendChild(side);
    entry.appendChild(head);
    entry.appendChild(node("p", "entry-title", item.title));

    if (item.preparation) {
      var prepLine = node("p", "now-line");
      prepLine.appendChild(node("strong", "s-in-progress", "being prepared"));
      prepLine.appendChild(document.createTextNode(" \\u00b7 " + item.preparation.task_id + " on " +
        item.preparation.host_id + ", lease expires "));
      prepLine.appendChild(stamp("stamp", item.preparation.expires_at, "Preparation lease expires"));
      entry.appendChild(prepLine);
    } else if (item.standing.kind === "attempt") {
      var nowLine = node("p", "now-line");
      var lead = item.state === "active" ? "Being worked on" : item.state === "review" ? "In review" : "";
      nowLine.appendChild(
        document.createTextNode(lead ? lead + " \\u00b7 " + item.standing.condition.label : item.standing.condition.label)
      );
      conditionTime(nowLine, item.standing.condition);
      if (item.standing.checkpoint.kind === "checkpoint") {
        nowLine.appendChild(document.createTextNode(" \\u00b7 " + item.standing.checkpoint.title));
      }
      if (item.standing.condition.text) {
        nowLine.appendChild(document.createTextNode(" \\u2014 " + firstLine(item.standing.condition.text)));
      }
      entry.appendChild(nowLine);
    }

    if (item.waits_for.length) {
      var waitsBox = node("div", "deps");
      waitsBox.appendChild(node("span", "label", "Waits for"));
      var waitsList = node("ul");
      item.waits_for.forEach(function (ref) { waitsList.appendChild(refListItem(ref)); });
      waitsBox.appendChild(waitsList);
      entry.appendChild(waitsBox);
    } else if (item.status_key === "on-hold" && item.hold) {
      var holdBox = node("div", "deps");
      var holdP = node("p", "reason-text");
      holdSentence(holdP, item.hold);
      holdBox.appendChild(holdP);
      entry.appendChild(holdBox);
    } else if (item.cannot_proceed) {
      var cannotBox = node("div", "deps");
      cannotBox.appendChild(node("p", "reason-text", item.cannot_proceed));
      entry.appendChild(cannotBox);
    }

    if (item.unlocks.length) {
      var unlocksDetails = node("details", "deps");
      var noun = item.unlocks.length === 1 ? "item" : "items";
      unlocksDetails.appendChild(node("summary", null, "Unlocks " + item.unlocks.length + " " + noun));
      var unlocksList = node("ul");
      item.unlocks.forEach(function (ref) { unlocksList.appendChild(refListItem(ref)); });
      unlocksDetails.appendChild(unlocksList);
      entry.appendChild(unlocksDetails);
    }

    var detail = node("details", "item-detail");
    var detailLabel = item.standing.kind === "attempt" && item.standing.decision_batch ?
      "Details (decision batch)" : "Details";
    detail.appendChild(node("summary", null, detailLabel));
    var detailBody = node("div", "body");
    detail.appendChild(detailBody);
    var built = false;
    detail.addEventListener("toggle", function () {
      if (detail.open && !built) { buildDetailBody(detailBody, item); built = true; renderStamps(); }
    });
    entry.appendChild(detail);

    entry.dataset.groups = JSON.stringify(itemGroups(item));
    entry.dataset.search = itemSearchText(item);
    return entry;
  }

  function renderTreeEntry(treeEntry, isRoot) {
    var item = itemsById[treeEntry.item_id];
    if (!item) { return node("div"); }
    if (treeEntry.kind === "pointer") {
      var ptr = node("div", "tree-pointer");
      var ptrLine = node("div", "tree-line");
      var left = node("span", "tree-left");
      left.appendChild(node("span", "tree-marker", "\\u21b3"));
      var idLink = node("a", "id", item.item_id);
      idLink.href = "#tree-" + item.item_id;
      idLink.addEventListener("click", function (event) {
        event.preventDefault();
        var el = document.getElementById("tree-" + item.item_id);
        if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); }
      });
      left.appendChild(idLink);
      left.appendChild(document.createTextNode("shown under "));
      var parentLink = node("a", null, treeEntry.shown_under);
      parentLink.href = "#tree-" + treeEntry.shown_under;
      left.appendChild(parentLink);
      ptrLine.appendChild(left);
      var ptrSide = node("span", "side");
      itemTags(ptrSide, item);
      ptrLine.appendChild(ptrSide);
      ptr.appendChild(ptrLine);
      treeRows.push({ element: ptr, groups: itemGroups(item), search: itemSearchText(item) });
      return ptr;
    }

    var hasChildren = treeEntry.children && treeEntry.children.length > 0;
    var container = hasChildren ? node("details", "tree-branch") : node("div", "tree-leaf");
    if (hasChildren) { container.open = true; }
    var headContainer = hasChildren ? node("summary") : node("div");
    headContainer.id = "tree-" + item.item_id;
    var line = node("div", "tree-line");
    var lineLeft = node("span", "tree-left");
    lineLeft.appendChild(node("span", "tree-marker", hasChildren ? "\\u25be" : "\\u00b7"));
    lineLeft.appendChild(inPageLink(item.item_id, true, "id"));
    if (isRoot || item.status_key !== "waiting-on-other-work") {
      lineLeft.appendChild(node("span", "status-badge s-" + item.status_key, item.status_label));
    }
    if (treeEntry.unlock_count > 0) {
      var pill = node("span", "unlock-pill");
      pill.appendChild(document.createTextNode("unlocks "));
      pill.appendChild(node("strong", null, String(treeEntry.unlock_count)));
      lineLeft.appendChild(pill);
    }
    line.appendChild(lineLeft);
    var side = node("span", "side");
    itemTags(side, item);
    line.appendChild(side);
    headContainer.appendChild(line);
    headContainer.appendChild(node("p", "tree-title", item.title));
    container.appendChild(headContainer);
    treeRows.push({ element: headContainer, groups: itemGroups(item), search: itemSearchText(item) });

    if (hasChildren) {
      var childrenBox = node("div", "tree-children");
      treeEntry.children.forEach(function (child) {
        childrenBox.appendChild(renderTreeEntry(child, false));
      });
      container.appendChild(childrenBox);
    }
    return container;
  }

  function renderTree() {
    var unlocksSection = node("section");
    unlocksSection.appendChild(node("h2", null, "What unlocks what"));
    unlocksSection.appendChild(node("p", "tree-intro",
      "Each item sits under the work it waits for, so a branch reads top to bottom in the order it can happen. " +
      "\\u201cUnlocks\\u201d counts everything further down the branch. A dependency already implied by a longer path is not repeated."));
    if (data.tree.roots.length) {
      data.tree.roots.forEach(function (root) {
        unlocksSection.appendChild(renderTreeEntry(root, true));
      });
    } else {
      unlocksSection.appendChild(node("p", "empty", "No live item currently waits on another live item."));
    }
    treeView.appendChild(unlocksSection);

    var flatSection = node("section");
    var flatHeading = node("h2", null, "Nothing waits on these");
    flatHeading.appendChild(node("span", "n", String(data.tree.independent.length)));
    flatSection.appendChild(flatHeading);
    if (data.tree.independent.length) {
      data.tree.independent.forEach(function (itemId) {
        var item = itemsById[itemId];
        if (!item) { return; }
        var row = node("div", "entry");
        row.id = "tree-" + item.item_id;
        var line = node("div", "tree-line");
        var left = node("span", "tree-left");
        left.appendChild(node("span", "tree-marker", "\\u00b7"));
        left.appendChild(inPageLink(item.item_id, true, "id"));
        left.appendChild(node("span", "status-badge s-" + item.status_key, item.status_label));
        line.appendChild(left);
        var side = node("span", "side");
        itemTags(side, item);
        line.appendChild(side);
        row.appendChild(line);
        row.appendChild(node("p", "tree-title", item.title));
        flatSection.appendChild(row);
        treeRows.push({ element: row, groups: itemGroups(item), search: itemSearchText(item) });
      });
    } else {
      flatSection.appendChild(node("p", "empty", "None."));
    }
    treeView.appendChild(flatSection);
  }

  function renderInitiatives() {
    var head = node("div", "initiatives-head");
    head.appendChild(node("h2", null, "Initiatives"));
    initiativesSection.appendChild(head);
    var totals = data.totals;
    initiativesSection.appendChild(node("p", "empty",
      totals.delivered + " delivered · " + totals.unfinished + " unfinished · " +
      totals.cancelled + " cancelled · " + totals.superseded + " superseded across current members and unassigned live work."));
    initiativesSection.appendChild(node("p", "empty",
      "Delivered records successful item completion. Goal success requires a dated human assessment."));
    if (!data.initiatives.length) {
      initiativesSection.appendChild(node("p", "empty", "No initiatives recorded."));
      return;
    }
    data.initiatives.forEach(function (init) {
      var details = node("details", "initiative-line");
      details.id = "initiative-" + init.initiative_id;
      var summary = node("summary");
      summary.appendChild(node("span", "init-name", init.title));
      var parts = [init.delivered + " of " + init.total + " delivered"];
      if (init.cancelled) { parts.push(init.cancelled + " cancelled"); }
      if (init.superseded) { parts.push(init.superseded + " superseded"); }
      var rem = init.remaining_by_status.length ?
        init.remaining_by_status.map(function (s) { return s.count + " " + s.label; }).join(" \\u00b7 ") :
        "none remaining";
      summary.appendChild(node("span", "init-stats", parts.join(" \\u00b7 ") + " \\u2014 " + rem));
      details.appendChild(summary);
      var body = node("div", "init-body");
      field(body, "Goal", init.goal);
      field(body, "Rationale", init.rationale);
      field(body, "Success signal", init.success_signal);
      field(body, "Goal assessment", init.goal_assessment);
      if (init.project_references.length) {
        var references = document.getElementById("initiative-references-" + init.initiative_id);
        body.appendChild(references.content.cloneNode(true));
      }
      if (init.remaining_items.length) {
        body.appendChild(node("p", null, "Remaining items:"));
        var ul = node("ul", "init-items");
        init.remaining_items.forEach(function (ref) { ul.appendChild(refListItem(ref)); });
        body.appendChild(ul);
      }
      var history = document.getElementById("initiative-history-" + init.initiative_id);
      body.appendChild(history.content.cloneNode(true));
      details.appendChild(body);
      initiativesSection.appendChild(details);
    });
  }

  var boardMeta = document.getElementById("board-meta");
  if (data.updated_at) {
    boardMeta.appendChild(document.createTextNode("Board updated "));
    boardMeta.appendChild(stamp("stamp", data.updated_at, "Newest live item record changed"));
  }
  window.setInterval(renderStamps, 60000);

  data.initiatives.forEach(function (init) {
    var option = node("option", null, init.title);
    option.value = init.initiative_id;
    initSelect.appendChild(option);
  });
  if (data.has_unassigned) {
    var unOpt = node("option", null, "No initiative");
    unOpt.value = "__unassigned__";
    initSelect.appendChild(unOpt);
  }
  if (data.has_off_roadmap) {
    var offOpt = node("option", null, "Off-roadmap");
    offOpt.value = "__off_roadmap__";
    initSelect.appendChild(offOpt);
  }

  data.groups.forEach(function (group) {
    var sec = node("section");
    var heading = node("h2", null, group);
    var countSpan = node("span", "n", "0");
    heading.appendChild(countSpan);
    sec.appendChild(heading);
    var entries = data.items.filter(function (item) { return item.group === group; }).map(buildStatusEntry);
    entries.forEach(function (el) { sec.appendChild(el); });
    statusView.appendChild(sec);
    statusSections.push({ group: group, element: sec, entries: entries, countSpan: countSpan });
  });

  renderTree();
  renderInitiatives();
  initiativesSection.appendChild(document.getElementById("off-roadmap-history"));
  document.getElementById("board-footer").appendChild(node("p", null, data.footer));

  function applyFilter() {
    var query = textInput.value.trim().toLowerCase();
    var selectedInit = initSelect.value;
    var filtering = Boolean(query || selectedInit);
    var shown = 0;
    summaryBar.textContent = "";
    statusSections.forEach(function (sec) {
      var visible = 0;
      sec.entries.forEach(function (el) {
        var groups = JSON.parse(el.dataset.groups);
        var match = (!selectedInit || groups.indexOf(selectedInit) !== -1) &&
          (!query || el.dataset.search.indexOf(query) !== -1);
        el.hidden = !match;
        if (match) { visible += 1; }
      });
      sec.countSpan.textContent = String(visible);
      sec.element.hidden = visible === 0;
      if (visible > 0) {
        var span = node("span");
        span.appendChild(node("strong", null, String(visible)));
        span.appendChild(document.createTextNode(" " + sec.group.toLowerCase()));
        summaryBar.appendChild(span);
      }
      shown += visible;
    });
    if (filtering || shown === 0) {
      var totalSpan = node("span", "count", shown + " of " + data.items.length + " live items");
      summaryBar.appendChild(totalSpan);
    }
    treeRows.forEach(function (row) {
      if (!filtering) {
        row.element.classList.remove("dimmed");
        return;
      }
      var match = (!selectedInit || row.groups.indexOf(selectedInit) !== -1) &&
        (!query || row.search.indexOf(query) !== -1);
      row.element.classList.toggle("dimmed", !match);
    });
  }

  btnStatus.addEventListener("click", function () { switchView("status"); });
  btnTree.addEventListener("click", function () { switchView("tree"); });
  textInput.addEventListener("input", applyFilter);
  initSelect.addEventListener("change", applyFilter);
  applyFilter();
  renderStamps();
  if (location.hash.startsWith("#item-")) jumpToItem(location.hash.slice(6));
}());
</script>
</body>
</html>
"""


def _render_board_html(board: query_models.BoardPortfolio, projection: roadmap.Projection) -> bytes:
    return (
        _BOARD_PAGE_HEAD.encode()
        + _board_page_data(board, projection)
        + b"</script>\n"
        + initiative_history.render(projection)
        + _BOARD_PAGE_TAIL.encode()
    )


@contextmanager
def _board_lock(view_root: Path) -> Generator[None]:
    """Hold the exclusive board lock; the kernel releases it when this process exits."""

    path = view_root / BOARD_LOCK
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    except OSError as error:
        raise ViewRefreshError(f"Board lock could not be opened: {path}") from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except OSError as error:
            raise ViewRefreshError(f"Board lock could not be acquired: {path}") from error
        yield
    finally:
        os.close(descriptor)


def _aggregate_view_bytes(snapshot: query_models.AggregateViewSnapshot) -> dict[str, bytes]:
    files = {
        BOARD_MARKDOWN: _render_board_markdown(snapshot.board, snapshot.roadmap),
        BOARD_HTML: _render_board_html(snapshot.board, snapshot.roadmap),
    }
    match snapshot:
        case query_models.BoardOnlySnapshot():
            return files
        case query_models.BoardAndMapSnapshot():
            live_status = {item_id: _status_label(status) for item_id, status in snapshot.roadmap.statuses.items()}
            files[MAP_HTML] = map_page.render(snapshot.map_facts, snapshot.roadmap, live_status)
            return files
        case _ as unreachable:
            assert_never(unreachable)


def _remove_retired_roadmap_views(view_root: Path) -> None:
    remove_replaceable_file(view_root / "roadmap.md")
    remove_replaceable_file(view_root / "roadmap.html")


def _write_board(
    view_root: Path, board_reader: ports.BoardReader, scope: hotspot_map.AggregateViewScope, now: datetime
) -> None:
    """Read and publish the selected aggregate views while the caller holds the lock."""

    if scope is hotspot_map.AggregateViewScope.BOARD_ONLY and not (view_root / MAP_HTML).exists():
        scope = hotspot_map.AggregateViewScope.BOARD_AND_MAP
    snapshot = board_reader.read_aggregate_snapshot(scope, now)
    for selector, content in _aggregate_view_bytes(snapshot).items():
        atomic_replace(view_root / selector, content)
    _remove_retired_roadmap_views(view_root)


@dataclass(frozen=True, slots=True)
class ViewInputs:
    facts: query_models.GeneratedViewFacts
    attempt_briefs: Mapping[AttemptId, bytes]


def refresh_facts(
    load: Callable[[], ViewInputs | ViewRefreshResult],
    work_root: Path,
    board_reader: ports.BoardReader,
    scope: hotspot_map.AggregateViewScope,
    now: datetime,
) -> ViewRefreshResult | UnavailableViewRefresh:
    """Read and write exact post-commit projection facts under one publication lock."""

    try:
        view_root = ensure_child_directory(work_root, "views")
        with _board_lock(view_root):
            selected = load()
            if isinstance(selected, ViewRefreshResult):
                return selected
            return _refresh_selected(selected, view_root, board_reader, scope, now)
    except (FileIOError, ViewRefreshError) as error:
        return UnavailableViewRefresh(
            ViewWarning(
                f"The SQLite transition succeeded, but generated views need repair: {error}",
                "Run 'pinboard views rebuild'.",
            )
        )


def _refresh_selected(
    selected: ViewInputs,
    view_root: Path,
    board_reader: ports.BoardReader,
    scope: hotspot_map.AggregateViewScope,
    now: datetime,
) -> ViewRefreshResult:
    revision = selected.facts.project_revision
    try:
        damaged = _write_facts(selected, view_root)
        _write_board(view_root, board_reader, scope, now)
    except (FileIOError, ports.WorkStoreError) as error:
        return ViewRefreshResult(
            revision,
            ViewWarning(
                f"The SQLite transition succeeded, but generated views need repair: {error}",
                "Run 'pinboard views rebuild'.",
            ),
        )
    if damaged:
        return ViewRefreshResult(
            revision,
            ViewWarning(
                "The SQLite transition succeeded, but an item view was not refreshed: "
                f"{_damaged_view_message(damaged)}",
                damaged_receipt_recovery(damaged[0]),
            ),
        )
    return ViewRefreshResult(revision, None)


def _write_facts(inputs: ViewInputs, view_root: Path) -> tuple[query_models.DamagedTransitionReceipt, ...]:
    """Write every derivable view and return consumed receipts that left an item view underivable."""

    damaged: list[query_models.DamagedTransitionReceipt] = []
    facts = inputs.facts
    attempt_briefs = inputs.attempt_briefs
    if facts.items:
        item_root = ensure_child_directory(view_root, "items")
        for selected in facts.items:
            item = selected.work_item
            if isinstance(selected.pause_reason, query_models.DamagedTransitionReceipt):
                damaged.append(selected.pause_reason)
                continue
            atomic_replace(
                item_root / f"{item.item_id}.md",
                _render_item(
                    item,
                    selected.dependencies,
                    selected.overview,
                    selected.definition,
                    selected.review_history,
                    selected.pause_reason,
                    selected.decision_batch,
                    selected.released_holds,
                    selected.design_note,
                ),
            )
    if facts.attempts:
        attempt_root = ensure_child_directory(view_root, "attempts")
        for selected in facts.attempts:
            attempt = selected.attempt
            atomic_replace(
                attempt_root / f"{attempt.attempt_id}.md",
                _render_attempt(attempt, selected.item_state, attempt_briefs, selected.hold, selected.amendments),
            )
    if facts.receipts:
        history_root = ensure_child_directory(view_root, "history")
        recorded = {value.history_id: value for value in facts.amendments}
        for selected_history in facts.receipts:
            receipt = selected_history.receipt
            atomic_replace(
                history_root / f"{receipt.history_id}.md",
                _render_history(receipt, recorded.get(receipt.history_id), selected_history.released_holds),
            )
    return tuple(damaged)


def rebuild_facts[
    Failure: ViewRefreshResult | work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure
](
    load: Callable[[], ViewInputs | Failure],
    work_root: Path,
    board_reader: ports.BoardReader,
    now: datetime,
) -> ViewRefreshResult | UnavailableViewRefresh | Failure:
    """Read and reconcile all views under the same lock as scoped publication."""

    try:
        view_root = ensure_child_directory(work_root, "views")
        with _board_lock(view_root):
            selected = load()
            if not isinstance(selected, ViewInputs):
                return selected
            try:
                damaged = _write_facts(selected, view_root)
                _write_board(view_root, board_reader, hotspot_map.AggregateViewScope.BOARD_AND_MAP, now)
            except (FileIOError, ports.WorkStoreError) as error:
                return ViewRefreshResult(selected.facts.project_revision, _rebuild_failure(error))
    except (FileIOError, ViewRefreshError) as error:
        return UnavailableViewRefresh(_rebuild_failure(error))
    if damaged:
        return ViewRefreshResult(
            selected.facts.project_revision,
            ViewWarning(
                f"Generated views could not be rebuilt: {_damaged_view_message(damaged)}",
                damaged_receipt_recovery(damaged[0]),
            ),
        )
    return ViewRefreshResult(selected.facts.project_revision, None)


def _rebuild_failure(error: FileIOError | ViewRefreshError | ports.WorkStoreError) -> ViewWarning:
    return ViewWarning(
        f"Generated views could not be rebuilt: {error}",
        "Resolve the filesystem problem and run 'pinboard views rebuild' again.",
    )


@dataclass(frozen=True, slots=True)
class ExpectedViews:
    """Canonical bytes for every derivable view and the consumed receipts that prevented the rest."""

    views: Mapping[str, bytes]
    damaged: tuple[query_models.DamagedTransitionReceipt, ...]


def derive_expected_view_bytes(
    state: stored_state.StoredWorkState,
    attempt_briefs: Mapping[AttemptId, bytes],
    board_history: query_models.BoardHistoryFacts,
    *,
    now: datetime,
) -> ExpectedViews:
    """Return every generated selector and its canonical bytes for one SQLite snapshot and its decoded board facts."""

    view_inputs = _project_view_inputs(state, board_history, now)
    receipts_by_id = {receipt.history_id: receipt for receipt in state.transition_receipts}
    receipts_by_revision = {receipt.project_revision: receipt for receipt in state.transition_receipts}
    released_by_item: dict[WorkItemId, list[query_models.ItemReleasedHoldView]] = {}
    released_by_history: dict[HistoryId, list[stored_state.StoredReleasedHold]] = {}
    for released in state.lifecycle.released_holds:
        released_by_history.setdefault(released.history_id, []).append(released)
        trigger = receipts_by_id[released.history_id]
        released_by_item.setdefault(released.item_id, []).append(
            query_models.ItemReleasedHoldView(
                released.history_id,
                trigger.project_revision,
                trigger.action_id,
                trigger.committed_at,
                released.previous_state,
                released.previous_subject_revision,
                released.unblocker,
            )
        )
    batches = decision_batches.batches_from_state(state)
    batches_by_item = {
        attempt.item_id: batches.get(attempt.attempt_id)
        for attempt in state.lifecycle.attempts
        if attempt.state != work_models.AttemptState.DONE
    }
    pause_reasons: dict[WorkItemId, query_models.RecordedPauseReason] = {}
    for attempt in state.lifecycle.attempts:
        if attempt.state != work_models.AttemptState.DONE:
            latest = receipts_by_revision.get(attempt.subject_revision)
            pause_reasons[attempt.item_id] = (
                None
                if latest is None
                else decode_recorded_pause_reason(
                    attempt.attempt_id,
                    attempt.state,
                    latest.history_id,
                    latest.committed_at,
                    latest.action_kind,
                    latest.outcome_schema,
                    bytes(latest.outcome_payload),
                )
            )
    artifacts = {value.artifact_ref_id: value for value in state.artifact_references}
    notes: dict[WorkItemId, design_notes.DesignNoteMetadata] = {}
    for link in state.design_notes:
        reference = artifacts.get(link.artifact_ref_id)
        if reference is not None and design_notes.reference_matches(link, reference):
            notes[link.item_id] = design_notes.metadata(link, reference)
    expected_views: dict[str, bytes] = {}
    damaged: list[query_models.DamagedTransitionReceipt] = []
    for item in state.lifecycle.work_items:
        pause_reason = pause_reasons.get(item.item_id)
        if isinstance(pause_reason, query_models.DamagedTransitionReceipt):
            damaged.append(pause_reason)
            continue
        expected_views[f"items/{item.item_id}.md"] = _render_item(
            item,
            view_inputs.dependencies[item.item_id],
            view_inputs.overview_items.get(str(item.item_id)),
            view_inputs.definitions[item.item_id],
            tuple(receipt for receipt in state.transition_receipts if receipt.subject_id == item.item_id),
            pause_reason,
            batches_by_item.get(item.item_id),
            tuple(released_by_item.get(item.item_id, ())),
            notes.get(item.item_id),
        )
    expected_views.update(
        (
            f"attempts/{attempt.attempt_id}.md",
            _render_attempt(
                attempt,
                next(item.state for item in state.lifecycle.work_items if item.item_id == attempt.item_id),
                attempt_briefs,
                overview.hold
                if attempt.state in {work_models.AttemptState.PAUSED, work_models.AttemptState.BLOCKED}
                and (overview := view_inputs.overview_items.get(str(attempt.item_id))) is not None
                else None,
                tuple(value for value in state.lifecycle.amendments if value.attempt_id == attempt.attempt_id),
            ),
        )
        for attempt in state.lifecycle.attempts
    )
    recorded = {value.history_id: value for value in state.lifecycle.amendments}
    expected_views.update(
        (
            f"history/{receipt.history_id}.md",
            _render_history(
                receipt, recorded.get(receipt.history_id), tuple(released_by_history.get(receipt.history_id, ()))
            ),
        )
        for receipt in state.transition_receipts
    )
    expected_views.update(
        _aggregate_view_bytes(
            query_models.BoardAndMapSnapshot(
                view_inputs.board, roadmap.from_state(state, now), hotspot_map.from_state(state)
            )
        )
    )
    return ExpectedViews(MappingProxyType(expected_views), tuple(damaged))
