"""Expose exact advisory note references to review without reading bytes or comparing Git revisions."""

import re
from typing import Literal, Protocol, assert_never

import msgspec

from pinboard.adapters.sqlite.design_notes import InvalidDesignNoteLink, SelectedReviewNote
from pinboard.application import work_brief_models
from pinboard.domain.identifiers import ArtifactRefId, WorkItemId

_REVISION_LABEL = "Design note revision:"
_REVISION_NUMBER = re.compile(r"[1-9][0-9]{0,18}")

type _ReviewNoteSelection = Literal[
    "named", "named-published-after-brief", "available-at-brief-acceptance", "published-after-brief"
]


class ReviewDesignNoteReference(
    msgspec.Struct, tag="reference", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    item_id: work_brief_models.KebabId
    note_revision: work_brief_models.PositiveInt
    artifact_ref_id: work_brief_models.PositiveInt
    selector: work_brief_models.NonEmptyLine
    sha256: work_brief_models.Sha256
    size_bytes: work_brief_models.PositiveInt
    selection: _ReviewNoteSelection


class ReviewDesignNoteUnavailable(
    msgspec.Struct, tag="unavailable", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    item_id: work_brief_models.KebabId
    reason: Literal["invalid-brief-reference", "missing-named-revision", "invalid-note-metadata"]
    message: work_brief_models.NonEmptyText


type ReviewDesignNoteContext = ReviewDesignNoteReference | ReviewDesignNoteUnavailable


class ReviewDesignNoteReader(Protocol):
    def select_for_review(
        self, item_id: WorkItemId, revision: int | None, brief_ref_id: ArtifactRefId
    ) -> SelectedReviewNote | None: ...


def _revision_citations(brief: work_brief_models.AcceptedBrief) -> tuple[str, ...]:
    scope = (
        tuple(entry.statement for entry in brief.scope)
        if isinstance(brief, work_brief_models.SmallWorkBrief)
        else brief.scope
    )
    return tuple(
        line.strip().removeprefix(_REVISION_LABEL).strip()
        for statement in scope
        for line in statement.splitlines()
        if line.strip().startswith(_REVISION_LABEL)
    )


def read_review_design_note(
    reader: ReviewDesignNoteReader,
    brief: work_brief_models.AcceptedBrief,
    brief_ref_id: ArtifactRefId,
) -> ReviewDesignNoteContext | None:
    """Resolve the brief's optional one-line citation or the evidence available when it was accepted."""
    item_id = brief.item_id
    citations = _revision_citations(brief)
    revision = None
    if citations:
        if len(citations) != 1 or not _REVISION_NUMBER.fullmatch(citations[0]) or int(citations[0]) > 2**63 - 1:
            return ReviewDesignNoteUnavailable(
                item_id,
                "invalid-brief-reference",
                f"Brief reference {brief_ref_id} for '{item_id}' needs one valid "
                "'Design note revision: N' line in its scope. Report the ambiguous or invalid citation to the owner.",
            )
        revision = int(citations[0])
    try:
        selected = reader.select_for_review(WorkItemId(item_id), revision, brief_ref_id)
    except InvalidDesignNoteLink as error:
        return ReviewDesignNoteUnavailable(item_id, "invalid-note-metadata", str(error))
    if selected is None:
        if revision is None:
            return None
        return ReviewDesignNoteUnavailable(
            item_id,
            "missing-named-revision",
            f"Brief reference {brief_ref_id} names design note revision {revision} for '{item_id}', "
            "but that revision has no accepted reference. Ask the owner to check the exact citation.",
        )
    reference = selected.note.reference
    selection: _ReviewNoteSelection
    if revision is not None:
        selection = "named-published-after-brief" if selected.published_after_brief else "named"
    elif selected.published_after_brief:
        selection = "published-after-brief"
    else:
        selection = "available-at-brief-acceptance"
    try:
        return msgspec.convert(
            {
                "item_id": item_id,
                "note_revision": selected.note.link.note_revision,
                "artifact_ref_id": reference.artifact_ref_id,
                "selector": reference.selector,
                "sha256": reference.content_sha256,
                "size_bytes": reference.size_bytes,
                "selection": selection,
            },
            type=ReviewDesignNoteReference,
            strict=True,
        )
    except msgspec.ValidationError as error:
        return ReviewDesignNoteUnavailable(
            item_id,
            "invalid-note-metadata",
            f"Design note '{item_id}' revision {selected.note.link.note_revision} has invalid verified-read metadata "
            f"for accepted artifact {reference.artifact_ref_id}. Report the exact reference to the owner. {error}",
        )


def render_review_design_note(context: ReviewDesignNoteContext | None) -> str:
    match context:
        case None:
            return ""
        case ReviewDesignNoteUnavailable(message=message):
            return f"Advisory design note evidence is unavailable. {message}\n\n"
        case ReviewDesignNoteReference():
            return (
                f"Advisory design note for '{context.item_id}', revision {context.note_revision} "
                f"({context.selection}).\n"
                "Read the accepted bytes with pinboard_evidence_read operation artifact-start using the job's exact "
                "roots, max_batch_bytes=host-profile, and source kind=artifact with "
                f"artifact_ref_id={context.artifact_ref_id}, selector={context.selector}, "
                f"sha256={context.sha256}, size_bytes={context.size_bytes}.\n\n"
            )
        case _ as unreachable:
            assert_never(unreachable)
