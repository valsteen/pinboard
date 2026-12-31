"""Read-only composition for the complete portable project export."""

import base64
from collections.abc import Mapping
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import assert_never

from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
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
from pinboard.application.artifacts import VerifiedArtifactContents
from pinboard.cli import cli_commands
from pinboard.cli.cli_output import write_json
from pinboard.cli.errors import CliEffectFailure, ExportMediaFailure
from pinboard.domain import decision_models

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
    payloads: VerifiedArtifactContents,
) -> (
    tuple[
        tuple[project_export.ProjectExportArtifactReferenceV13, ...],
        tuple[project_export.ProjectExportArtifactContent, ...],
    ]
    | ExportMediaFailure
):
    projected_references: list[project_export.ProjectExportArtifactReferenceV13] = []
    encoded_contents: list[project_export.ProjectExportArtifactContent] = []
    for reference in state.artifact_references:
        suffix = PurePosixPath(reference.selector).suffix.lower()
        media_type = MEDIA_TYPE_BY_SUFFIX.get(suffix)
        if media_type is None:
            return CliEffectFailure(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Unsupported artifact media suffix: {suffix or '<none>'}",
            )
        availability = (
            project_export.ArtifactAvailability.PURGED
            if reference.artifact_ref_id in payloads.purged
            else project_export.ArtifactAvailability.AVAILABLE
        )
        projected_references.append(
            project_export.project_artifact_reference(reference, media_type=media_type, availability=availability)
        )
        match availability:
            case project_export.ArtifactAvailability.AVAILABLE:
                encoded_contents.append(
                    _encode_artifact_content(
                        int(reference.artifact_ref_id), payloads.available[reference.artifact_ref_id]
                    )
                )
            case project_export.ArtifactAvailability.PURGED:
                continue
            case _ as unreachable:
                assert_never(unreachable)
    return tuple(projected_references), tuple(encoded_contents)


def export_project(
    _durable: DurableRoots, store: ports.ProjectExportReader, _command: cli_commands.ExportCommand
) -> work_brief_models.BriefEvidenceResult[int] | ExportMediaFailure:
    try:
        captured_state, payloads = store.read_project_export_snapshot()
    except (InvalidDesignNoteLink, ArtifactError) as error:
        return CliEffectFailure(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, str(error))
    artifacts = _read_and_encode_artifacts(captured_state, payloads)
    if isinstance(artifacts, CliEffectFailure):
        return artifacts
    projected_references, encoded_contents = artifacts
    verified_artifacts = payloads.available
    invalid_notes = design_notes.validate_notes(
        captured_state.design_notes, captured_state.artifact_references, verified_artifacts, payloads.purged
    )
    if invalid_notes:
        selector, message = invalid_notes[0]
        return CliEffectFailure(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, f"{selector}: {message}")
    archived = history_archives.verify_archives(captured_state, verified_artifacts, payloads.purged)
    if isinstance(archived, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
        return archived
    try:
        candidate_snapshots.validate_candidate_snapshot_history(
            captured_state, verified_artifacts, archived, payloads.purged
        )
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
        payloads.purged,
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
        payloads.purged,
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
