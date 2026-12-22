"""Read-only composition for the complete portable project export."""

import base64
from collections.abc import Mapping
from pathlib import PurePosixPath
from types import MappingProxyType

from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import ArtifactErrorCode
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.design_notes import InvalidDesignNoteLink
from pinboard.application import (
    cancellation,
    candidate_snapshots,
    design_notes,
    history_archives,
    lifecycle_packages,
    ports,
    project_export,
    work_brief_models,
)
from pinboard.cli import cli_commands
from pinboard.cli.cli_output import write_json
from pinboard.cli.errors import CliEffectFailure, ExportMediaFailure
from pinboard.domain import decision_models
from pinboard.domain.identifiers import ArtifactRefId

MEDIA_TYPE_BY_SUFFIX: Mapping[str, str] = MappingProxyType(
    {
        ".json": "application/json",
        ".md": "text/markdown",
        ".patch": "text/x-diff",
        ".txt": "text/plain",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
    }
)


def _encode_artifact_content(reference_id: int, value: bytes) -> project_export.ProjectExportArtifactContent:
    try:
        content = value.decode("utf-8")
    except UnicodeDecodeError:
        return project_export.ProjectExportArtifactContent(
            reference_id,
            project_export.ContentEncoding.BASE64,
            base64.b64encode(value).decode("ascii"),
        )
    return project_export.ProjectExportArtifactContent(reference_id, project_export.ContentEncoding.UTF8, content)


def _read_and_encode_artifacts(
    state: project_export.ProjectExportState,
    artifacts: ArtifactRepository,
) -> (
    tuple[
        tuple[project_export.ProjectExportArtifactReferenceV11, ...],
        tuple[project_export.ProjectExportArtifactContent, ...],
        Mapping[ArtifactRefId, bytes],
    ]
    | ExportMediaFailure
):
    projected_references: list[project_export.ProjectExportArtifactReferenceV11] = []
    encoded_contents: list[project_export.ProjectExportArtifactContent] = []
    verified_artifacts: dict[ArtifactRefId, bytes] = {}
    for reference in state.artifact_references:
        suffix = PurePosixPath(reference.selector).suffix.lower()
        media_type = MEDIA_TYPE_BY_SUFFIX.get(suffix)
        if media_type is None:
            return CliEffectFailure(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Unsupported artifact media suffix: {suffix or '<none>'}",
            )
        verified_bytes = artifacts.read(reference)
        verified_artifacts[reference.artifact_ref_id] = verified_bytes
        projected_references.append(project_export.project_artifact_reference(reference, media_type=media_type))
        encoded_contents.append(_encode_artifact_content(int(reference.artifact_ref_id), verified_bytes))
    return tuple(projected_references), tuple(encoded_contents), MappingProxyType(verified_artifacts)


def export_project(
    durable: DurableRoots, store: ports.ProjectExportReader, _command: cli_commands.ExportCommand
) -> work_brief_models.BriefEvidenceResult[int] | ExportMediaFailure:
    try:
        captured_state = project_export.merge_project_export_batches(store.read_project_export_batches())
    except InvalidDesignNoteLink as error:
        return CliEffectFailure(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, str(error))
    artifact_repository = ArtifactRepository(durable)
    artifacts = _read_and_encode_artifacts(captured_state, artifact_repository)
    if isinstance(artifacts, CliEffectFailure):
        return artifacts
    projected_references, encoded_contents, verified_artifacts = artifacts
    invalid_notes = design_notes.validate_notes(
        captured_state.design_notes, captured_state.artifact_references, verified_artifacts
    )
    if invalid_notes:
        selector, message = invalid_notes[0]
        return CliEffectFailure(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, f"{selector}: {message}")
    archived = history_archives.verify_archives(captured_state, verified_artifacts)
    if isinstance(archived, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
        return archived
    try:
        candidate_snapshots.validate_candidate_snapshot_history(captured_state, verified_artifacts, archived)
    except ValueError as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.BRIEF_INVALID,
            str(error),
        )
    checkpoint_packages = lifecycle_packages.validate_checkpoint_review_packages(
        captured_state.lifecycle,
        captured_state.artifact_references,
        captured_state.transition_receipts,
        verified_artifacts,
        archived,
    )
    if isinstance(checkpoint_packages, work_brief_models.ReviewEvidenceFailure):
        return checkpoint_packages
    completion_packages = lifecycle_packages.validate_completion_review_packages(
        captured_state.lifecycle,
        captured_state.artifact_references,
        captured_state.transition_receipts,
        verified_artifacts,
        checkpoint_packages,
        archived,
    )
    if isinstance(completion_packages, work_brief_models.ReviewEvidenceFailure):
        return completion_packages
    for receipt in captured_state.transition_receipts:
        if (
            receipt.action_kind == decision_models.ActionKind.CANCEL
            and (message := cancellation.receipt_failure(receipt)) is not None
        ):
            return work_brief_models.ReviewEvidenceFailure(
                work_brief_models.ReviewEvidenceErrorCode.PACKAGE_PROVENANCE_INVALID, message
            )
    portable_package = project_export.project_export_from_state(
        captured_state,
        projected_references,
        encoded_contents,
        checkpoint_packages,
        completion_packages,
    )
    write_json(portable_package)
    return 0
