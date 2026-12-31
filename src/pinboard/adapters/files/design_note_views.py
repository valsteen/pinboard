"""Render a note's link and name its replaceable copy under the generated view root."""

from dataclasses import dataclass

from pinboard.application import design_notes
from pinboard.application.artifacts import VerifiedArtifactContents
from pinboard.domain.identifiers import WorkItemId

DIRECTORY = "design-notes"


@dataclass(frozen=True, slots=True)
class DesignNoteView:
    metadata: design_notes.DesignNoteMetadata
    selector: str
    content: bytes | None
    """Verified bytes, or none when the accepted note is purged."""


def select_view(
    item_id: WorkItemId,
    note: design_notes.DesignNoteMetadata | None,
    contents: VerifiedArtifactContents,
) -> DesignNoteView | None:
    if note is None:
        return None
    identity = note.artifact_ref_id
    content = None if identity in contents.purged else contents.available[identity]
    return DesignNoteView(note, f"{DIRECTORY}/{item_id}.json", content)


def render_link(view: DesignNoteView | None) -> str:
    if view is None:
        return ""
    note = view.metadata
    revision = (
        f"Revision {note.note_revision}"
        if view.content is None
        else f"[Revision {note.note_revision}](../{view.selector})"
    )
    availability = " The accepted body was purged." if view.content is None else ""
    return (
        "## Design note (advisory)\n\n"
        f"{revision} for definition revision {note.definition_pin.revision}, "
        f"observed at `{note.observed_base_revision}`.{availability}\n\n"
    )
