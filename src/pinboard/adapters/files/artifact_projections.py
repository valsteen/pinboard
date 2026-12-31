"""Write disposable native input files in the generated-view tree."""

import re
from hashlib import sha256
from pathlib import Path

from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import atomic_replace, ensure_child_directory, remove_replaceable_file

_DIRECTORY = "artifact-inputs"
_SUFFIXES = (".json", ".txt")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def projection_path(work_root: Path, digest: str, suffix: str) -> Path:
    return work_root / "views" / _DIRECTORY / (digest + suffix)


def materialize(work_root: Path, content: bytes, suffix: str) -> Path:
    path = projection_path(work_root, sha256(content).hexdigest(), suffix)
    view_root = ensure_child_directory(work_root, "views")
    destination = ensure_child_directory(view_root, path.parent.name)
    path = destination / path.name
    atomic_replace(path, content)
    return path


def _projection_entries(work_root: Path) -> tuple[Path, ...]:
    directory = work_root / "views" / _DIRECTORY
    try:
        return tuple(directory.iterdir())
    except FileNotFoundError:
        if not directory.is_symlink():
            return ()
        raise FileIOError(
            FileIOErrorCode.DIRECTORY_VERIFY_FAILED, f"Native input directory is unavailable: {directory}"
        ) from None
    except OSError as error:
        raise FileIOError(
            FileIOErrorCode.DIRECTORY_VERIFY_FAILED, f"Native input directory could not be read: {directory}"
        ) from error


def prune_stale_projections(work_root: Path, available: frozenset[str]) -> None:
    for path in _projection_entries(work_root):
        if path.suffix in _SUFFIXES and path.stem not in available:
            remove_replaceable_file(path)


def remove_cold_projections(work_root: Path, cold_digests: frozenset[str]) -> None:
    directory = work_root / "views" / _DIRECTORY
    if not directory.exists() and not directory.is_symlink():
        return
    for digest in sorted(cold_digests):
        if _DIGEST.fullmatch(digest) is None:
            continue
        for suffix in _SUFFIXES:
            remove_replaceable_file(directory / (digest + suffix))
