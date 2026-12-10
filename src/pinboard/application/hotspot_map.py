"""Project the delivered/live dependency graph and relative effort from ledger metadata."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from heapq import heapify, heappop, heappush
from typing import assert_never

import msgspec

from pinboard.application import pr_reviews, roadmap, stored_state
from pinboard.domain import authority_models, decision_models, history, initiatives, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId


class AggregateViewScope(Enum):
    BOARD_ONLY = "board-only"
    BOARD_AND_MAP = "board-and-map"


def aggregate_scope_for_action(action: decision_models.ActionKind) -> AggregateViewScope:

    match action:
        case (
            decision_models.ActionKind.ACCEPT_CHECKPOINT
            | decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.ACTIVATE
            | decision_models.ActionKind.BLOCK
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.CANCEL
            | decision_models.ActionKind.CLOSE
            | decision_models.ActionKind.CLOSE_PR_REVIEW
            | decision_models.ActionKind.COMPLETE
            | decision_models.ActionKind.CONSOLIDATE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.MERGE_PROPOSAL
            | decision_models.ActionKind.PAUSE
            | decision_models.ActionKind.REBIND_ATTEMPT
            | decision_models.ActionKind.RECORD_AMENDMENT
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REFRESH_BASE
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.RESUME
            | decision_models.ActionKind.RETURN_FOR_CORRECTION
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVISE_ITEM
            | decision_models.ActionKind.START_PR_REVIEW
            | decision_models.ActionKind.SUBMIT_REVIEW
        ):
            return AggregateViewScope.BOARD_AND_MAP
        case (
            decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.DISPATCH
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.REPORT_BLOCKER
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.REVIEW_PR_BRIEF
        ):
            return AggregateViewScope.BOARD_ONLY
        case _ as unreachable:
            assert_never(unreachable)


def aggregate_scope_for_initiative_change(
    change: initiatives.Change | initiatives.DispositionChange,
) -> AggregateViewScope:
    match change:
        case (
            initiatives.Create()
            | initiatives.Revise()
            | initiatives.AddMember()
            | initiatives.RemoveMember()
            | initiatives.MarkOffRoadmap()
            | initiatives.ClearOffRoadmap()
        ):
            return AggregateViewScope.BOARD_AND_MAP
        case initiatives.RecordDecision() | initiatives.Assess():
            return AggregateViewScope.BOARD_ONLY
        case _ as unreachable:
            assert_never(unreachable)


def aggregate_scope_for_preparation_authority(
    operation: authority_models.PreparationAuthorityOperation,
) -> AggregateViewScope:
    match operation:
        case (
            authority_models.AcquireInitialPreparationAuthority()
            | authority_models.TransferPreparationAuthority()
            | authority_models.ReleasePreparationAuthority()
            | authority_models.RevokePreparationAuthority()
        ):
            return AggregateViewScope.BOARD_AND_MAP
        case authority_models.RenewPreparationAuthority():
            return AggregateViewScope.BOARD_ONLY
        case _ as unreachable:
            assert_never(unreachable)


def aggregate_scope_for_attempt_authority(
    operation: authority_models.AttemptAuthorityOperation,
) -> AggregateViewScope:
    match operation:
        case (
            authority_models.AcquireInitialAttemptAuthority()
            | authority_models.TransferAttemptAuthority()
            | authority_models.ReleaseAttemptAuthority()
            | authority_models.RenewAttemptAuthority()
            | authority_models.RevokeAttemptAuthority()
        ):
            return AggregateViewScope.BOARD_ONLY
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class RecordedEffort:
    attempts: int
    lease_generations: int
    checkpoints: int
    artifacts: int
    artifact_bytes: int


@dataclass(frozen=True, slots=True)
class Delivery:
    committed_at: datetime | None


class DeliveryReceiptDecodeError(ValueError):
    """A selected receipt cannot supply typed delivery facts to validation."""


@dataclass(frozen=True, slots=True)
class Item:
    item_id: WorkItemId
    title: str
    delivery: Delivery | None
    definition_revisions: int
    recorded: RecordedEffort


type Dependency = tuple[WorkItemId, WorkItemId]


@dataclass(frozen=True, slots=True)
class Facts:
    items: tuple[Item, ...]
    dependencies: tuple[Dependency, ...]


def includes(state: stored_state.StoredWorkItemState) -> bool:
    return state == stored_state.StoredWorkItemState.DONE or roadmap.is_unfinished(state)


MAX_DELIVERY_AREA = 64


@dataclass(frozen=True, slots=True)
class LensSize:
    share: float
    area: float
    landmark: bool


@dataclass(frozen=True, slots=True)
class ItemSize:
    effort: LensSize
    documents: LensSize
    iterations: LensSize
    uniform: LensSize


def _lens_sizes(weights: Mapping[WorkItemId, int]) -> dict[WorkItemId, LensSize]:
    ranked = sorted((key for key, weight in weights.items() if weight), key=lambda key: (-weights[key], key))
    total = sum(weights.values())
    peak = weights[ranked[0]] if ranked else 0
    landmarks: set[WorkItemId] = set()
    cumulative = 0
    for key in ranked:
        landmarks.add(key)
        cumulative += weights[key]
        if 2 * cumulative >= total:
            break
    return {
        key: LensSize(weight / total, max(1.0, MAX_DELIVERY_AREA * weight / peak), key in landmarks)
        if weight
        else LensSize(0.0, 1.0, False)
        for key, weight in weights.items()
    }


def recorded_sizes(items: tuple[Item, ...]) -> dict[WorkItemId, ItemSize]:
    """Allocate delivered effort by recorded shares, including deliveries without a dated receipt."""

    measured = {
        value.item_id: value.recorded for value in items if value.delivery is not None and value.recorded.attempts
    }
    counts = sum(value.artifacts for value in measured.values())
    document_bytes = sum(value.artifact_bytes for value in measured.values())
    generations = sum(value.lease_generations for value in measured.values())

    # Scale each metric to the same denominator. An absent metric contributes zero.
    # Integer weights keep ordering and the half-share cutoff exact until display.
    count_weight = document_bytes or 1
    bytes_weight = counts or 1
    document_weight = generations or 1
    iteration_weight = count_weight * bytes_weight
    effort: dict[WorkItemId, int] = {}
    documents: dict[WorkItemId, int] = {}
    iterations: dict[WorkItemId, int] = {}
    for item in items:
        key = item.item_id
        if (recorded := measured.get(key)) is None:
            effort[key] = documents[key] = iterations[key] = 0
            continue
        documents[key] = recorded.artifacts * count_weight + recorded.artifact_bytes * bytes_weight
        iterations[key] = recorded.lease_generations
        effort[key] = documents[key] * document_weight + iterations[key] * iteration_weight

    effort_sizes = _lens_sizes(effort)
    document_sizes = _lens_sizes(documents)
    iteration_sizes = _lens_sizes(iterations)
    uniform = LensSize(0.0, 1.0, False)
    return {
        key: ItemSize(effort_sizes[key], document_sizes[key], iteration_sizes[key], uniform) for key in effort_sizes
    }


def _reachable(start: WorkItemId, prerequisites: Mapping[WorkItemId, Sequence[WorkItemId]]) -> set[WorkItemId]:
    seen: set[WorkItemId] = set()
    pending = list(prerequisites.get(start, ()))
    while pending:
        target = pending.pop()
        if target not in seen:
            seen.add(target)
            pending.extend(prerequisites.get(target, ()))
    return seen


def reduced_dependencies(facts: Facts) -> tuple[Dependency, ...]:
    """Remove edges with an alternate path among displayed items."""

    selected: dict[WorkItemId, list[WorkItemId]] = {value.item_id: [] for value in facts.items}
    for child, parent in facts.dependencies:
        selected[child].append(parent)

    # Remove one edge at a time so even a graph with a cycle keeps the same reachability.
    for child, parents in selected.items():
        for parent in tuple(parents) if len(parents) > 1 else ():
            position = parents.index(parent)
            parents.pop(position)
            if parent not in _reachable(child, selected):
                parents.insert(position, parent)
    return tuple((child, parent) for child, parents in selected.items() for parent in parents)


def _topological_columns(
    ordered: tuple[WorkItemId, ...], dependencies: tuple[Dependency, ...], *, spread_deliveries: bool
) -> dict[WorkItemId, int]:
    """Keep prerequisites left of dependents, using the supplied order among available items."""

    rank = {key: position for position, key in enumerate(ordered)}
    children: dict[WorkItemId, list[WorkItemId]] = defaultdict(list)
    remaining = dict.fromkeys(ordered, 0)
    for child, parent in dependencies:
        if child in rank and parent in rank:
            children[parent].append(child)
            remaining[child] += 1
    ready = [position for key, position in rank.items() if not remaining[key]]
    heapify(ready)
    columns: dict[WorkItemId, int] = {}
    earliest = dict.fromkeys(ordered, 0)
    frontier = 0
    for position in range(len(ordered)):
        # A cycle has no topological order. Keep every item visible; the board explains the blockage.
        key = ordered[heappop(ready)] if ready else next(key for key in ordered if key not in columns)
        column = earliest[key]
        if spread_deliveries:
            column = max(column, frontier, position // 8)
            frontier = column
        columns[key] = column
        for child in children[key]:
            if child not in columns:
                earliest[child] = max(earliest[child], column + 1)
                remaining[child] -= 1
                if remaining[child] == 0:
                    heappush(ready, rank[child])
    return columns


@dataclass(frozen=True, slots=True)
class DeliveryPeriod:
    month: str | None
    column: int


@dataclass(frozen=True, slots=True)
class Topology:
    columns: dict[WorkItemId, int]
    delivered_columns: int
    delivery_periods: tuple[DeliveryPeriod, ...]


def topology(items: tuple[Item, ...], dependencies: tuple[Dependency, ...]) -> Topology:
    """Group deliveries by receipt month and preserve chronology across dependency edges."""

    live: list[WorkItemId] = []
    undated: list[WorkItemId] = []
    dated: dict[str, list[tuple[datetime, WorkItemId]]] = defaultdict(list)
    for value in items:
        if value.delivery is None:
            live.append(value.item_id)
        elif (committed_at := value.delivery.committed_at) is None:
            undated.append(value.item_id)
        else:
            month = committed_at.astimezone(UTC).date().isoformat()[:7]
            dated[month].append((committed_at, value.item_id))

    columns = {key: column for column, key in enumerate(sorted(undated))}
    periods = [DeliveryPeriod(None, 0)] if undated else []
    offset = len(undated)
    for month, deliveries in sorted(dated.items()):
        periods.append(DeliveryPeriod(month, offset))
        ordered = tuple(key for _, key in sorted(deliveries))
        within_month = _topological_columns(ordered, dependencies, spread_deliveries=True)
        columns.update((key, offset + column) for key, column in within_month.items())
        offset += max(within_month.values()) + 1
    later = _topological_columns(tuple(sorted(live)), dependencies, spread_deliveries=False)
    columns.update((key, offset + column) for key, column in later.items())
    return Topology(columns, offset, tuple(periods))


def _delivery_item(
    receipt: stored_state.StoredTransitionReceipt,
    delivered: set[WorkItemId],
    attempt_items: Mapping[AttemptId, WorkItemId],
) -> WorkItemId | None:
    if receipt.action_kind == decision_models.ActionKind.COMPLETE:
        item_id = attempt_items.get(AttemptId(receipt.subject_id))
        if item_id is None:
            return None
        match receipt.outcome_schema:
            case "completion-acceptance/v2":
                msgspec.json.decode(receipt.outcome_payload, type=history.CompletionAcceptanceOutcome)
                return item_id
            case "transition-receipt/v1":
                # Released native completion used the general transition outcome.
                outcome = msgspec.json.decode(receipt.outcome_payload, type=history.TransitionReceiptOutcome)
                return item_id if outcome.outcome == "complete" else None
            case _:
                return None

    item_id = WorkItemId(receipt.subject_id)
    if item_id not in delivered:
        return None
    if receipt.action_kind == decision_models.ActionKind.CLOSE and receipt.outcome_schema == "transition-receipt/v1":
        outcome = msgspec.json.decode(receipt.outcome_payload, type=history.TransitionReceiptOutcome)
        return item_id if outcome.outcome == "done" else None
    if receipt.action_kind == decision_models.ActionKind.CLOSE_PR_REVIEW and (
        receipt.input_schema == "pinboard-pr-review-close/v1"
    ):
        decision = msgspec.json.decode(receipt.input_payload, type=pr_reviews.ReviewClose)
        return item_id if decision.outcome == "accepted" and decision.item_id == item_id else None
    return None


def _current_deliveries(
    state: stored_state.StoredWorkState,
    delivered: set[WorkItemId],
    attempt_items: Mapping[AttemptId, WorkItemId],
) -> dict[WorkItemId, Delivery]:
    delivered_attempts = {key: item_id for key, item_id in attempt_items.items() if item_id in delivered}
    latest: dict[WorkItemId, stored_state.StoredTransitionReceipt] = {}
    for receipt in state.transition_receipts:
        try:
            item_id = _delivery_item(receipt, delivered, delivered_attempts)
        except msgspec.DecodeError as error:
            raise DeliveryReceiptDecodeError(f"Delivery receipt {receipt.history_id}: {error}") from error
        if item_id is not None and (
            (previous := latest.get(item_id)) is None or receipt.project_revision > previous.project_revision
        ):
            latest[item_id] = receipt
    return {key: Delivery(latest[key].committed_at if key in latest else None) for key in delivered}


def _recorded_effort_from_state(
    state: stored_state.StoredWorkState,
    selected: set[WorkItemId],
    delivered: set[WorkItemId],
    attempt_items: Mapping[AttemptId, WorkItemId],
) -> dict[WorkItemId, RecordedEffort]:
    attempts: dict[WorkItemId, int] = defaultdict(int)
    leases: dict[WorkItemId, int] = defaultdict(int)
    checkpoints: dict[WorkItemId, int] = defaultdict(int)
    briefs: dict[ArtifactRefId, set[WorkItemId]] = defaultdict(set)
    for attempt in state.lifecycle.attempts:
        if attempt.attempt_id in attempt_items:
            attempts[attempt.item_id] += 1
            briefs[attempt.brief_artifact_ref_id].add(attempt.item_id)
    for generation in state.authority.attempt_generations:
        if (item_id := attempt_items.get(generation.attempt_id)) is not None and item_id in delivered:
            leases[item_id] += 1
    for checkpoint in state.lifecycle.checkpoint_acceptances:
        if checkpoint.item_id in selected:
            checkpoints[checkpoint.item_id] += 1
    artifacts: dict[WorkItemId, list[stored_state.ArtifactReference]] = defaultdict(list)
    for reference in state.artifact_references:
        owners = {attempt_items[owner.attempt_id] for owner in reference.owners if owner.attempt_id in attempt_items}
        for item_id in owners | briefs.get(reference.artifact_ref_id, set()):
            artifacts[item_id].append(reference)
    return {
        key: RecordedEffort(
            attempts[key],
            leases[key],
            checkpoints[key],
            len(artifacts[key]),
            sum(reference.size_bytes for reference in artifacts[key]),
        )
        for key in selected
    }


def from_state(state: stored_state.StoredWorkState) -> Facts:
    """Select map input from the loaded snapshot. A damaged selected receipt raises DeliveryReceiptDecodeError."""

    selected = {value.item_id for value in state.lifecycle.work_items if includes(value.state)}
    delivered = {
        value.item_id for value in state.lifecycle.work_items if value.state == stored_state.StoredWorkItemState.DONE
    }
    attempt_items = {
        attempt.attempt_id: attempt.item_id for attempt in state.lifecycle.attempts if attempt.item_id in selected
    }
    deliveries = _current_deliveries(state, delivered, attempt_items)
    definitions: dict[WorkItemId, stored_state.ItemDefinitionRevision] = {}
    for revision in state.lifecycle.definition_revisions:
        if revision.item_id in selected and (
            (current := definitions.get(revision.item_id)) is None or revision.revision > current.revision
        ):
            definitions[revision.item_id] = revision
    recorded = _recorded_effort_from_state(state, selected, delivered, attempt_items)
    return Facts(
        tuple(
            Item(key, definitions[key].definition.title, deliveries.get(key), definitions[key].revision, recorded[key])
            for key in sorted(selected)
        ),
        tuple(
            sorted(
                (value.item_id, parent)
                for value in state.lifecycle.dependencies
                if value.item_id in selected and (parent := work_models.dependency_item(value.target)) in selected
            )
        ),
    )
