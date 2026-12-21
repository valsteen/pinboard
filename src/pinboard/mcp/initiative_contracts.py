"""Exact initiative operation leaves; all writes require dated human attribution."""

from datetime import date as HumanDate
from typing import Annotated, Literal

import msgspec

from pinboard.application import query_models, stored_state
from pinboard.application.initiative_records import InitiativeRecord, LiveRoadmap, OffRoadmapEpisodeRecord
from pinboard.domain.history import DependencyPayload
from pinboard.domain.initiatives import Judgment, RejectionCode

Text = Annotated[str, msgspec.Meta(min_length=1)]
Identity = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9][a-z0-9-]*\z")]
Revision = Annotated[int, msgspec.Meta(ge=1)]


class Roots(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    project_root: Text
    work_root: Text


class HumanMutation(Roots, frozen=True, forbid_unknown_fields=True, kw_only=True):
    human: Text
    date: HumanDate
    reason: Text
    actor_task_id: Text
    actor_host_id: Text


class Mutation(HumanMutation, frozen=True, forbid_unknown_fields=True, kw_only=True):
    initiative_id: Identity


class DefinitionFields(Mutation, frozen=True, forbid_unknown_fields=True, kw_only=True):
    title: Text
    goal: Text
    rationale: Text
    success_signal: Text
    project_references: tuple[Text, ...]


class Create(
    DefinitionFields, tag="create", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    pass


class Revise(
    DefinitionFields, tag="revise", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    expected_revision: Revision


class AddMember(
    Mutation, tag="member-add", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    expected_revision: Revision
    item_id: Identity


class RemoveMember(
    Mutation, tag="member-remove", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    expected_revision: Revision
    item_id: Identity


class MarkOffRoadmap(
    HumanMutation, tag="mark-off-roadmap", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    item_id: Identity
    expected_disposition_revision: Annotated[int, msgspec.Meta(ge=0)]


class ClearOffRoadmap(
    HumanMutation, tag="clear-off-roadmap", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True
):
    item_id: Identity
    expected_disposition_revision: Annotated[int, msgspec.Meta(ge=1)]
    expected_episode: Revision


class Decision(Mutation, tag="decision", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True):
    expected_revision: Revision
    decision: Text
    supporting_links: tuple[Text, ...]


class Assess(Mutation, tag="assess", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True):
    expected_revision: Revision
    evaluation_context: Revision
    judgment: Judgment
    supporting_links: tuple[Text, ...]


class Read(Roots, tag="read", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True):
    initiative_id: Identity


class Roadmap(Roots, tag="roadmap", tag_field="operation", frozen=True, forbid_unknown_fields=True, kw_only=True):
    pass


class LiveSummary(Roots, tag="live-summary", tag_field="operation", frozen=True, forbid_unknown_fields=True):
    pass


type Operation = (
    Create
    | Revise
    | AddMember
    | RemoveMember
    | MarkOffRoadmap
    | ClearOffRoadmap
    | Decision
    | Assess
    | Read
    | Roadmap
    | LiveSummary
)


class Envelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: Operation


class Rejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-initiative-result/v1"]
    status: Literal["rejected"]
    code: RejectionCode
    message: Text
    recovery: Text
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: tuple[()]


class Warning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message: Text
    recovery: Text


class ReadResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-initiative-result/v1"]
    status: Literal["ok"]
    initiative: InitiativeRecord
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


class _Committed[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-initiative-result/v1"]
    status: StatusT
    initiative_id: Text
    committed_revision: Revision
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["ledger"]]
    warning: WarningT


class Committed(_Committed[Literal["committed"], None], frozen=True):
    pass


class CommittedWithWarning(_Committed[Literal["committed-with-warning"], Warning], frozen=True):
    """The initiative change committed and its generated views need the warning's repair."""


class _DispositionCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-initiative-result/v1"]
    status: StatusT
    item_id: Text
    operation: Literal["mark-off-roadmap", "clear-off-roadmap"]
    committed_revision: Revision
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["ledger"]]
    warning: WarningT


class DispositionCommitted(_DispositionCommitted[Literal["committed"], None], frozen=True):
    pass


class DispositionCommittedWithWarning(_DispositionCommitted[Literal["committed-with-warning"], Warning], frozen=True):
    """The roadmap disposition committed and its generated views need the warning's repair."""


class InProgressStatus(msgspec.Struct, tag="in-progress", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    preparing: bool


class CanStartNowStatus(msgspec.Struct, tag="can-start-now", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class WaitingOnOtherWorkStatus(
    msgspec.Struct, tag="waiting-on-other-work", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    prerequisites: tuple[Text, ...]


class OnHoldStatus(msgspec.Struct, tag="on-hold", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class CancelledPrerequisiteReason(
    msgspec.Struct, tag="cancelled-prerequisite", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    path: tuple[Text, ...]


class MissingPrerequisiteReason(
    msgspec.Struct, tag="missing-prerequisite", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    prerequisite: Text


class DependencyCycleReason(
    msgspec.Struct, tag="dependency-cycle", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    prerequisites: tuple[Text, ...]


class UnresolvedReplacementReason(
    msgspec.Struct, tag="unresolved-replacement", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    replacement_item: Text


type CannotProceedReasonPayload = (
    CancelledPrerequisiteReason | MissingPrerequisiteReason | DependencyCycleReason | UnresolvedReplacementReason
)


class CannotProceedStatus(
    msgspec.Struct, tag="cannot-proceed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    reason: CannotProceedReasonPayload


class TerminalStatus(msgspec.Struct, tag="terminal", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


type RoadmapItemStatus = (
    InProgressStatus
    | CanStartNowStatus
    | WaitingOnOtherWorkStatus
    | OnHoldStatus
    | CannotProceedStatus
    | TerminalStatus
)


class RoadmapItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: Text
    title: Text
    state: stored_state.StoredWorkItemState
    dependencies: tuple[DependencyPayload, ...]
    queue_position: int | None
    status: RoadmapItemStatus
    dependency_conditions: tuple[query_models.DependencyStatus, ...]


class Counts(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    delivered: int
    cancelled: int
    superseded: int
    unfinished: int


class RoadmapResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-roadmap-result/v2"]
    status: Literal["ok"]
    snapshot_revision: int
    initiatives: tuple[InitiativeRecord, ...]
    items: tuple[RoadmapItem, ...]
    unassigned: tuple[Text, ...]
    off_roadmap: tuple[OffRoadmapEpisodeRecord, ...]
    external_prerequisites: tuple[Text, ...]
    totals: Counts
    selection: Literal[
        "Distinct current initiative members, unassigned live items, live off-roadmap items and off-roadmap history"
    ]
    continuation: Literal[
        "Read-only snapshot. For the work board and initiative history, open board.html. Its Effort map link opens map.html. Initiative membership and the status shown grant no lifecycle or execution authority."
    ]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


class LiveSummaryResult(LiveRoadmap, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-live-roadmap-result/v1"]
    status: Literal["ok"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


type Result = (
    ReadResult
    | RoadmapResult
    | LiveSummaryResult
    | Committed
    | CommittedWithWarning
    | DispositionCommitted
    | DispositionCommittedWithWarning
    | Rejected
)
