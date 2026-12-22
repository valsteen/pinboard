"""Summarize the canonical Git patch and independent review-history observations."""

import codecs
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated

import msgspec

_RANKED_LIST_LIMIT = 5


@dataclass(frozen=True, slots=True)
class _TriggerThresholds:
    fanout_files: int
    scatter_hunks: int
    retouch_commits: int
    correction_returns: int


_THRESHOLDS = _TriggerThresholds(fanout_files=5, scatter_hunks=8, retouch_commits=3, correction_returns=2)

type NonNegativeCount = Annotated[int, msgspec.Meta(ge=0)]
type RepeatedCount = Annotated[int, msgspec.Meta(ge=2)]


class DiffShapeTrigger(Enum):
    SAME_DIRECTORY_FANOUT = "same-directory-fanout"
    FILE_HUNK_SCATTER = "file-hunk-scatter"
    COMMIT_RETOUCH_CHURN = "commit-retouch-churn"
    REPEATED_CORRECTION_RETURNS = "repeated-correction-returns"


class DirectoryCluster(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    directory: str
    changed_file_count: RepeatedCount


class ScatteredFile(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    hunk_count: RepeatedCount


class RetouchHotspot(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    touch_count: RepeatedCount


class DiffShapeQuiet(msgspec.Struct, tag="quiet", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class DiffShapeElevated(msgspec.Struct, tag="elevated", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    triggers: Annotated[tuple[DiffShapeTrigger, ...], msgspec.Meta(min_length=1)]


class DiffShapeSummary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    changed_file_count: NonNegativeCount
    total_hunks: NonNegativeCount
    total_added_lines: NonNegativeCount
    total_deleted_lines: NonNegativeCount
    correction_return_count: NonNegativeCount
    directory_clusters: tuple[DirectoryCluster, ...]
    scattered_files: tuple[ScatteredFile, ...]
    retouch_hotspots: tuple[RetouchHotspot, ...] | None
    signal: DiffShapeQuiet | DiffShapeElevated


@dataclass(frozen=True, slots=True)
class DiffAnalysis:
    changed_files: tuple[str, ...]
    summary: DiffShapeSummary


@dataclass(slots=True)
class _FilePatch:
    path: bytes
    previous_path: bytes
    hunk_count: int
    added_lines: int
    deleted_lines: int


def _unquote_path(raw: bytes) -> bytes:
    if raw.startswith(b'"') and raw.endswith(b'"'):
        return codecs.escape_decode(raw[1:-1])[0]
    return raw


def _same_path_header(header: bytes) -> bytes:
    """Compare encoded names first, since unequal widths may split a quoted escape."""
    midpoint = len(header) // 2
    if header[midpoint : midpoint + 1] != b" ":
        return b""
    source = header[:midpoint]
    destination = header[midpoint + 1 :]
    if source.startswith(b'"a/') and destination == b'"b/' + source[3:]:
        return _unquote_path(source)[2:]
    if source.startswith(b"a/") and destination == b"b/" + source[2:]:
        return source[2:]
    return b""


def _file_patches(diff: bytes) -> Iterator[_FilePatch]:
    # Only LF ends records in the Git patch, including when a file contains CR or vertical tab.
    current = None
    for line in BytesIO(diff):
        if line.startswith(b"diff --git "):
            if current is not None:
                yield current
            path = _same_path_header(line.removeprefix(b"diff --git ").removesuffix(b"\n"))
            current = _FilePatch(path, b"", 0, 0, 0)
        elif current is not None:
            if line.startswith((b"rename from ", b"copy from ")):
                current.previous_path = _unquote_path(line.partition(b" from ")[2].removesuffix(b"\n"))
            elif line.startswith((b"rename to ", b"copy to ")):
                current.path = _unquote_path(line.partition(b" to ")[2].removesuffix(b"\n"))
            elif line.startswith(b"@@ "):
                current.hunk_count += 1
            elif current.hunk_count:
                current.added_lines += line.startswith(b"+")
                current.deleted_lines += line.startswith(b"-")
    if current is not None:
        yield current


def _ranked_repetitions(counts: Counter[bytes]) -> list[tuple[str, int]]:
    return [
        (path.decode(errors="replace"), count)
        for path, count in sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
        if count >= 2
    ][:_RANKED_LIST_LIMIT]


def _triggers(
    clusters: tuple[DirectoryCluster, ...],
    scattered: tuple[ScatteredFile, ...],
    hotspots: tuple[RetouchHotspot, ...] | None,
    correction_returns: int,
) -> tuple[DiffShapeTrigger, ...]:
    return tuple(
        trigger
        for trigger, fired in (
            (
                DiffShapeTrigger.SAME_DIRECTORY_FANOUT,
                bool(clusters and clusters[0].changed_file_count >= _THRESHOLDS.fanout_files),
            ),
            (
                DiffShapeTrigger.FILE_HUNK_SCATTER,
                bool(scattered and scattered[0].hunk_count >= _THRESHOLDS.scatter_hunks),
            ),
            (
                DiffShapeTrigger.COMMIT_RETOUCH_CHURN,
                bool(hotspots and hotspots[0].touch_count >= _THRESHOLDS.retouch_commits),
            ),
            (DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, correction_returns >= _THRESHOLDS.correction_returns),
        )
        if fired
    )


def analyze_diff(diff: bytes, commit_paths: tuple[bytes, ...] | None, correction_returns: int) -> DiffAnalysis:
    """Count each patch once, assigning rename and copy hunks to the destination path."""
    paths: set[bytes] = set()
    hunks: Counter[bytes] = Counter()
    total_added = total_deleted = 0
    for file in _file_patches(diff):
        paths.update(path for path in (file.previous_path, file.path) if path)
        hunks[file.path] += file.hunk_count
        total_added += file.added_lines
        total_deleted += file.deleted_lines

    directories = Counter(
        str(PurePosixPath(path.decode(errors="surrogateescape")).parent).encode(errors="surrogateescape")
        for path in paths
    )
    clusters = tuple(DirectoryCluster(path, count) for path, count in _ranked_repetitions(directories))
    scattered = tuple(ScatteredFile(path, count) for path, count in _ranked_repetitions(hunks))
    hotspots = (
        None
        if commit_paths is None
        else tuple(RetouchHotspot(path, count) for path, count in _ranked_repetitions(Counter(commit_paths)))
    )
    triggers = _triggers(clusters, scattered, hotspots, correction_returns)
    summary = DiffShapeSummary(
        len(paths),
        hunks.total(),
        total_added,
        total_deleted,
        correction_returns,
        clusters,
        scattered,
        hotspots,
        DiffShapeElevated(triggers) if triggers else DiffShapeQuiet(),
    )
    return DiffAnalysis(tuple(sorted(path.decode(errors="replace") for path in paths)), summary)
