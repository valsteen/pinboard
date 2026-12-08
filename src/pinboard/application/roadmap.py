"""Derive one shared live-item status classification, dependency tree, and delivery totals from ledger facts."""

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
class InProgress:
    """Active, in-review, or actively preparing live work."""

    preparing: bool


@dataclass(frozen=True, slots=True)
class CanStartNow:
    """Unheld non-preparing intake or ready work whose prerequisites are all satisfied and with no unresolved replacement."""


@dataclass(frozen=True, slots=True)
class WaitingOnOtherWork:
    """Unheld non-preparing intake or ready work waiting on at least one unsatisfied live prerequisite."""

    prerequisites: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class OnHold:
    """Paused or blocked work whose shared hold sentence lives in ``Projection.holds``."""


@dataclass(frozen=True, slots=True)
class CancelledPrerequisite:
    path: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class MissingPrerequisite:
    prerequisite: WorkItemId


@dataclass(frozen=True, slots=True)
class DependencyCycle:
    prerequisites: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class UnresolvedReplacement:
    replacement_item: WorkItemId


type CannotProceedReason = CancelledPrerequisite | MissingPrerequisite | DependencyCycle | UnresolvedReplacement


@dataclass(frozen=True, slots=True)
class CannotProceed:
    """Unheld non-preparing intake or ready work that cannot proceed without a scope, dependency, or replacement decision."""

    reason: CannotProceedReason


type LiveStatus = InProgress | CanStartNow | WaitingOnOtherWork | OnHold | CannotProceed


@dataclass(frozen=True, slots=True)
class TreePointer:
    """One-line pointer to an item whose full subtree is shown under its deterministic primary prerequisite."""

    item_id: WorkItemId
    shown_under: WorkItemId


@dataclass(frozen=True, slots=True)
class TreeNode:
    """One live item in the transitive-reduced dependency tree with its transitive unlock count."""

    item_id: WorkItemId
    unlock_count: int
    children: tuple[TreeEntry, ...]


type TreeEntry = TreeNode | TreePointer


@dataclass(frozen=True, slots=True)
class DependencyTree:
    """Transitive-reduced live dependency tree and flat independent live items."""

    roots: tuple[TreeNode, ...]
    independent: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class Counts:
    delivered: int
    cancelled: int
    superseded: int
    unfinished: int


@dataclass(frozen=True, slots=True)
class Projection:
    facts: Facts
    statuses: Mapping[WorkItemId, LiveStatus]
    current_members: frozenset[WorkItemId]
    unassigned: tuple[WorkItemId, ...]
    off_roadmap: tuple[WorkItemId, ...]
    external_prerequisites: tuple[WorkItemId, ...]
    totals: Counts
    dependency_conditions: Mapping[WorkItemId, tuple[unblockers.DependencyCondition, ...]]
    holds: Mapping[WorkItemId, unblockers.HoldDescription]
    direct_dependents: Mapping[WorkItemId, tuple[WorkItemId, ...]]
    tree: DependencyTree


def cannot_proceed_text(reason: CannotProceedReason) -> str:
    """Explain in one plain sentence why a CannotProceed item cannot start."""

    match reason:
        case CancelledPrerequisite(path=path):
            if len(path) == 2:
                return f"Prerequisite {path[1]} was cancelled and will not finish."
            return f"Cancelled prerequisite chain: {' → '.join(path)}."
        case MissingPrerequisite(prerequisite=prerequisite):
            return f"Prerequisite {prerequisite} is missing from the ledger."
        case DependencyCycle(prerequisites=prerequisites):
            return f"Dependency cycle through {', '.join(prerequisites)}."
        case UnresolvedReplacement(replacement_item=replacement_item):
            return f"Planned replacement by {replacement_item} is unresolved."
        case _ as unreachable:
            assert_never(unreachable)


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


def latest_assessment_label(initiative: initiatives.Initiative) -> str:
    """Format the latest goal assessment matching the initiative's current evaluation context."""

    revision = initiative.revisions[-1]
    assessment = next(
        (
            value
            for value in reversed(initiative.assessments)
            if value.evaluation_context == revision.evaluation_context
        ),
        None,
    )
    return (
        "Not assessed"
        if assessment is None
        else f"{assessment.judgment.value} · {assessment.provenance.reason.date.isoformat()}"
    )


