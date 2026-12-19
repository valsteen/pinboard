"""Advance v18 to sqlite-v19 with explicit brief derivations, brief-review bindings, and native refresh-base indexing."""

import hashlib
import sqlite3
from functools import partial
from pathlib import Path

import msgspec

from pinboard.adapters.sqlite import brief_lineage, database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database
from pinboard.adapters.sqlite.state import read_compatibility_state
from pinboard.application import work_brief_compatibility_models, work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId


class _RefreshReceiptRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: HistoryId
    project_revision: int
    attempt_id: AttemptId


class _BriefArtifactRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    attempt_id: AttemptId
    artifact_revision: int
    relative_path: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int


class _EvidenceArtifactRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    artifact_key: str
    relative_path: str
    content_sha256: str
    size_bytes: int


def _read_verified_artifact(work_root: Path, relative_path: str, content_sha256: str, size_bytes: int) -> bytes:
    path = work_root / relative_path
    try:
        data = path.read_bytes()
    except OSError as error:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Migration cannot read accepted artifact '{relative_path}': {error}",
        ) from error
    if len(data) != size_bytes or hashlib.sha256(data).hexdigest() != content_sha256:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Accepted artifact '{relative_path}' does not match its recorded size or digest.",
        )
    return data


def _backfill_brief_derivations(connection: sqlite3.Connection) -> dict[ArtifactRefId, ArtifactRefId]:
    """Backfill brief_derivations from refresh-base transition receipts and return child -> parent map."""
    rows = connection.execute(
        """SELECT history_id, project_revision, subject_id AS attempt_id
           FROM transition_history
           WHERE action_kind = 'refresh-base'
           ORDER BY history_id ASC"""
    ).fetchall()
    parent_by_brief: dict[ArtifactRefId, ArtifactRefId] = {}
    for row in rows:
        receipt = database.decode_row(row, _RefreshReceiptRow)
        derived_row = connection.execute(
            """SELECT artifact_ref_id, artifact_key AS attempt_id, artifact_revision,
                      relative_path, content_sha256, size_bytes, accepted_revision
               FROM artifact_refs
               WHERE kind = 'brief' AND artifact_key = ? AND accepted_revision = ?""",
            (receipt.attempt_id, receipt.project_revision),
        ).fetchone()
        if derived_row is None:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Refresh-base receipt {int(receipt.history_id)} for '{receipt.attempt_id}' has no brief artifact.",
            )
        derived = database.decode_row(derived_row, _BriefArtifactRow)
        if derived.artifact_revision < 2:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Refresh-base brief revision {derived.artifact_revision} for '{receipt.attempt_id}' has no parent.",
            )
        parent_row = connection.execute(
            """SELECT artifact_ref_id, artifact_key AS attempt_id, artifact_revision,
                      relative_path, content_sha256, size_bytes, accepted_revision
               FROM artifact_refs
               WHERE kind = 'brief' AND artifact_key = ? AND artifact_revision = ?""",
            (receipt.attempt_id, derived.artifact_revision - 1),
        ).fetchone()
        if parent_row is None:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Refresh-base brief revision {derived.artifact_revision} for '{receipt.attempt_id}' is missing parent "
                f"revision {derived.artifact_revision - 1}.",
            )
        parent = database.decode_row(parent_row, _BriefArtifactRow)
        brief_lineage.insert_brief_derivation(
            connection,
            work_models.BriefDerivation(
                derived.artifact_ref_id,
                parent.artifact_ref_id,
                receipt.attempt_id,
                receipt.history_id,
            ),
        )
        parent_by_brief[derived.artifact_ref_id] = parent.artifact_ref_id
    return parent_by_brief


def _nested_schema_tag(raw: msgspec.Raw | None) -> str | None:
    if raw is None:
        return None
    try:
        nested = msgspec.json.decode(raw, type=dict[str, msgspec.Raw])
        raw_schema = nested.get("schema")
        return None if raw_schema is None else msgspec.json.decode(raw_schema, type=str)
    except msgspec.DecodeError:
        return None


