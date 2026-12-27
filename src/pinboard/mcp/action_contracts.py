"""MCP action discovery and attempt-scoped context requests."""

import msgspec

from pinboard.application import action_models, query_models
from pinboard.domain import decision_models
from pinboard.domain.identifiers import RuntimeIdentity
from pinboard.mcp.contract_values import NonEmptyText, PathComponent, PositiveInt, RootPath


class ActionIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    kind: decision_models.ActionKind
    subject: PathComponent


class _ActionRoots(msgspec.Struct, frozen=True, forbid_unknown_fields=True, omit_defaults=True):
    project_root: RootPath
    work_root: RootPath


class _LeasedActionRoots(_ActionRoots, frozen=True):
    lease_id: RuntimeIdentity
    generation: PositiveInt


class ObserverActionsRequest(_ActionRoots, tag="observer", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class ProjectActionsRequest(_ActionRoots, tag="project", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class WorkerActionsRequest(_LeasedActionRoots, tag="worker", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class PreparerActionsRequest(_LeasedActionRoots, tag="preparer", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


type ActionsRequest = ObserverActionsRequest | ProjectActionsRequest | WorkerActionsRequest | PreparerActionsRequest


class ActionsEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: ActionsRequest


class ItemActionSubject(msgspec.Struct, tag="item", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    item_id: PathComponent


class AttemptActionSubject(msgspec.Struct, tag="attempt", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    attempt_id: PathComponent


type ActionSubject = ItemActionSubject | AttemptActionSubject


class ObserverSubjectActionsRequest(_ActionRoots, tag="observer", tag_field="role", frozen=True):
    subject: ActionSubject


class ProjectSubjectActionsRequest(_ActionRoots, tag="project", tag_field="role", frozen=True):
    subject: ActionSubject


class WorkerSubjectActionsRequest(_LeasedActionRoots, tag="worker", tag_field="role", frozen=True):
    subject: ActionSubject


class PreparerSubjectActionsRequest(_LeasedActionRoots, tag="preparer", tag_field="role", frozen=True):
    subject: ActionSubject


type SubjectActionsRequest = (
    ObserverSubjectActionsRequest
    | ProjectSubjectActionsRequest
    | WorkerSubjectActionsRequest
    | PreparerSubjectActionsRequest
)


class SubjectActionsEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: SubjectActionsRequest


class AttemptInspectRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    reconciliation: query_models.AttemptReconciliation | None


class CorrectionContextRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    correction_history_id: PositiveInt


class HistoricalReturnSelection(
    msgspec.Struct, tag="historical", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_history_id: PositiveInt


class CurrentCandidateReturnSelection(
    msgspec.Struct, tag="current-candidate", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_history_id: PositiveInt


class ProposedReturnSelection(
    msgspec.Struct, tag="proposed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    subject_revision: NonEmptyText
    consolidation_decision: action_models.ReturnConsolidationDecision | None


type ReturnSelection = HistoricalReturnSelection | CurrentCandidateReturnSelection | ProposedReturnSelection


class ReturnContextRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    selection: ReturnSelection


class CandidateObserveRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent


class CandidateRestoreRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    candidate: NonEmptyText
