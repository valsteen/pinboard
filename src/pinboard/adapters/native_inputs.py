"""Materialize native launch inputs and report projection failures with their durable effects."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pinboard.adapters.files.artifact_projections import materialize, projection_path
from pinboard.adapters.files.errors import FileIOError
from pinboard.application.artifact_publication import PublishedFailureDetails
from pinboard.application.candidate_snapshots import CandidateSnapshotEvidence
from pinboard.application.dispatch_models import PublishedAgentPrompt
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
    cause: FileIOError

    def observed(self) -> tuple[FailureFact, ...]:
        return (FailureFact("artifact_selector", self.selector), FailureFact("projection_path", str(self.path)))

    def diagnostic(self) -> str:
        return f"Cannot materialize the native launch input for '{self.selector}' at '{self.path}': {self.cause}."

    def unchanged(self) -> NativeInputUnavailable:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"{self.diagnostic()} Restore access to the named views path, then repeat the producing selection.",
            FailureDetails(
                observed=self.observed(),
                mismatches=(),
                retry=RetryDisposition.RETRY_SAME_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )


def _project(work_root: Path, selector: str, content: bytes, suffix: str) -> Path | _ProjectionFailure:
    try:
        return materialize(work_root, content, suffix)
    except FileIOError as error:
        return _ProjectionFailure(selector, projection_path(work_root, sha256(content).hexdigest(), suffix), error)


def project_native_prerequisite(work_root: Path, selector: str, content: bytes) -> Path | NativeInputUnavailable:
    path = _project(work_root, selector, content, ".json")
    return path.unchanged() if isinstance(path, _ProjectionFailure) else path


def project_native_snapshot(work_root: Path, evidence: CandidateSnapshotEvidence) -> Path | NativeInputUnavailable:
    """Materialize the verified original snapshot, including its whole patch."""
    return project_native_prerequisite(work_root, evidence.reference.selector, evidence.content)


def project_native_prerequisites(
    work_root: Path, inputs: tuple[tuple[str, bytes], ...]
) -> tuple[Path, ...] | NativeInputUnavailable:
    """Prepare native JSON inputs before any accepted write by the producing selection."""

    paths: list[Path] = []
    for selector, content in inputs:
        path = project_native_prerequisite(work_root, selector, content)
        if isinstance(path, DecisionFailure):
            return path
        paths.append(path)
    return tuple(paths)


def project_native_prompt(work_root: Path, publication: PublishedAgentPrompt) -> Path | LaunchProjectionFailure:
    # Publication has verified these same bytes against the accepted row in the write or exact retry.
    path = _project(work_root, publication.reference.selector, publication.encode(), ".txt")
    if not isinstance(path, _ProjectionFailure):
        return path
    if not publication.changed_surfaces:
        return path.unchanged()
    message = (
        f"{path.diagnostic()} Restore access to the named views path, inspect the attempt, "
        "and repeat the fresh producing selection. Use pinboard_evidence_read with the accepted identity to recover the prompt bytes."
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