def _compute_descendants(
    unfinished_ids: tuple[WorkItemId, ...],
    live_dependents: Mapping[WorkItemId, list[WorkItemId]],
) -> dict[WorkItemId, frozenset[WorkItemId]]:
    cache: dict[WorkItemId, frozenset[WorkItemId]] = {}

    def walk(item_id: WorkItemId) -> frozenset[WorkItemId]:
        cached = cache.get(item_id)
        if cached is not None:
            return cached
        found: set[WorkItemId] = set()
        for child in live_dependents[item_id]:
            found.add(child)
            found.update(walk(child))
        result = frozenset(found)
        cache[item_id] = result
        return result

    return {item_id: walk(item_id) for item_id in unfinished_ids}


def _compute_depths(
    unfinished_ids: tuple[WorkItemId, ...],
    live_prereqs: Mapping[WorkItemId, tuple[WorkItemId, ...]],
) -> dict[WorkItemId, int]:
    cache: dict[WorkItemId, int] = {}

    def walk(item_id: WorkItemId) -> int:
        cached = cache.get(item_id)
        if cached is not None:
            return cached
        prereqs = live_prereqs[item_id]
        result = 0 if not prereqs else 1 + max(walk(p) for p in prereqs)
        cache[item_id] = result
        return result

    return {item_id: walk(item_id) for item_id in unfinished_ids}


def _build_dependency_tree(
    unfinished_ids: tuple[WorkItemId, ...],
    remaining_dependencies: Mapping[WorkItemId, tuple[WorkItemId, ...]],
    cyclic_ids: frozenset[WorkItemId],
) -> DependencyTree:
    """Build the transitive-reduced dependency tree and flat independent list for live items."""

    unfinished_set = frozenset(unfinished_ids)
    live_order = {item_id: index for index, item_id in enumerate(unfinished_ids)}
    live_prereqs: dict[WorkItemId, tuple[WorkItemId, ...]] = {
        item_id: ()
        if item_id in cyclic_ids
        else tuple(
            p for p in remaining_dependencies[item_id] if p in unfinished_set and p not in cyclic_ids and p != item_id
        )
        for item_id in unfinished_ids
    }
    live_dependents: dict[WorkItemId, list[WorkItemId]] = {item_id: [] for item_id in unfinished_ids}
    for item_id, prereqs in live_prereqs.items():
        for prereq in prereqs:
            live_dependents[prereq].append(item_id)

    descendants = _compute_descendants(unfinished_ids, live_dependents)
    unlock_count = {item_id: len(descendants[item_id]) for item_id in unfinished_ids}
    reduced_prereqs: dict[WorkItemId, tuple[WorkItemId, ...]] = {
        item_id: tuple(p for p in prereqs if not any(q in descendants[p] for q in prereqs if q != p))
        for item_id, prereqs in live_prereqs.items()
    }
    depths = _compute_depths(unfinished_ids, live_prereqs)

    def primary_key(prereq: WorkItemId) -> tuple[int, int, int]:
        return -depths[prereq], -unlock_count[prereq], live_order[prereq]

    primary_prereq: dict[WorkItemId, WorkItemId] = {
        item_id: min(prereqs, key=primary_key) for item_id, prereqs in reduced_prereqs.items() if prereqs
    }
    raw_children: dict[WorkItemId, list[tuple[WorkItemId, bool]]] = {item_id: [] for item_id in unfinished_ids}
    for item_id, prereqs in reduced_prereqs.items():
        for prereq in prereqs:
            raw_children[prereq].append((item_id, prereq != primary_prereq[item_id]))

    def child_sort_key(entry: tuple[WorkItemId, bool]) -> tuple[int, bool, int]:
        child_id, is_pointer = entry
        return -unlock_count[child_id], is_pointer, live_order[child_id]

    def build_node(item_id: WorkItemId) -> TreeNode:
        children: tuple[TreeEntry, ...] = tuple(
            TreePointer(child_id, primary_prereq[child_id]) if is_pointer else build_node(child_id)
            for child_id, is_pointer in sorted(raw_children[item_id], key=child_sort_key)
        )
        return TreeNode(item_id, unlock_count[item_id], children)

    def root_sort_key(item_id: WorkItemId) -> tuple[int, int]:
        return -unlock_count[item_id], live_order[item_id]

    root_ids = sorted(
        (item_id for item_id in unfinished_ids if not reduced_prereqs[item_id] and unlock_count[item_id] > 0),
        key=root_sort_key,
    )
    independent_ids = tuple(
        item_id for item_id in unfinished_ids if not reduced_prereqs[item_id] and unlock_count[item_id] == 0
    )
    return DependencyTree(tuple(build_node(item_id) for item_id in root_ids), independent_ids)


