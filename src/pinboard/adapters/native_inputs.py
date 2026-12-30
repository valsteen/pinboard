"""Materialize native launch inputs and report projection failures with their durable effects."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pinboard.adapters.files.artifact_projections import materialize, projection_path
from pinboard.adapters.files.errors import FileIOError
from pinboard.application.artifact_publication import ArtifactWriteCause, ArtifactWriteFailure, PublishedFailureDetails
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
type LaunchProjectionFailure = ArtifactWriteFailure | NativeInputUnavailable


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
    path = _project(work_root, publication.reference.selector, publication.encode(), ".txt")
    if not isinstance(path, _ProjectionFailure):
        return path
    if not publication.changed_surfaces:
        return path.unchanged()
    message = (
        f"{path.diagnostic()} Restore access to the named views path, inspect the attempt, "
        "and repeat the fresh producing selection."
    )
    return ArtifactWriteFailure(
        path.selector,
        ArtifactWriteCause(path.cause.code, message),
        PublishedFailureDetails(
            path.observed(),
            (),
            publication.changed_surfaces,
            (),
            publication.aggregate_scope,
            RetryDisposition.DO_NOT_RETRY,
        ),
    )