def _extract_correction_contract_review(data: bytes, relative_path: str) -> work_brief_models.WorkBriefReview | None:
    try:
        envelope = msgspec.json.decode(data, type=dict[str, msgspec.Raw])
    except msgspec.DecodeError as error:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Brief-review evidence artifact '{relative_path}' is corrupt JSON: {error}",
        ) from error
    raw_schema = envelope.get("schema")
    if raw_schema is None:
        return None
    try:
        schema = msgspec.json.decode(raw_schema, type=str)
    except msgspec.DecodeError:
        return None
    if schema == "pinboard-correction-source-review/v1":
        if _nested_schema_tag(envelope.get("contract_review")) == "pinboard-work-brief-review/v2":
            decoded_historical = work_brief_compatibility_models.decode_canonical_historical_correction_source_review(
                data
            )
            if isinstance(decoded_historical, work_brief_models.WorkBriefFailure):
                raise StorageError(
                    StorageErrorCode.INVALID_STATE,
                    f"Historical correction source review artifact '{relative_path}' is invalid: "
                    f"{decoded_historical.message}",
                )
            return None
        try:
            review = msgspec.json.decode(data, type=work_brief_models.CorrectionSourceReview, strict=True)
        except (msgspec.DecodeError, ValueError) as error:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Correction source review artifact '{relative_path}' is invalid: {error}",
            ) from error
        return review.contract_review
    if schema == "pinboard-current-correction-source-review/v1":
        try:
            current = msgspec.json.decode(data, type=work_brief_models.CurrentCorrectionReview, strict=True)
        except (msgspec.DecodeError, ValueError) as error:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Current correction source review artifact '{relative_path}' is invalid: {error}",
            ) from error
        if isinstance(current, work_brief_models.CurrentCrossBoundaryCorrectionReview):
            return current.source_review.contract_review
    return None


def _try_bind_direct_review(
    connection: sqlite3.Connection,
    work_root: Path,
    brief_row: _BriefArtifactRow,
    brief: work_briefs.HistoricalWorkBriefValue,
) -> work_models.BriefReviewBinding | None:
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return None
    if not isinstance(
        brief.checkpoint,
        (work_brief_models.CrossBoundaryCheckpoint, work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint),
    ):
        return None
    if isinstance(brief, work_brief_compatibility_models.HistoricalWorkBriefV2):
        review_key_sha256 = hashlib.sha256(work_briefs.canonical_checkpoint_bytes(brief.checkpoint)).hexdigest()
    else:
        review_key_sha256 = work_briefs.ready_review_key_sha256(brief)
    direct_key = f"{brief_row.attempt_id}-brief-review-{review_key_sha256}"
    evidence_row = connection.execute(
        """SELECT artifact_ref_id, artifact_key, relative_path, content_sha256, size_bytes
           FROM artifact_refs
           WHERE kind = 'evidence' AND artifact_key = ? AND artifact_revision = 1""",
        (direct_key,),
    ).fetchone()
    if evidence_row is None:
        return None
    evidence = database.decode_row(evidence_row, _EvidenceArtifactRow)
    review_bytes = _read_verified_artifact(
        work_root, evidence.relative_path, evidence.content_sha256, evidence.size_bytes
    )
    if isinstance(brief, work_brief_compatibility_models.HistoricalWorkBriefV2):
        historical = work_brief_compatibility_models.decode_canonical_historical_work_brief_review(review_bytes)
        if isinstance(historical, work_brief_models.WorkBriefFailure):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Historical brief review '{evidence.relative_path}' is invalid: {historical.message}",
            )
    else:
        decoded = work_briefs.decode_canonical_work_brief_review(review_bytes)
        if isinstance(decoded, work_brief_models.WorkBriefFailure):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Accepted brief review '{evidence.relative_path}' is invalid: {decoded.message}",
            )
        if (failure := work_briefs.validate_work_brief_review(decoded, brief)) is not None:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Accepted brief review '{evidence.relative_path}' is not ready: {failure.message}",
            )
    return work_models.BriefReviewBinding(
        brief_row.artifact_ref_id,
        brief_row.attempt_id,
        evidence.artifact_ref_id,
        brief_row.artifact_ref_id,
        work_models.BriefReviewBindingKind.DIRECT,
    )


