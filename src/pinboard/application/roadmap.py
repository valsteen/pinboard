"""Derive one global dependency layout and unique delivery totals from selected ledger facts."""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import assert_never

from pinboard.application import stored_state, unblockers
from pinboard.domain import authority_models, initiatives, work_models
from pinboard.domain.identifiers import WorkItemId


@dataclass(frozen=True, slots=True)
class Item:
    item_id: WorkItemId
    title: str
    state: stored_state.StoredWorkItemState
    dependencies: tuple[work_models.Dependency, ...]
    queue_position: int | None
    started: bool
    preparing: bool
    unblocker: work_models.Unblocker | None
    unresolved_replacement: WorkItemId | None


def is_preparing(
    state: stored_state.StoredWorkItemState,
    lease_status: authority_models.PreparationLeaseStatus | None,
    expires_at: datetime | None,
    now: datetime,
) -> bool:
    """True when an intake or ready item holds an active non-expired preparation lease at ``now``."""

    return (
        state in {stored_state.StoredWorkItemState.INTAKE, stored_state.StoredWorkItemState.READY}
        and lease_status == authority_models.PreparationLeaseStatus.ACTIVE
        and expires_at is not None
        and expires_at > now
    )


@dataclass(frozen=True, slots=True)
class Facts:
    project_revision: int
    initiatives: tuple[initiatives.Initiative, ...]
    items: tuple[Item, ...]
    accepted_checkpoints: frozenset[work_models.CheckpointDependency]
    off_roadmap_episodes: tuple[initiatives.OffRoadmapEpisode, ...]


@dataclass(frozen=True, slots=True)
class Wave:
    number: int


@dataclass(frozen=True, slots=True)
class Blocked:
    path: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class Unknown:
    condition: str


type Placement = Wave | Blocked | Unknown


@dataclass(frozen=True, slots=True)
class Counts:
    delivered: int
    cancelled: int
    superseded: int
    unfinished: int


@dataclass(frozen=True, slots=True)
class Projection:
    facts: Facts
    placements: Mapping[WorkItemId, Placement]
    current_members: frozenset[WorkItemId]
    unassigned: tuple[WorkItemId, ...]
    off_roadmap: tuple[WorkItemId, ...]
    external_prerequisites: tuple[WorkItemId, ...]
    totals: Counts
    dependency_conditions: Mapping[WorkItemId, tuple[unblockers.DependencyCondition, ...]]
    holds: Mapping[WorkItemId, unblockers.HoldDescription]
    """The shared hold sentence of each held item; dependency waves never describe what holds the work."""


def is_unfinished(state: stored_state.StoredWorkItemState) -> bool:
    match state:
        case (
            stored_state.StoredWorkItemState.DONE
            | stored_state.StoredWorkItemState.DROPPED
            | stored_state.StoredWorkItemState.SUPERSEDED
        ):
            return False
        case (
            stored_state.StoredWorkItemState.INTAKE
            | stored_state.StoredWorkItemState.READY
            | stored_state.StoredWorkItemState.ACTIVE
            | stored_state.StoredWorkItemState.PAUSED
            | stored_state.StoredWorkItemState.BLOCKED
            | stored_state.StoredWorkItemState.REVIEW
        ):
            return True
        case _ as unreachable:
            assert_never(unreachable)


def counts(items: tuple[Item, ...]) -> Counts:
    return Counts(
        sum(item.state == stored_state.StoredWorkItemState.DONE for item in items),
        sum(item.state == stored_state.StoredWorkItemState.DROPPED for item in items),
        sum(item.state == stored_state.StoredWorkItemState.SUPERSEDED for item in items),
        sum(is_unfinished(item.state) for item in items),
    )


