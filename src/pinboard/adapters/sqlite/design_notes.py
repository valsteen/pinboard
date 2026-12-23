"""Item-scoped design-note reads and atomic acceptance of an immutable note and its item binding."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from pinboard.adapters.files.artifacts import ArtifactRepository, OccupiedArtifactRevision, read_reference
from pinboard.adapters.files.errors import ArtifactError
from pinboard.adapters.sqlite import artifacts, database, lifecycle
from pinboard.adapters.sqlite.errors import (
    SQLiteReadOnlyError,
    SQLiteSchemaError,
    SQLiteWalRecoveryRequired,
    SQLiteWriteUnconfirmed,
    StorageError,
    StorageErrorCode,
)
from pinboard.adapters.sqlite.models import OpenMode, ProjectRevisionRow
from pinboard.application import design_note_publication, design_notes, stored_state
from pinboard.application.artifact_publication import ArtifactWriteFailure
from pinboard.application.artifacts import ArtifactPublication, NewArtifact
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, WorkItemId

_LINK_ROWS = """SELECT item_id, note_revision, artifact_ref_id, artifact_kind, definition_revision, definition_digest,
                       observed_base_revision,
                       EXISTS (
                           SELECT 1 FROM work_items AS item WHERE item.item_id = note.item_id
                       ) AS item_exists,
                       EXISTS (
                           SELECT 1 FROM work_item_definition_revisions AS definition
                           WHERE definition.item_id = note.item_id
                             AND definition.definition_revision = note.definition_revision
                             AND definition.definition_digest = note.definition_digest
                       ) AS definition_exists
                FROM item_design_notes AS note"""


class _LinkRow(design_notes.DesignNoteLink, frozen=True, forbid_unknown_fields=True):
    artifact_kind: Literal["design"]
    item_exists: Literal[0, 1]
    definition_exists: Literal[0, 1]


@dataclass(frozen=True, slots=True)
class SelectedNote:
    link: design_notes.DesignNoteLink
    reference: stored_state.ArtifactReference


@dataclass(frozen=True, slots=True)
class SelectedReviewNote:
    note: SelectedNote
    published_after_brief: bool


@dataclass(frozen=True, slots=True)
class MissingItem:
    item_id: WorkItemId


@dataclass(frozen=True, slots=True)
class NoteSelection:
    note: SelectedNote | None
    current_pin: design_notes.DefinitionPin | None


@dataclass(frozen=True, slots=True)
class Publication:
    note: design_notes.DesignNoteMetadata
    committed_revision: int
    artifact_created: bool


@dataclass(frozen=True, slots=True)
class PublicationRefused:
    code: Literal["item-not-found", "definition-changed", "publication-failed"]
    message: str
    current_pin: design_notes.DefinitionPin | None


@dataclass(frozen=True, slots=True)
class UnacceptedArtifact:
    selector: str
    message: str


@dataclass(frozen=True, slots=True)
class PublicationUnconfirmed:
    selector: str
    message: str
    artifact_created: bool


type PublicationResult = Publication | PublicationRefused | UnacceptedArtifact | PublicationUnconfirmed


class InvalidDesignNoteLink(StorageError):
    """A selected SQLite note row or one of its required relations is invalid."""

    def __init__(self, row: sqlite3.Row, reason: str) -> None:
        super().__init__(
            StorageErrorCode.INVALID_STATE,
            f"Design note '{row['item_id']}' revision {row['note_revision']} {reason} "
            "Preserve the ledger and report this exact item and note revision for diagnosis.",
        )


def _decode_link(row: sqlite3.Row) -> design_notes.DesignNoteLink:
    """Decode a note link and check its item and exact definition."""
    try:
        link = database.decode_row(row, _LinkRow)
    except StorageError as error:
        raise InvalidDesignNoteLink(row, f"has an invalid stored link. {error}") from error
    if link.item_exists == 0:
        raise InvalidDesignNoteLink(row, "is missing its owning item.")
    if link.definition_exists == 0:
        raise InvalidDesignNoteLink(
            row,
            f"is missing its historical definition revision {link.definition_revision} "
            f"with digest {link.definition_digest}.",
        )
    return design_notes.DesignNoteLink(
        link.item_id,
        link.note_revision,
        link.artifact_ref_id,
        link.definition_revision,
        link.definition_digest,
        link.observed_base_revision,
    )


def _publish_available_revision(
    repository: ArtifactRepository, planned: NewArtifact
) -> ArtifactPublication | ArtifactWriteFailure:
    """Skip occupied immutable revisions while the item writer holds the ledger transaction."""
    while True:
        try:
            return repository.publish(planned)
        except OccupiedArtifactRevision:
            planned = replace(planned, revision=planned.revision + 1)


def read_all(connection: sqlite3.Connection) -> tuple[design_notes.DesignNoteLink, ...]:
    rows = tuple(connection.execute(f"{_LINK_ROWS} ORDER BY item_id, note_revision"))
    return tuple(value.link for value in _bind_selected(connection, rows))


def _select(connection: sqlite3.Connection, item_id: WorkItemId, revision: int | None) -> SelectedNote | None:
    if revision is None:
        row = connection.execute(
            f"{_LINK_ROWS} WHERE item_id = ? ORDER BY note_revision DESC LIMIT 1",
            (item_id,),
        ).fetchone()
    else:
        row = connection.execute(
            f"{_LINK_ROWS} WHERE item_id = ? AND note_revision = ?",
            (item_id, revision),
        ).fetchone()
    if row is None:
        return None
    return _bind_selected(connection, (row,))[0]


def _bind_selected(connection: sqlite3.Connection, rows: tuple[sqlite3.Row, ...]) -> tuple[SelectedNote, ...]:
    """Check every selected relation before generic database or artifact reads can lose the note identity."""
    links = tuple(_decode_link(row) for row in rows)
    artifact_ids = tuple(link.artifact_ref_id for link in links)
    references = {
        ArtifactRefId(int(row["artifact_ref_id"])): row
        for row in artifacts.read_artifact_reference_rows(connection, artifact_ids)
    }
    attempt_owned = {
        ArtifactRefId(int(row["artifact_ref_id"]))
        for row in database.select_by_ids(
            connection,
            "SELECT DISTINCT artifact_ref_id FROM artifact_ownership WHERE artifact_ref_id IN ({ids})",
            artifact_ids,
        )
    }
    selected: list[SelectedNote] = []
    for row, link in zip(rows, links, strict=True):
        artifact_row = references.get(link.artifact_ref_id)
        if artifact_row is None:
            raise InvalidDesignNoteLink(row, f"is missing its accepted artifact reference {link.artifact_ref_id}.")
        if link.artifact_ref_id in attempt_owned:
            raise InvalidDesignNoteLink(row, f"has attempt ownership for artifact reference {link.artifact_ref_id}.")
        try:
            reference = artifacts.decode_reference_row(artifact_row)
        except StorageError as error:
            raise InvalidDesignNoteLink(row, f"has an invalid accepted artifact reference. {error}") from error
        if not design_notes.reference_matches(link, reference):
            raise InvalidDesignNoteLink(row, f"has a mismatched artifact reference {link.artifact_ref_id}.")
        selected.append(SelectedNote(link, reference))
    return tuple(selected)


def read_latest_metadata(
    connection: sqlite3.Connection, item_ids: tuple[WorkItemId, ...]
) -> dict[WorkItemId, design_notes.DesignNoteMetadata]:
    """Select the latest note per requested item using its revision index, in one batch."""
    rows = database.select_by_ids(
        connection,
        f"""{_LINK_ROWS}
                WHERE (item_id, note_revision) IN (
                    SELECT selected.item_id, (
                        SELECT note_revision FROM item_design_notes
                        WHERE item_id = selected.item_id ORDER BY note_revision DESC LIMIT 1
                    )
                    FROM work_items AS selected WHERE selected.item_id IN ({{ids}})
                )""",
        item_ids,
    )
    return {
        value.link.item_id: design_notes.metadata(value.link, value.reference)
        for value in _bind_selected(connection, rows)
    }


def _definition_pin(definition: stored_state.ItemDefinitionRevision | None) -> design_notes.DefinitionPin | None:
    return None if definition is None else design_notes.DefinitionPin(definition.revision, definition.digest)


def _item_exists(connection: sqlite3.Connection, item_id: WorkItemId) -> bool:
    return connection.execute("SELECT 1 FROM work_items WHERE item_id = ?", (item_id,)).fetchone() is not None


def select_for_review(
    connection: sqlite3.Connection, item_id: WorkItemId, revision: int | None, brief_ref_id: ArtifactRefId
) -> SelectedReviewNote | None:
    """Read the selected note and its timing relative to the brief in the caller's SQLite snapshot."""
    brief_row = connection.execute(
        "SELECT accepted_revision AS revision FROM artifact_refs WHERE artifact_ref_id = ? AND kind = 'brief'",
        (brief_ref_id,),
    ).fetchone()
    if brief_row is None:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Accepted brief reference {brief_ref_id} is unavailable for '{item_id}'. Report the exact reference to the owner.",
        )
    brief_revision = database.decode_row(brief_row, ProjectRevisionRow).revision
    if revision is not None:
        selected = _select(connection, item_id, revision)
    else:
        row = connection.execute(
            f"""{_LINK_ROWS}
                WHERE item_id = :item_id AND note_revision = COALESCE(
                    (SELECT history.note_revision
                     FROM item_design_notes AS history
                     LEFT JOIN artifact_refs AS reference USING (artifact_ref_id)
                     WHERE history.item_id = :item_id
                       AND (reference.accepted_revision <= :brief_revision OR reference.artifact_ref_id IS NULL)
                     ORDER BY history.note_revision DESC LIMIT 1),
                    (SELECT latest.note_revision FROM item_design_notes AS latest
                     WHERE latest.item_id = :item_id ORDER BY latest.note_revision DESC LIMIT 1)
                )""",
            {"item_id": item_id, "brief_revision": brief_revision},
        ).fetchone()
        selected = None if row is None else _bind_selected(connection, (row,))[0]
    if selected is None:
        return None
    return SelectedReviewNote(selected, selected.reference.accepted_revision > brief_revision)


