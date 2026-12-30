"""Write disposable native input files in the generated-view tree."""

from hashlib import sha256
from pathlib import Path

from pinboard.adapters.files.file_io import atomic_replace, ensure_child_directory


def projection_path(work_root: Path, digest: str, suffix: str) -> Path:
    return work_root / "views" / "artifact-inputs" / (digest + suffix)


def materialize(work_root: Path, content: bytes, suffix: str) -> Path:
    path = projection_path(work_root, sha256(content).hexdigest(), suffix)
    view_root = ensure_child_directory(work_root, "views")
    destination = ensure_child_directory(view_root, path.parent.name)
    path = destination / path.name
    atomic_replace(path, content)
    return path
