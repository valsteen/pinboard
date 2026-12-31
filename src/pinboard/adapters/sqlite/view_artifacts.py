"""Read selected board and generated-view artifacts on an existing SQLite snapshot."""

import sqlite3
from dataclasses import dataclass

from pinboard.adapters.artifact_repository import SnapshotArtifactReader
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite.artifact_blobs import read_selected_blob_results, read_selected_contents
from pinboard.adapters.sqlite.artifacts import decode_reference_rows, read_artifact_references_by_ids
from pinboard.adapters.sqlite.database import select_by_ids
from pinboard.application import query_models, stored_state
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId


def read_generated_view_snapshot(
    connection: sqlite3.Connection, facts: query_models.GeneratedViewFacts
) -> query_models.GeneratedViewSnapshot:
    reference_ids: dict[ArtifactRefId, None] = {}
    live_ids: set[ArtifactRefId] = set()
    for selected_item in facts.items:
        if selected_item.design_note is not None:
            identity = selected_item.design_note.artifact_ref_id
            reference_ids[identity] = None
            if stored_state.prerequisite_outcome(selected_item.work_item.state) == work_models.PrerequisiteOutcome.LIVE:
                live_ids.add(identity)
    for selected in facts.attempts:
        attempt_ids = [selected.attempt.brief_artifact_ref_id]
        if selected.archive is not None:
            certificate, original = selected.archive
            attempt_ids.append(certificate.artifact_ref_id)
            attempt_ids.extend(source.artifact_ref_id for source in original.artifact_references)
        reference_ids.update(dict.fromkeys(attempt_ids))
        if (
            selected.attempt.state != work_models.AttemptState.DONE
            or stored_state.prerequisite_outcome(selected.item_state) == work_models.PrerequisiteOutcome.LIVE
        ):
            live_ids.update(attempt_ids)
    references = tuple(read_artifact_references_by_ids(connection, tuple(reference_ids)).values())
    payloads = read_selected_contents(connection, references)
    if wrongly_purged := payloads.purged & live_ids:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifacts {sorted(wrongly_purged)} are required by the selected live work and cannot be purged.",
        )
    return query_models.GeneratedViewSnapshot(facts, references, payloads)


@dataclass(frozen=True, slots=True)
class BoardEvidenceReader:
    connection: sqlite3.Connection
    payloads: dict[ArtifactRefId, bytes | ArtifactError]

    def read_candidate_review_references(self, keys: tuple[str, ...]) -> dict[str, stored_state.ArtifactReference]:
        rows = select_by_ids(
            self.connection,
            """SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                      relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
               FROM artifact_refs
               WHERE kind = 'evidence' AND artifact_key IN ({ids}) AND artifact_revision = 1""",
            keys,
        )
        return {reference.key: reference for reference in decode_reference_rows(self.connection, rows)}

    def read_blob_results(
        self, references: tuple[stored_state.ArtifactReference, ...]
    ) -> dict[ArtifactRefId, bytes | ArtifactError]:
        """Reuse only results selected within this board snapshot."""
        self.payloads.update(
            read_selected_blob_results(
                self.connection,
                tuple(reference for reference in references if reference.artifact_ref_id not in self.payloads),
            )
        )
        return {reference.artifact_ref_id: self.payloads[reference.artifact_ref_id] for reference in references}

    def read_artifacts(self, references: tuple[stored_state.ArtifactReference, ...]) -> SnapshotArtifactReader:
        return SnapshotArtifactReader.from_references(references, self.read_blob_results(references))