def _try_bind_correction_review(
    connection: sqlite3.Connection,
    work_root: Path,
    brief_row: _BriefArtifactRow,
    brief: work_briefs.HistoricalWorkBriefValue,
) -> work_models.BriefReviewBinding | None:
    if isinstance(
        brief,
        (work_brief_models.SmallWorkBrief, work_brief_compatibility_models.HistoricalWorkBriefV2),
    ):
        return None
    if not isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        return None
    rows = connection.execute(
        """SELECT DISTINCT ref.artifact_ref_id, ref.artifact_key, ref.relative_path,
                           ref.content_sha256, ref.size_bytes
           FROM artifact_ownership AS ownership
           JOIN artifact_refs AS ref ON ref.artifact_ref_id = ownership.artifact_ref_id
           WHERE ownership.attempt_id = ?
             AND ref.kind = 'evidence'
             AND ref.artifact_key GLOB ?
             AND ref.artifact_key NOT GLOB '*-rejected-*'
           ORDER BY ref.accepted_revision DESC, ref.artifact_ref_id DESC""",
        (brief_row.attempt_id, f"{brief_row.attempt_id}-brief-review-*"),
    ).fetchall()
    for row in rows:
        evidence = database.decode_row(row, _EvidenceArtifactRow)
        review_bytes = _read_verified_artifact(
            work_root, evidence.relative_path, evidence.content_sha256, evidence.size_bytes
        )
        contract_review = _extract_correction_contract_review(review_bytes, evidence.relative_path)
        if contract_review is not None and work_briefs.validate_work_brief_review(contract_review, brief) is None:
            return work_models.BriefReviewBinding(
                brief_row.artifact_ref_id,
                brief_row.attempt_id,
                evidence.artifact_ref_id,
                brief_row.artifact_ref_id,
                work_models.BriefReviewBindingKind.MIGRATED_CORRECTION,
            )
    return None


def _checkpoint_and_authority_digests(
    brief: work_briefs.HistoricalWorkBriefValue,
) -> tuple[str, str] | None:
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return None
    if not isinstance(
        brief.checkpoint,
        (work_brief_models.CrossBoundaryCheckpoint, work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint),
    ):
        return None
    return (
        hashlib.sha256(work_briefs.canonical_checkpoint_bytes(brief.checkpoint)).hexdigest(),
        hashlib.sha256(
            work_briefs.canonical_reviewed_authority_set_bytes(brief.checkpoint.reviewed_authorities)
        ).hexdigest(),
    )


