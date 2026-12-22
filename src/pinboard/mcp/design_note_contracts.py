"""Exact request leaves, typed freshness observations and publication effects for design notes."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal

import msgspec

from pinboard.application import design_notes
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp.contracts import DesignNoteAcceptanceUnconfirmed, JsonValue

type ItemId = Annotated[WorkItemId, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
type LocalRef = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\x00\r\n]+\z")]
type RevisionSelector = Annotated[int, msgspec.Meta(ge=1, le=2**63 - 1)]


class _ItemRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: design_notes.Text
    work_root: design_notes.Text
    item_id: ItemId


class Publish(_ItemRequest, frozen=True, tag="publish", tag_field="operation"):
    note: design_notes.DesignNote


class PublishFile(_ItemRequest, frozen=True, tag="publish-file", tag_field="operation"):
    note_path: design_notes.Text
    note_sha256: design_notes.Digest


class Read(_ItemRequest, frozen=True, tag="read", tag_field="operation", omit_defaults=True):
    note_revision: RevisionSelector | msgspec.UnsetType = msgspec.UNSET
    local_ref: LocalRef | msgspec.UnsetType = msgspec.UNSET


class History(_ItemRequest, frozen=True, tag="history", tag_field="operation", omit_defaults=True):
    limit: Annotated[int, msgspec.Meta(ge=1, le=100)] = 20
    before_revision: RevisionSelector | msgspec.UnsetType = msgspec.UNSET


type Request = Publish | PublishFile | Read | History


class Envelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: Request


@dataclass(frozen=True, slots=True)
class InvalidRequest:
    message: str


def decode_request(arguments: Mapping[str, JsonValue]) -> Request | InvalidRequest:
    """Select the strict leaf before the effect boundary consumes it."""
    try:
        envelope = msgspec.convert(arguments, type=Envelope, strict=True)
    except (msgspec.ValidationError, ValueError) as error:
        return InvalidRequest(str(error))
    return envelope.request


class Fresh(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="fresh", tag_field="kind"):
    target_revision: design_notes.Commit
    commit_distance: Annotated[int, msgspec.Meta(ge=0)]


class CodeMoved(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="code-moved", tag_field="kind"):
    target_revision: design_notes.Commit
    drifted_paths: Annotated[tuple[str, ...], msgspec.Meta(min_length=1)]
    commit_distance: Annotated[int, msgspec.Meta(ge=0)]


class DefinitionChanged(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="definition-changed", tag_field="kind"
):
    current_definition: design_notes.DefinitionPin


class BaseUnreachable(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="base-unreachable", tag_field="kind"
):
    target_revision: design_notes.Commit
    base_revision: design_notes.Commit


type Freshness = Fresh | CodeMoved | DefinitionChanged | BaseUnreachable
type Schema = Literal["pinboard-design-note-result/v1"]
type RejectionCode = Literal[
    "input-invalid",
    "root-invalid",
    "input-file-unreadable",
    "input-file-digest-mismatch",
    "item-not-found",
    "note-not-found",
    "definition-changed",
    "local-ref-unresolved",
    "git-observation-unavailable",
    "stored-note-invalid",
    "publication-failed",
]


class _Unchanged(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    schema: Schema
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    changed_surfaces: tuple[()]


class Rejected(_Unchanged, frozen=True):
    status: Literal["rejected"]
    code: RejectionCode
    message: str
    recovery: str
    current_definition: design_notes.DefinitionPin | None
    retry: Literal["correct-input", "do-not-retry"]


class ReadResult(_Unchanged, frozen=True):
    status: Literal["read"]
    metadata: design_notes.DesignNoteMetadata
    note: design_notes.DesignNote
    freshness: Freshness
    retry: Literal["safe-to-repeat"]


class HistoryResult(_Unchanged, frozen=True):
    status: Literal["history"]
    notes: tuple[design_notes.DesignNoteMetadata, ...]
    next_before_revision: int | None
    retry: Literal["safe-to-repeat"]


class ViewWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message: str
    repair: str


type NewArtifactSurfaces = tuple[
    Literal["immutable-artifact"], Literal["accepted-artifact-reference"], Literal["ledger"]
]
type ExistingArtifactSurfaces = tuple[Literal["accepted-artifact-reference"], Literal["ledger"]]


class _Published[Status, Warning, Surfaces](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Schema
    metadata: design_notes.DesignNoteMetadata
    committed_revision: int
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    status: Status
    warning: Warning
    changed_surfaces: Surfaces


class Published(_Published[Literal["published"], None, NewArtifactSurfaces], frozen=True):
    pass


class PublishedWithWarning(
    _Published[Literal["published-with-warning"], ViewWarning, NewArtifactSurfaces], frozen=True
):
    pass


class PublishedFromExistingBytes(_Published[Literal["published"], None, ExistingArtifactSurfaces], frozen=True):
    pass


class PublishedFromExistingBytesWithWarning(
    _Published[Literal["published-with-warning"], ViewWarning, ExistingArtifactSurfaces], frozen=True
):
    pass


class ArtifactUnaccepted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Schema
    status: Literal["artifact-unaccepted"]
    selector: str
    message: str
    recovery: str
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["immutable-artifact"]]


type Result = (
    Published
    | PublishedWithWarning
    | PublishedFromExistingBytes
    | PublishedFromExistingBytesWithWarning
    | ArtifactUnaccepted
    | DesignNoteAcceptanceUnconfirmed
    | Rejected
    | ReadResult
    | HistoryResult
)
