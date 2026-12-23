"""Decide whether a pinned design note can occupy the next item-owned revision."""

from dataclasses import dataclass

from pinboard.application import design_notes
from pinboard.application.artifacts import NewArtifact
from pinboard.domain import work_models
from pinboard.domain.identifiers import WorkItemId


@dataclass(frozen=True, slots=True)
class DefinitionChanged:
    current_pin: design_notes.DefinitionPin | None


def prepare_publication(
    item_id: WorkItemId,
    current_pin: design_notes.DefinitionPin | None,
    latest_revision: int,
    note: design_notes.DesignNote,
) -> NewArtifact | DefinitionChanged:
    """Assign the next item-owned revision only when the note pins the current definition."""
    if current_pin != note.definition_pin:
        return DefinitionChanged(current_pin)
    return NewArtifact(
        work_models.ArtifactKind.DESIGN, item_id, latest_revision + 1, ".json", design_notes.canonical_bytes(note)
    )
