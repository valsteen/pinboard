"""Compose exact initiative leaves, transactional changes and replaceable views."""

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, assert_never
from urllib.parse import urlsplit

import msgspec

from pinboard.adapters.files.errors import RootError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.models import AffectedViews, ViewWarning
from pinboard.application import hotspot_map, initiative_records, initiatives, query_models, roadmap
from pinboard.application.ports import GeneratedViewReader
from pinboard.domain import history
from pinboard.domain import initiatives as models
from pinboard.domain.identifiers import HostId, TaskId, WorkItemId
from pinboard.mcp import common, execution, input_diagnostics, tool_names
from pinboard.mcp import initiative_contracts as contracts
from pinboard.mcp.contracts import JsonValue


def rejected(code: models.RejectionCode, message: str) -> execution.TypedOperationResult[contracts.Result]:
    value = contracts.Rejected(
        "pinboard-initiative-result/v1",
        "rejected",
        code,
        message,
        "Correct the named condition; read this initiative or the roadmap with the same project and work roots before another change.",
        False,
        "unchanged",
        "correct-input",
        (),
    )
    return execution.TypedOperationResult(value, "rejected", None)


def operate(  # noqa: C901, PLR0912 - exact leaf conversion and outer effects
    arguments: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.Result]:
    envelope = input_diagnostics.decode_request_envelope(arguments, contracts.Envelope, tool_names.INITIATIVE_TOOL)
    if isinstance(envelope, input_diagnostics.InputDecodeFailure):
        return rejected(
            models.RejectionCode.INITIATIVE_INPUT_INVALID,
            f"Cannot decode initiative request: {envelope.message}",
        )
    request = envelope.request
    token.checkpoint()
    try:
        source_checkout, durable = common._resolve_source_and_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError) as error:
        return rejected(
            models.RejectionCode.INITIATIVE_ROOT_INVALID,
            f"Cannot resolve initiative project '{request.project_root}' and work root '{request.work_root}': {error}",
        )
    store = common.compose_store(durable)
    if isinstance(request, contracts.LiveSummary):
        live = store.read_live_roadmap()
        return execution.TypedOperationResult(
            contracts.LiveSummaryResult(
                live.snapshot_revision,
                live.initiatives,
                live.unassigned,
                live.off_roadmap,
                "pinboard-live-roadmap-result/v1",
                "ok",
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            ),
            "ok",
            str(live.snapshot_revision),
        )
    if isinstance(request, contracts.Roadmap):
        return _roadmap_result(store.read_roadmap(datetime.now(UTC)))
    if isinstance(request, contracts.Read):
        initiative_id = models.InitiativeId(request.initiative_id)
        value = store.read_initiative(initiative_id)
        if value is None:
            return rejected(models.RejectionCode.INITIATIVE_NOT_FOUND, f"Initiative '{initiative_id}' is absent.")
        return execution.TypedOperationResult(
            contracts.ReadResult(
                "pinboard-initiative-result/v1",
                "ok",
                initiative_records.initiative_record(value),
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            ),
            "ok",
            None,
        )
    token.checkpoint()
    now = datetime.now(UTC)
    reason = models.HumanReason(request.human, request.date, request.reason)
    actor_task_id = TaskId(request.actor_task_id)
    actor_host_id = HostId(request.actor_host_id)
    if isinstance(request, (contracts.MarkOffRoadmap, contracts.ClearOffRoadmap)):
        disposition: models.DispositionChange
        match request:
            case contracts.MarkOffRoadmap():
                disposition = models.MarkOffRoadmap(request.expected_disposition_revision, WorkItemId(request.item_id))
            case contracts.ClearOffRoadmap():
                disposition = models.ClearOffRoadmap(
                    request.expected_disposition_revision,
                    request.expected_episode,
                    WorkItemId(request.item_id),
                )
        result = initiatives.change_disposition(store, disposition, reason, actor_task_id, actor_host_id, now)
        if isinstance(outcome := _mutation_outcome(durable, store, result, disposition, now), models.Rejected):
            return rejected(outcome.code, outcome.message)
        return _disposition_committed(
            request.item_id,
            "mark-off-roadmap" if isinstance(request, contracts.MarkOffRoadmap) else "clear-off-roadmap",
            outcome,
        )
    initiative_id = models.InitiativeId(request.initiative_id)
    change: models.Change
    match request:
        case contracts.Create():
            change = models.Create(
                models.Definition(
                    request.title,
                    request.goal,
                    request.rationale,
                    request.success_signal,
                    _project_references(source_checkout, request.project_references),
                )
            )
        case contracts.Revise():
            change = models.Revise(
                request.expected_revision,
                models.Definition(
                    request.title,
                    request.goal,
                    request.rationale,
                    request.success_signal,
                    _project_references(source_checkout, request.project_references),
                ),
            )
        case contracts.AddMember():
            change = models.AddMember(request.expected_revision, WorkItemId(request.item_id))
        case contracts.RemoveMember():
            change = models.RemoveMember(request.expected_revision, WorkItemId(request.item_id))
        case contracts.Decision():
            change = models.RecordDecision(request.expected_revision, request.decision, request.supporting_links)
        case contracts.Assess():
            change = models.Assess(
                request.expected_revision, request.evaluation_context, request.judgment, request.supporting_links
            )
        case _ as unreachable:
            assert_never(unreachable)
    result = initiatives.change(store, initiative_id, change, reason, actor_task_id, actor_host_id, now)
    if isinstance(outcome := _mutation_outcome(durable, store, result, change, now), models.Rejected):
        return rejected(outcome.code, outcome.message)
    return _initiative_committed(initiative_id, outcome)