def project(facts: Facts) -> Projection:  # noqa: C901, PLR0912 - one global graph classification and topological layout
    by_id = {item.item_id: item for item in facts.items}
    members = frozenset(
        member.item_id
        for initiative in facts.initiatives
        for member in initiative.memberships
        if member.removed is None
    )
    off_roadmap = tuple(episode.item_id for episode in facts.off_roadmap_episodes if episode.closed is None)
    off_roadmap_set = frozenset(off_roadmap)
    unassigned = tuple(
        item.item_id
        for item in facts.items
        if item.queue_position is not None and item.item_id not in members and item.item_id not in off_roadmap_set
    )
    included = members | frozenset(unassigned)
    unfinished = {
        item.item_id: item for item in facts.items if is_unfinished(item.state) and item.item_id not in off_roadmap_set
    }
    conditions = {
        item.item_id: tuple(
            unblockers.DependencyCondition(
                target,
                work_models.dependency_fate(
                    target,
                    work_models.PrerequisiteOutcome.LIVE
                    if (producer := by_id.get(work_models.dependency_item(target))) is None
                    else stored_state.prerequisite_outcome(producer.state),
                    facts.accepted_checkpoints,
                ),
            )
            for target in item.dependencies
        )
        for item in facts.items
    }
    remaining_dependencies = {
        item_id: tuple(
            work_models.dependency_item(condition.target)
            for condition in conditions[item_id]
            if not condition.fate.satisfied
        )
        for item_id in unfinished
    }
    dependents: dict[WorkItemId, list[WorkItemId]] = {item_id: [] for item_id in by_id}
    invalid: dict[WorkItemId, Blocked | Unknown] = {}
    for item in unfinished.values():
        for prerequisite in remaining_dependencies[item.item_id]:
            dependency = by_id.get(prerequisite)
            if dependency is None:
                invalid[item.item_id] = Unknown(f"Missing prerequisite '{prerequisite}' for '{item.item_id}'.")
            else:
                dependents[prerequisite].append(item.item_id)
                if dependency.state == stored_state.StoredWorkItemState.DROPPED:
                    invalid[item.item_id] = Blocked((item.item_id, prerequisite))
    blocked = deque(invalid)
    while blocked:
        item_id = blocked.popleft()
        placement = invalid[item_id]
        for dependent in dependents[item_id]:
            if dependent in invalid:
                continue
            match placement:
                case Blocked(path=path):
                    invalid[dependent] = Blocked((dependent, *path))
                case Unknown(condition=condition):
                    invalid[dependent] = Unknown(condition)
                case _ as unreachable:
                    assert_never(unreachable)
            blocked.append(dependent)
    placements: dict[WorkItemId, Placement] = dict(invalid)
    remaining = {item_id: item for item_id, item in unfinished.items() if item_id not in placements}
    indegree = {
        item_id: sum(dependency in remaining for dependency in remaining_dependencies[item_id]) for item_id in remaining
    }
    ready = deque(item_id for item_id, degree in indegree.items() if degree == 0)
    while ready:
        item_id = ready.popleft()
        levels = [
            placement.number
            for dependency in remaining_dependencies[item_id]
            if isinstance(placement := placements.get(dependency), Wave)
        ]
        placements[item_id] = Wave(1 + max(levels, default=0))
        for dependent in dependents[item_id]:
            if dependent in indegree:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    ready.append(dependent)
    for item_id in remaining:
        if item_id not in placements:
            placements[item_id] = Unknown(
                f"Cyclic or invalid dependency graph reaches '{item_id}' through {', '.join(remaining_dependencies[item_id])}."
            )
    prerequisite_ids = frozenset(
        work_models.dependency_item(dependency) for item in unfinished.values() for dependency in item.dependencies
    )
    external_prerequisites = tuple(
        item.item_id for item in facts.items if item.item_id in prerequisite_ids and item.item_id not in included
    )
    holds = {
        item.item_id: unblockers.describe_hold(
            unblockers.HoldFacts(item.started, item.unblocker, conditions[item.item_id], item.unresolved_replacement)
        )
        for item in facts.items
        if item.unblocker is not None
    }
    return Projection(
        facts,
        MappingProxyType(placements),
        members,
        unassigned,
        off_roadmap,
        external_prerequisites,
        counts(tuple(item for item in facts.items if item.item_id in included)),
        MappingProxyType(conditions),
        MappingProxyType(holds),
    )


def _dependency_order(value: stored_state.ItemDependency) -> int:
    return value.position


def item_order(value: Item | stored_state.StoredWorkItem) -> tuple[bool, int, str]:
    return value.queue_position is None, value.queue_position or 0, value.item_id


def from_state(state: stored_state.StoredWorkState, now: datetime) -> Projection:
    definitions: dict[WorkItemId, stored_state.ItemDefinitionRevision] = {}
    for revision in state.lifecycle.definition_revisions:
        current = definitions.get(revision.item_id)
        if current is None or current.revision < revision.revision:
            definitions[revision.item_id] = revision
    dependencies: dict[WorkItemId, list[work_models.Dependency]] = {}
    for dependency in sorted(state.lifecycle.dependencies, key=_dependency_order):
        dependencies.setdefault(dependency.item_id, []).append(dependency.target)
    selected = {item.item_id for item in state.lifecycle.work_items if item.queue_position is not None}
    selected.update(member.item_id for initiative in state.initiatives for member in initiative.memberships)
    selected.update(episode.item_id for episode in state.off_roadmap_episodes)
    items = {item.item_id: item for item in state.lifecycle.work_items}
    started = frozenset(
        attempt.item_id for attempt in state.lifecycle.attempts if attempt.state != work_models.AttemptState.DONE
    )
    preparations = {lease.item_id: lease for lease in state.authority.preparation_leases}
    held = {value.item_id: value.unblocker for value in state.lifecycle.unblockers}
    unresolved = unblockers.stored_unresolved_replacements(state.replacements)
    pending = list(selected)
    while pending:
        item_id = pending.pop()
        item = items.get(item_id)
        if item is None or not is_unfinished(item.state):
            continue
        for target in dependencies.get(item_id, ()):
            dependency = work_models.dependency_item(target)
            if dependency not in selected:
                selected.add(dependency)
                pending.append(dependency)
    return project(
        Facts(
            state.lifecycle.project.revision,
            state.initiatives,
            tuple(
                Item(
                    item.item_id,
                    definitions[item.item_id].definition.title,
                    item.state,
                    tuple(dependencies.get(item.item_id, ())) if is_unfinished(item.state) else (),
                    item.queue_position,
                    item.item_id in started,
                    is_preparing(
                        item.state,
                        None if (lease := preparations.get(item.item_id)) is None else lease.state,
                        None if lease is None else lease.expires_at,
                        now,
                    ),
                    held.get(item.item_id),
                    unresolved.get(item.item_id),
                )
                for item in sorted(state.lifecycle.work_items, key=item_order)
                if item.item_id in selected
            ),
            frozenset(
                work_models.CheckpointDependency(value.item_id, value.checkpoint_id)
                for value in state.lifecycle.checkpoint_acceptances
            ),
            state.off_roadmap_episodes,
        )
    )
