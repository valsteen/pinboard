"""Current planning selection and compact facts, independent of the MCP request and cursor."""

from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Literal

import msgspec

from pinboard.application import query_models
from pinboard.domain import history, work_models
from pinboard.domain.identifiers import AttemptId, CheckpointId, WorkItemId

type State = Literal["ready", "active", "paused", "blocked", "review", "done", "superseded", "dropped"]


class Scope(Enum):
    LIVE = "live"
    TERMINAL = "terminal"
    ALL = "all"


class Placement(Enum):
    INITIATIVE = "initiative"
    OFF_ROADMAP = "off-roadmap"
    UNASSIGNED = "unassigned"


@dataclass(frozen=True, slots=True)
class Filters:
    scope: Scope
    states: tuple[State, ...]
    placement: Placement | None
    text: str | None
    depends_on: WorkItemId | None
    dependency_of: WorkItemId | None


type Key = (
    Annotated[int, msgspec.Meta(ge=1)] | Annotated[WorkItemId, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
)


class Summary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    objective: Annotated[str, msgspec.Meta(max_length=180)]
    effect: Annotated[str, msgspec.Meta(max_length=180)]
    unlock: Annotated[str, msgspec.Meta(max_length=180)]


class LiveDependent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    prerequisite_checkpoint: CheckpointId | None


class Item(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    state: State
    position: Annotated[int, msgspec.Meta(ge=1)] | None
    title: Annotated[str, msgspec.Meta(max_length=160)]
    placement: query_models.DiscoveryPlacement
    timing: work_models.Timing | None
    dependencies: tuple[history.DependencyPayload, ...]
    live_dependents: tuple[LiveDependent, ...]
    attempt_id: AttemptId | None
    summary: Summary


@dataclass(frozen=True, slots=True)
class Row:
    key: Key
    item: Item


@dataclass(frozen=True, slots=True)
class Page:
    revision: int
    rows: tuple[Row, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class StaleRevision:
    current_revision: int