def _disposition_committed(
    item_id: str, operation: Literal["mark-off-roadmap", "clear-off-roadmap"], outcome: MutationOutcome
) -> execution.TypedOperationResult[contracts.Result]:
    result, warning = outcome
    aftermath = (result, True, "committed", "do-not-retry", ("ledger",))
    if warning is None:
        value = contracts.DispositionCommitted(
            "pinboard-initiative-result/v1", "committed", item_id, operation, *aftermath, None
        )
        return execution.TypedOperationResult(value, "committed", str(result))
    warned = contracts.DispositionCommittedWithWarning(
        "pinboard-initiative-result/v1",
        "committed-with-warning",
        item_id,
        operation,
        *aftermath,
        contracts.Warning(warning.message, warning.repair),
    )
    return execution.TypedOperationResult(warned, "committed-warning", str(result))


def _initiative_committed(
    initiative_id: models.InitiativeId, outcome: MutationOutcome
) -> execution.TypedOperationResult[contracts.Result]:
    result, warning = outcome
    aftermath = (initiative_id, result, True, "committed", "do-not-retry", ("ledger",))
    if warning is None:
        committed = contracts.Committed("pinboard-initiative-result/v1", "committed", *aftermath, None)
        return execution.TypedOperationResult(committed, "committed", str(result))
    warned = contracts.CommittedWithWarning(
        "pinboard-initiative-result/v1",
        "committed-with-warning",
        *aftermath,
        contracts.Warning(warning.message, warning.repair),
    )
    return execution.TypedOperationResult(warned, "committed-warning", str(result))


type MutationOutcome = tuple[int, ViewWarning | None]


def _mutation_outcome(
    durable: DurableRoots,
    store: GeneratedViewReader,
    result: int | models.Rejected,
    change: models.Change | models.DispositionChange,
    now: datetime,
) -> MutationOutcome | models.Rejected:
    if isinstance(result, models.Rejected):
        return result
    return result, common._refresh_affected_views(
        durable,
        store,
        AffectedViews((), (), (), hotspot_map.aggregate_scope_for_initiative_change(change), frozenset()),
        now,
    ).warning


def _project_references(project_root: Path, references: tuple[str, ...]) -> tuple[str, ...]:
    resolved: list[str] = []
    for reference in references:
        try:
            scheme = urlsplit(reference).scheme
        except ValueError:
            resolved.append(reference)
            continue
        resolved.append(
            str(project_root / reference) if not scheme and not Path(reference).is_absolute() else reference
        )
    return tuple(resolved)


def _cannot_proceed_reason(reason: roadmap.CannotProceedReason) -> contracts.CannotProceedReasonPayload:
    match reason:
        case roadmap.CancelledPrerequisite(path=path):
            return contracts.CancelledPrerequisiteReason(path)
        case roadmap.MissingPrerequisite(prerequisite=prerequisite):
            return contracts.MissingPrerequisiteReason(prerequisite)
        case roadmap.DependencyCycle(prerequisites=prerequisites):
            return contracts.DependencyCycleReason(prerequisites)
        case roadmap.UnresolvedReplacement(replacement_item=replacement_item):
            return contracts.UnresolvedReplacementReason(replacement_item)
        case _ as unreachable:
            assert_never(unreachable)


def _roadmap_item_status(status: roadmap.LiveStatus | None) -> contracts.RoadmapItemStatus:
    match status:
        case roadmap.InProgress(preparing=preparing):
            return contracts.InProgressStatus(preparing)
        case roadmap.CanStartNow():
            return contracts.CanStartNowStatus()
        case roadmap.WaitingOnOtherWork(prerequisites=prerequisites):
            return contracts.WaitingOnOtherWorkStatus(prerequisites)
        case roadmap.OnHold():
            return contracts.OnHoldStatus()
        case roadmap.CannotProceed(reason=reason):
            return contracts.CannotProceedStatus(_cannot_proceed_reason(reason))
        case None:
            return contracts.TerminalStatus()
        case _ as unreachable:
            assert_never(unreachable)


def _roadmap_result(value: roadmap.Projection) -> execution.TypedOperationResult[contracts.Result]:
    items = tuple(
        contracts.RoadmapItem(
            item.item_id,
            item.title,
            item.state,
            tuple(history.dependency_payload(target) for target in item.dependencies),
            item.queue_position,
            _roadmap_item_status(value.statuses.get(item.item_id)),
            tuple(
                query_models.DependencyStatus(
                    history.dependency_payload(condition.target),
                    condition.fate.satisfied,
                    condition.target in value.facts.accepted_checkpoints,
                )
                for condition in value.dependency_conditions[item.item_id]
            ),
        )
        for item in value.facts.items
    )
    result = contracts.RoadmapResult(
        "pinboard-roadmap-result/v2",
        "ok",
        value.facts.project_revision,
        tuple(initiative_records.initiative_record(initiative) for initiative in value.facts.initiatives),
        items,
        value.unassigned,
        tuple(initiative_records.off_roadmap_episode_record(episode) for episode in value.facts.off_roadmap_episodes),
        value.external_prerequisites,
        msgspec.convert(value.totals, type=contracts.Counts, from_attributes=True),
        "Distinct current initiative members, unassigned live items, live off-roadmap items and off-roadmap history",
        "Read-only snapshot. For the work board and initiative history, open board.html. Its Effort map link opens map.html. Initiative membership and the status shown grant no lifecycle or execution authority.",
        False,
        "unchanged",
        "safe-to-repeat",
        (),
    )
    return execution.TypedOperationResult(result, "ok", None)
