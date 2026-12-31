"""Write disposable native input files in the generated-view tree."""

import re
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import (
    ArtifactAvailabilityAccess,
    artifact_availability_lock,
    atomic_replace,
    contained_directory,
    ensure_child_directory,
    remove_replaceable_file,
)

_DIRECTORY = "artifact-inputs"
_SUFFIXES = (".json", ".txt")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def projection_path(work_root: Path, digest: str, suffix: str) -> Path:
    return work_root / "views" / _DIRECTORY / (digest + suffix)


def materialize(work_root: Path, content: bytes, suffix: str) -> Path:
    path = projection_path(work_root, sha256(content).hexdigest(), suffix)
    contained_directory(work_root, path.parent)
    view_root = ensure_child_directory(work_root, "views")
    destination = ensure_child_directory(view_root, path.parent.name)
    path = destination / path.name
    atomic_replace(path, content)
    return path


def _projection_entries(directory: Path) -> tuple[Path, ...]:
    try:
        return tuple(directory.iterdir())
    except FileNotFoundError:
        return ()
    except OSError as error:
        raise FileIOError(
            FileIOErrorCode.DIRECTORY_VERIFY_FAILED, f"Native input directory could not be read: {directory}"
        ) from error


type AvailableDigestsReader = Callable[[frozenset[str]], frozenset[str]]


def _remove_unavailable(work_root: Path, candidates: tuple[Path, ...], read_available: AvailableDigestsReader) -> None:
    if not candidates:
        return
    with artifact_availability_lock(work_root, ArtifactAvailabilityAccess.PRUNE):
        available = read_available(frozenset(path.stem for path in candidates))
        for path in candidates:
            if path.stem not in available:
                remove_replaceable_file(path)


def prune_stale_projections(work_root: Path, available: frozenset[str], read_available: AvailableDigestsReader) -> None:
    directory = contained_directory(work_root, work_root / "views" / _DIRECTORY)
    candidates = tuple(
        path
        for path in _projection_entries(directory)
        if path.suffix in _SUFFIXES and path.stem not in available and _DIGEST.fullmatch(path.stem) is not None
    )
    _remove_unavailable(work_root, candidates, read_available)


def remove_cold_projections(
    work_root: Path, cold_digests: frozenset[str], read_available: AvailableDigestsReader
) -> None:
    directory = contained_directory(work_root, work_root / "views" / _DIRECTORY)
    candidates = tuple(
        directory / (digest + suffix)
        for digest in sorted(cold_digests)
        if _DIGEST.fullmatch(digest) is not None
        for suffix in _SUFFIXES
    )
    if directory.exists():
        _remove_unavailable(work_root, candidates, read_available)