def _backfill_brief_review_bindings(
    connection: sqlite3.Connection,
    work_root: Path | None,
    parent_by_brief: dict[ArtifactRefId, ArtifactRefId],
) -> None:
    if work_root is None:
        return
    rows = connection.execute(
        """SELECT ref.artifact_ref_id, ref.artifact_key AS attempt_id, ref.artifact_revision,
                  ref.relative_path, ref.content_sha256, ref.size_bytes, ref.accepted_revision
           FROM artifact_refs AS ref
           JOIN attempts AS attempt ON attempt.attempt_id = ref.artifact_key
           WHERE ref.kind = 'brief'
           ORDER BY ref.artifact_key ASC, ref.artifact_revision ASC"""
    ).fetchall()
    if not rows:
        return
    if not (work_root / "artifacts").is_dir():
        return
    decoded_briefs: dict[ArtifactRefId, work_briefs.HistoricalWorkBriefValue] = {}
    bindings: dict[ArtifactRefId, work_models.BriefReviewBinding] = {}
    for row in rows:
        brief_row = database.decode_row(row, _BriefArtifactRow)
        brief_bytes = _read_verified_artifact(
            work_root, brief_row.relative_path, brief_row.content_sha256, brief_row.size_bytes
        )
        decoded = work_briefs.decode_canonical_historical_work_brief(brief_bytes)
        if isinstance(decoded, work_brief_models.WorkBriefFailure):
            continue
        decoded_briefs[brief_row.artifact_ref_id] = decoded
        binding = _try_bind_direct_review(connection, work_root, brief_row, decoded)
        if binding is None:
            binding = _try_bind_correction_review(connection, work_root, brief_row, decoded)
        if binding is None and (parent_id := parent_by_brief.get(brief_row.artifact_ref_id)) is not None:
            parent_binding = bindings.get(parent_id)
            reviewed_brief = (
                None if parent_binding is None else decoded_briefs.get(parent_binding.reviewed_brief_artifact_ref_id)
            )
            if (
                parent_binding is not None
                and reviewed_brief is not None
                and _checkpoint_and_authority_digests(decoded) is not None
                and _checkpoint_and_authority_digests(decoded) == _checkpoint_and_authority_digests(reviewed_brief)
            ):
                binding = work_models.BriefReviewBinding(
                    brief_row.artifact_ref_id,
                    brief_row.attempt_id,
                    parent_binding.review_artifact_ref_id,
                    parent_binding.reviewed_brief_artifact_ref_id,
                    work_models.BriefReviewBindingKind.MIGRATED_CORRECTION
                    if parent_binding.binding_kind == work_models.BriefReviewBindingKind.MIGRATED_CORRECTION
                    else work_models.BriefReviewBindingKind.CARRIED,
                )
        if binding is not None:
            brief_lineage.upsert_brief_review_binding(connection, binding)
            bindings[brief_row.artifact_ref_id] = binding


def upgrade_v18_connection(
    connection: sqlite3.Connection,
    expected_postimage: str | None,
    *,
    work_root: Path | None = None,
) -> bool:
    """Install explicit brief-lineage tables, native refresh-base indexing, and advance to v19 in one transaction."""
    connection.row_factory = sqlite3.Row
    with database.write_transaction(connection):
        if database._read_pinboard_schema_version(connection) == 19:
            database._verify_v19_schema(connection)
            return False
        database._verify_v18_schema(connection)
        database.verify_database_integrity(connection)
        statements = {name: sql for _, name, _, sql in database._build_v19_schema_signature()}
        connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v18")
        connection.execute("DROP INDEX review_basis_history_by_subject")
        for name in (
            "project_meta",
            "review_basis_history_by_subject",
            "brief_derivations",
            "brief_derivations_by_attempt",
            "brief_review_bindings",
            "brief_review_bindings_by_attempt",
        ):
            statement = statements[name]
            assert statement is not None
            connection.execute(statement)
        connection.execute(
            """INSERT INTO project_meta
               SELECT singleton, application, 19, revision, host_epoch, created_at, updated_at
               FROM project_meta_v18"""
        )
        connection.execute("DROP TABLE project_meta_v18")
        parent_by_brief = _backfill_brief_derivations(connection)
        _backfill_brief_review_bindings(connection, work_root, parent_by_brief)
        database._verify_v19_schema(connection)
        database.verify_database_integrity(connection)
        read_compatibility_state(connection)
        if (
            expected_postimage is not None
            and migration_database.schema_logical_digest(connection) != expected_postimage
        ):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                "Brief-lineage migration differs from its preview. The v18 board is unchanged.",
            )
    return True


def inspect_v18_migration(path: Path) -> tuple[str, str]:
    """Predict the exact v19 postimage without changing the selected ledger."""
    return migration_database.inspect_label_free_migration(
        path, partial(upgrade_v18_connection, work_root=path.parent), "v18"
    )


def migrate_v18_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        return upgrade_v18_connection(connection, expected_postimage, work_root=path.parent)
