"""Focused planning query input, continuation and complete MCP outcomes."""

from typing import Annotated, Literal

import msgspec

from pinboard import diagnostic_codes
from pinboard.application import planning
from pinboard.domain.ordering import OrderWorkItemId
from pinboard.mcp.contracts import Empty, NonEmptyText, RootPath

type PageSize = Annotated[int, msgspec.Meta(ge=1, le=200)]
type Revision = Annotated[int, msgspec.Meta(ge=0)]
type CursorBinding = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]


class Cursor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: Revision
    after: planning.Key
    work_root: RootPath
    binding: CursorBinding


class QueryRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    # Defaults apply only to omitted fields at this tool entry point.
    scope: planning.Scope = planning.Scope.LIVE
    states: Annotated[tuple[planning.State, ...], msgspec.Meta(max_length=8)] = ()
    placement: planning.Placement | None = None
    text: NonEmptyText | None = None
    depends_on: OrderWorkItemId | None = None
    dependency_of: OrderWorkItemId | None = None
    max_items: PageSize = 100
    continuation: Cursor | None = None

    def __post_init__(self) -> None:
        if len(set(self.states)) != len(self.states):
            raise ValueError("Query states must be unique.")


class QueryEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: QueryRequest


class Page(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-planning-query/v1"]
    status: Literal["ok"]
    revision: Revision
    items: Annotated[tuple[planning.Item, ...], msgspec.Meta(max_length=200)]
    continuation: Cursor | None
    max_bytes: Annotated[int, msgspec.Meta(ge=1)]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class Rejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-query-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.QueryRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


type Result = Page | Rejected