def project(facts: Facts) -> Projection:  # noqa: C901, PLR0912, PLR0915 - one shared live classification and tree owner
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
    unfinished = {item.item_id: item for item in facts.items if is_unfinished(item.state)}
    unfinished_ids = tuple(unfinished)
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
    remaining_dependencies: dict[WorkItemId, tuple[WorkItemId, ...]] = {
        item_id: tuple(
            dict.fromkeys(
                work_models.dependency_item(condition.target)
                for condition in conditions[item_id]
                if not condition.fate.satisfied
            )
        )
        for item_id in unfinished
    }
    dependents: dict[WorkItemId, list[WorkItemId]] = {item_id: [] for item_id in by_id}
    graph_invalid: dict[WorkItemId, CancelledPrerequisite | MissingPrerequisite] = {}
    for item in unfinished.values():
        for prerequisite in remaining_dependencies[item.item_id]:
            dependency = by_id.get(prerequisite)
            if dependency is None:
                graph_invalid.setdefault(item.item_id, MissingPrerequisite(prerequisite))
            else:
                dependents[prerequisite].append(item.item_id)
                if dependency.state == stored_state.StoredWorkItemState.DROPPED:
                    graph_invalid.setdefault(item.item_id, CancelledPrerequisite((item.item_id, prerequisite)))
    propagating = deque(graph_invalid)
    while propagating:
        item_id = propagating.popleft()
        reason = graph_invalid[item_id]
        for dependent in dependents[item_id]:
            if dependent in graph_invalid:
                continue
            match reason:
                case CancelledPrerequisite(path=path):
                    graph_invalid[dependent] = CancelledPrerequisite((dependent, *path))
                case MissingPrerequisite(prerequisite=prerequisite):
                    graph_invalid[dependent] = MissingPrerequisite(prerequisite)
                case _ as unreachable:
                    assert_never(unreachable)
            propagating.append(dependent)

    acyclic_candidates = {item_id: item for item_id, item in unfinished.items() if item_id not in graph_invalid}
    indegree = {
        item_id: sum(dependency in acyclic_candidates for dependency in remaining_dependencies[item_id])
        for item_id in acyclic_candidates
    }
    resolved: set[WorkItemId] = set()
    ready = deque(item_id for item_id, degree in indegree.items() if degree == 0)
    while ready:
        item_id = ready.popleft()
        resolved.add(item_id)
        for dependent in dependents[item_id]:
            if dependent in indegree:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    ready.append(dependent)
    cyclic_ids = frozenset(item_id for item_id in acyclic_candidates if item_id not in resolved)

    statuses: dict[WorkItemId, LiveStatus] = {}
    for item_id, item in unfinished.items():
        match item.state:
            case stored_state.StoredWorkItemState.ACTIVE | stored_state.StoredWorkItemState.REVIEW:
                statuses[item_id] = InProgress(False)
            case stored_state.StoredWorkItemState.PAUSED | stored_state.StoredWorkItemState.BLOCKED:
                statuses[item_id] = OnHold()
            case stored_state.StoredWorkItemState.INTAKE | stored_state.StoredWorkItemState.READY:
                if item.preparing:
                    statuses[item_id] = InProgress(True)
                elif (invalid_reason := graph_invalid.get(item_id)) is not None:
                    statuses[item_id] = CannotProceed(invalid_reason)
                elif item_id in cyclic_ids:
                    statuses[item_id] = CannotProceed(DependencyCycle(remaining_dependencies[item_id]))
                elif item.unresolved_replacement is not None:
                    statuses[item_id] = CannotProceed(UnresolvedReplacement(item.unresolved_replacement))
                elif remaining_dependencies[item_id]:
                    statuses[item_id] = WaitingOnOtherWork(remaining_dependencies[item_id])
                else:
                    statuses[item_id] = CanStartNow()
            case (
                stored_state.StoredWorkItemState.DONE
                | stored_state.StoredWorkItemState.DROPPED
                | stored_state.StoredWorkItemState.SUPERSEDED
            ):
                pass
            case _ as unreachable:
                assert_never(unreachable)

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
    direct_dependents = {
        item_id: tuple(
            dependent for dependent in dependents[item_id] if dependent in unfinished and dependent != item_id
        )
        for item_id in unfinished_ids
        if any(dependent in unfinished and dependent != item_id for dependent in dependents[item_id])
    }
    tree = _build_dependency_tree(unfinished_ids, remaining_dependencies, cyclic_ids)
    return Projection(
        facts,
        MappingProxyType(statuses),
        members,
        unassigned,
        off_roadmap,
        external_prerequisites,
        counts(tuple(item for item in facts.items if item.item_id in included)),
        MappingProxyType(conditions),
        MappingProxyType(holds),
        MappingProxyType(direct_dependents),
        tree,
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
