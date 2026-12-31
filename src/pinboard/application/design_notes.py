"""Canonical advisory design notes and the evidence binding their accepted item revision."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

import msgspec

from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, WorkItemId

if TYPE_CHECKING:
    from pinboard.application import stored_state


type Text = Annotated[str, msgspec.Meta(min_length=1)]
type Digest = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
type Commit = Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
type Revision = Annotated[int, msgspec.Meta(ge=1)]
type AnchorPath = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\x00\r\n]+\z")]


class DefinitionPin(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: Revision
    digest: Digest


class CodeAnchor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: AnchorPath
    observation: Text

    def __post_init__(self) -> None:
        selected = PurePosixPath(self.path)
        if selected.is_absolute() or not selected.parts or ".." in selected.parts or str(selected) != self.path:
            raise ValueError(f"Code anchor '{self.path}' must be a canonical repository-relative path.")


class DismissedAlternative(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    alternative: Text
    reason: Text
    reopen_when: Text


class DesignNote(msgspec.Struct, frozen=True, forbid_unknown_fields=True, omit_defaults=True):
    schema: Literal["pinboard-design-note/v1"]
    authority: Literal["advisory"]
    definition_pin: DefinitionPin
    observed_base_revision: Commit
    code_anchors: tuple[CodeAnchor, ...]
    baseline_gaps: tuple[Text, ...]
    target_architecture: Text
    refactor_sequence: tuple[Text, ...]
    dismissed_alternatives: tuple[DismissedAlternative, ...]
    open_checks: tuple[Text, ...]
    verification_strategy: Text
    observed_branches: tuple[Text, ...] | msgspec.UnsetType = msgspec.UNSET


class DesignNoteLink(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The item and definition binding attached to one immutable accepted reference."""

    item_id: WorkItemId
    note_revision: Revision
    artifact_ref_id: ArtifactRefId
    definition_revision: Revision
    definition_digest: Digest
    observed_base_revision: Commit


class DesignNoteMetadata(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority: Literal["advisory"]
    note_revision: Revision
    artifact_ref_id: ArtifactRefId
    selector: str
    definition_pin: DefinitionPin
    observed_base_revision: Commit
    published_at: datetime


def metadata(link: DesignNoteLink, reference: stored_state.ArtifactReference) -> DesignNoteMetadata:
    return DesignNoteMetadata(
        "advisory",
        link.note_revision,
        link.artifact_ref_id,
        reference.selector,
        DefinitionPin(link.definition_revision, link.definition_digest),
        link.observed_base_revision,
        reference.created_at,
    )


def canonical_bytes(note: DesignNote) -> bytes:
    return msgspec.json.encode(note, order="sorted")


def reference_matches(link: DesignNoteLink, reference: stored_state.ArtifactReference) -> bool:
    return (
        reference.kind is work_models.ArtifactKind.DESIGN
        and reference.artifact_ref_id == link.artifact_ref_id
        and reference.key == link.item_id
        and reference.revision == link.note_revision
        and reference.selector == f"artifacts/designs/{link.item_id}/{link.note_revision}.json"
        and not reference.owners
    )


def verify_note(link: DesignNoteLink, reference: stored_state.ArtifactReference, verified_bytes: bytes) -> DesignNote:
    """Decode accepted verified bytes. Raise ValueError at this relational decoding boundary on mismatch."""
    if not reference_matches(link, reference):
        raise ValueError(
            f"Design note '{link.item_id}' revision {link.note_revision} has a mismatched artifact reference."
        )
    try:
        note = msgspec.json.decode(verified_bytes, type=DesignNote, strict=True)
    except (msgspec.DecodeError, ValueError) as error:
        raise ValueError(
            f"Design note '{link.item_id}' revision {link.note_revision} has invalid JSON: {error}"
        ) from error
    if (
        canonical_bytes(note) != verified_bytes
        or note.definition_pin != DefinitionPin(link.definition_revision, link.definition_digest)
        or note.observed_base_revision != link.observed_base_revision
    ):
        raise ValueError(
            f"Design note '{link.item_id}' revision {link.note_revision} differs from its accepted binding."
        )
    return note


def validate_notes(
    links: tuple[DesignNoteLink, ...],
    references: tuple[stored_state.ArtifactReference, ...],
    verified_artifacts: Mapping[ArtifactRefId, bytes],
    purged: frozenset[ArtifactRefId],
) -> tuple[tuple[str, str], ...]:
    """Report all malformed, unbound, or noncanonical note evidence in a complete snapshot."""
    by_id = {reference.artifact_ref_id: reference for reference in references}
    seen: set[ArtifactRefId] = set()
    invalid: list[tuple[str, str]] = []
    for link in links:
        seen.add(link.artifact_ref_id)
        reference = by_id.get(link.artifact_ref_id)
        selector = f"artifacts/designs/{link.item_id}/{link.note_revision}.json"
        if reference is not None and link.artifact_ref_id in purged:
            if not reference_matches(link, reference):
                invalid.append((selector, f"Design-note artifact {link.artifact_ref_id} has a different identity."))
            continue
        if reference is None or (data := verified_artifacts.get(link.artifact_ref_id)) is None:
            invalid.append((selector, f"Design-note artifact {link.artifact_ref_id} is unavailable."))
            continue
        try:
            verify_note(link, reference, data)
        except ValueError as error:
            invalid.append((selector, str(error)))
    invalid.extend(
        (reference.selector, f"Design-note artifact {reference.artifact_ref_id} has no item binding.")
        for reference in references
        if reference.kind is work_models.ArtifactKind.DESIGN and reference.artifact_ref_id not in seen
    )
    return tuple(invalid)