@dataclass(frozen=True, slots=True)
class SQLiteDesignNotes:
    path: Path

    def select_for_review(
        self, item_id: WorkItemId, revision: int | None, brief_ref_id: ArtifactRefId
    ) -> SelectedReviewNote | None:
        with (
            closing(database.open_database(self.path, OpenMode.READ_ONLY)) as connection,
            database.read_operation(connection),
        ):
            return select_for_review(connection, item_id, revision, brief_ref_id)

    def read(self, item_id: WorkItemId, revision: int | None) -> NoteSelection | MissingItem:
        with (
            closing(database.open_database(self.path, OpenMode.READ_ONLY)) as connection,
            database.read_operation(connection),
        ):
            if not _item_exists(connection, item_id):
                return MissingItem(item_id)
            selected = _select(connection, item_id, revision)
            definition = lifecycle.read_item_definition(connection, item_id)
            return NoteSelection(selected, _definition_pin(definition.definition))

    def history(
        self, item_id: WorkItemId, limit: int, before_revision: int | None
    ) -> tuple[design_notes.DesignNoteMetadata, ...] | MissingItem:
        with (
            closing(database.open_database(self.path, OpenMode.READ_ONLY)) as connection,
            database.read_operation(connection),
        ):
            if not _item_exists(connection, item_id):
                return MissingItem(item_id)
            rows = connection.execute(
                f"""{_LINK_ROWS}
                    WHERE item_id = ? AND (? IS NULL OR note_revision < ?)
                    ORDER BY note_revision DESC LIMIT ?""",
                (item_id, before_revision, before_revision, limit),
            )
            return tuple(
                design_notes.metadata(value.link, value.reference) for value in _bind_selected(connection, tuple(rows))
            )

    def publish(
        self, artifact_repository: ArtifactRepository, item_id: WorkItemId, note: design_notes.DesignNote, now: datetime
    ) -> PublicationResult:
        """Hold the item pin and next note revision through filesystem publish and ledger commit.

        Immutable bytes can become visible before SQLite accepts the link. Report that specific
        partial effect, including on commit failure, so an operator can diagnose it.
        """
        published: ArtifactPublication | None = None
        try:
            with (
                closing(database.open_database(self.path, OpenMode.READ_WRITE)) as connection,
                database.write_transaction(connection),
            ):
                definition = lifecycle.read_item_definition(connection, item_id)
                if definition.item_subject_revision is None:
                    return PublicationRefused("item-not-found", f"Item '{item_id}' is absent.", None)
                latest = _select(connection, item_id, None)
                planned = design_note_publication.prepare_publication(
                    item_id,
                    _definition_pin(definition.definition),
                    0 if latest is None else latest.link.note_revision,
                    note,
                )
                if isinstance(planned, design_note_publication.DefinitionChanged):
                    return PublicationRefused(
                        "definition-changed",
                        f"Item '{item_id}' does not have the requested definition pin.",
                        planned.current_pin,
                    )
                pin = note.definition_pin
                write = _publish_available_revision(artifact_repository, planned)
                if isinstance(write, ArtifactWriteFailure):
                    return UnacceptedArtifact(write.selector, str(write.cause))
                published = write
                revision = published.reference.revision
                data = read_reference(artifact_repository.work_root, published.reference)
                accepted = artifacts.accept_artifact_reference(connection, published.reference, now, None)
                if isinstance(accepted, DecisionFailure):
                    connection.rollback()
                    if published.created:
                        return UnacceptedArtifact(published.reference.selector, accepted.message)
                    return PublicationRefused("publication-failed", accepted.message, None)
                if not accepted.ledger_changed:
                    raise StorageError(
                        StorageErrorCode.INVARIANT_VIOLATION, "The next design note already has an accepted reference."
                    )
                reference = accepted.reference
                link = design_notes.DesignNoteLink(
                    item_id, revision, reference.artifact_ref_id, pin.revision, pin.digest, note.observed_base_revision
                )
                connection.execute(
                    """INSERT INTO item_design_notes
                       (item_id, note_revision, artifact_ref_id, artifact_kind, definition_revision,
                        definition_digest, observed_base_revision)
                       VALUES (?, ?, ?, 'design', ?, ?, ?)""",
                    (
                        link.item_id,
                        link.note_revision,
                        link.artifact_ref_id,
                        link.definition_revision,
                        link.definition_digest,
                        link.observed_base_revision,
                    ),
                )
                observed = _select(connection, item_id, revision)
                if observed != SelectedNote(link, reference) or data != planned.content:
                    raise StorageError(
                        StorageErrorCode.INVARIANT_VIOLATION, "The accepted design note did not reload exactly."
                    )
                return Publication(
                    design_notes.metadata(link, reference), reference.accepted_revision, published.created
                )
        except SQLiteSchemaError, SQLiteReadOnlyError, SQLiteWalRecoveryRequired:
            raise
        except (StorageError, ArtifactError, ValueError) as error:
            if published is not None and isinstance(error, SQLiteWriteUnconfirmed):
                return PublicationUnconfirmed(published.reference.selector, str(error), published.created)
            if published is not None and published.created:
                return UnacceptedArtifact(published.reference.selector, str(error))
            return PublicationRefused("publication-failed", str(error), None)
