"""Materialize native launch inputs and report projection failures with their durable effects."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, assert_never

from pinboard.adapters.artifact_repository import available_projection_inputs
from pinboard.adapters.files.artifact_projections import materialize, projection_path
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode, FileIOError, ViewRefreshError
from pinboard.adapters.files.file_io import ensure_child_directory
from pinboard.adapters.files.views import board_view_lock
from pinboard.application.artifact_publication import PublishedFailureDetails
from pinboard.application.artifacts import PreparedArtifactIdentity
from pinboard.application.candidate_snapshots import CandidateSnapshotEvidence
from pinboard.application.dispatch_models import PublishedAgentPrompt
from pinboard.application.errors import WorkStoreError
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)

type NativeInputUnavailable = DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]


@dataclass(frozen=True, slots=True)
class NativeLaunchProjectionWarning:
    message: str
    details: PublishedFailureDetails


type LaunchProjectionFailure = NativeLaunchProjectionWarning | NativeInputUnavailable


@dataclass(frozen=True, slots=True)
class _ProjectionFailure:
    selector: str
    path: Path
    cause: ArtifactError | FileIOError | ViewRefreshError | WorkStoreError

    def observed(self) -> tuple[FailureFact, ...]:
        return (FailureFact("artifact_selector", self.selector), FailureFact("projection_path", str(self.path)))

    def diagnostic(self) -> str:
        return f"Cannot materialize the native launch input for '{self.selector}' at '{self.path}': {self.cause}."

    def recovery(self) -> tuple[str, RetryDisposition]:
        match self.cause:
            case ArtifactError():
                return "Recheck the current accepted input.", RetryDisposition.CORRECT_INPUT
            case WorkStoreError() as error:
                retry = RetryDisposition.RETRY_SAME_INPUT if error.retryable else RetryDisposition.CORRECT_INPUT
                return "Resolve the named SQLite read failure.", retry
            case FileIOError() | ViewRefreshError():
                return "Restore access to the named views path.", RetryDisposition.RETRY_SAME_INPUT
            case _ as unreachable:
                assert_never(unreachable)

    def unchanged(self) -> NativeInputUnavailable:
        recovery, retry = self.recovery()
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"{self.diagnostic()} {recovery} Then repeat the producing selection.",
            FailureDetails(
                observed=self.observed(),
                mismatches=(),
                retry=retry,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )


def _project(
    work_root: Path, inputs: tuple[tuple[str, bytes], ...], suffix: Literal[".json", ".txt"]
) -> tuple[Path, ...] | _ProjectionFailure:
    if not inputs:
        return ()
    identities = tuple(
        PreparedArtifactIdentity(selector, sha256(content).hexdigest(), len(content)) for selector, content in inputs
    )
    selected = identities[0]
    try:
        view_root = ensure_child_directory(work_root, "views")
        with board_view_lock(view_root):
            available = available_projection_inputs(work_root, tuple(value.selector for value in identities))
            for selected in identities:
                if selected not in available:
                    return _ProjectionFailure(
                        selected.selector,
                        projection_path(work_root, selected.content_sha256, suffix),
                        ArtifactError(
                            ArtifactErrorCode.ARTIFACT_PURGED, "The selected identity is no longer available."
                        ),
                    )
            paths: list[Path] = []
            for identity, (_, content) in zip(identities, inputs, strict=True):
                selected = identity
                paths.append(materialize(work_root, content, suffix))
    except (FileIOError, ViewRefreshError, WorkStoreError) as error:
        return _ProjectionFailure(selected.selector, projection_path(work_root, selected.content_sha256, suffix), error)
    return tuple(paths)


def project_native_prerequisite(work_root: Path, selector: str, content: bytes) -> Path | NativeInputUnavailable:
    result = project_native_prerequisites(work_root, ((selector, content),))
    return result if isinstance(result, DecisionFailure) else result[0]


def project_native_snapshot(work_root: Path, evidence: CandidateSnapshotEvidence) -> Path | NativeInputUnavailable:
    """Materialize the verified original snapshot, including its whole patch."""
    return project_native_prerequisite(work_root, evidence.reference.selector, evidence.content)


def project_native_prerequisites(
    work_root: Path, inputs: tuple[tuple[str, bytes], ...]
) -> tuple[Path, ...] | NativeInputUnavailable:
    """Prepare native JSON inputs before any accepted write by the producing selection."""

    result = _project(work_root, inputs, ".json")
    return result.unchanged() if isinstance(result, _ProjectionFailure) else result


def project_native_prompt(work_root: Path, publication: PublishedAgentPrompt) -> Path | LaunchProjectionFailure:
    # Publication has verified these same bytes against the accepted row in the write or exact retry.
    path = _project(work_root, ((publication.reference.selector, publication.encode()),), ".txt")
    if not isinstance(path, _ProjectionFailure):
        return path[0]
    if not publication.changed_surfaces:
        return path.unchanged()
    recovery, _ = path.recovery()
    message = (
        f"{path.diagnostic()} {recovery} Inspect the attempt and repeat the fresh producing selection. "
        "Use pinboard_evidence_read with the accepted identity to recover the prompt bytes."
    )
    accepted = publication.reference
    return NativeLaunchProjectionWarning(
        message,
        PublishedFailureDetails(
            (
                *path.observed(),
                FailureFact("artifact_ref_id", accepted.accepted_artifact_reference_id),
                FailureFact("sha256", accepted.sha256),
                FailureFact("size_bytes", accepted.size_bytes),
            ),
            (),
            publication.changed_surfaces,
            (),
            publication.aggregate_scope,
            RetryDisposition.DO_NOT_RETRY,
        ),
    )
