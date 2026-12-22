"""Summarize the canonical Git patch and independent review-history observations."""

import codecs
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated

import msgspec

_RANKED_LIST_LIMIT = 5
_SUBMODULE_SUMMARY = re.compile(
    rb"Submodule (.+) (?:[0-9a-f]+\.{2,3}[0-9a-f]+(?: *\([^\n]*\))?:?|contains (?:modified|untracked) content)\n",
    re.DOTALL,
)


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
    gitlink: bool
    indexed: bool

    def read_line(self, line: bytes) -> None:
        if line.startswith((b"rename from ", b"copy from ")):
            self.previous_path = _unquote_path(line.partition(b" from ")[2].removesuffix(b"\n"))
        elif line.startswith((b"rename to ", b"copy to ")):
            self.path = _unquote_path(line.partition(b" to ")[2].removesuffix(b"\n"))
        elif line.startswith(b"index "):
            self.indexed = True
            self.gitlink |= line.endswith(b" 160000\n")
        elif line in (b"new file mode 160000\n", b"deleted file mode 160000\n"):
            self.gitlink = True
        elif self.gitlink:
            return
        elif line.startswith(b"@@ "):
            self.hunk_count += 1
        elif self.hunk_count:
            # A dirty-only short patch uses the same object on both sides and has no index line.
            if not self.indexed and line.startswith(b"-Subproject commit "):
                self.gitlink = True
                self.hunk_count = 0
                return
            self.added_lines += line.startswith(b"+")
            self.deleted_lines += line.startswith(b"-")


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


def _read_submodule_summary(line: bytes, lines: Iterator[bytes]) -> tuple[bytes, bytes | None]:
    # Git writes the summary path as raw bytes, including any LF in the path.
    summary = bytearray(line)
    while (match := _SUBMODULE_SUMMARY.fullmatch(summary)) is None:
        continuation = next(lines, b"")
        if not continuation:
            return b"", None
        summary.extend(continuation)
    start, end = match.span(1)
    path = bytes(summary[start:end])
    if summary.endswith(b" (new submodule)\n"):
        return path, b"new file mode "
    if summary.endswith(b" (submodule deleted)\n"):
        return path, b"deleted file mode "
    return path, None


def _inline_descendant(header: bytes, parent_prefix: bytes) -> bool:
    if not parent_prefix:
        return False
    # The source name comes first even for a rename and may use Git's C quoting.
    source = codecs.escape_decode(header[1:])[0] if header.startswith(b'"') else header
    return source.startswith(b"a/" + parent_prefix)


def _file_patches(diff: bytes) -> Iterator[_FilePatch]:
    # Avoid splitlines(), which treats some text bytes (including CR) as record delimiters.
    lines = iter(BytesIO(diff))
    current = None
    inline_parent = b""
    inline_file_mode = None
    for line in lines:
        if line.startswith(b"Submodule "):
            if current is not None:
                yield current
                current = None
            path, file_mode = _read_submodule_summary(line, lines)
            if path and not (inline_parent and path.startswith(inline_parent)):
                inline_parent = path + b"/"
                inline_file_mode = file_mode
                yield _FilePatch(path, b"", 0, 0, 0, True, False)
        elif line.startswith(b"diff --git "):
            header = line.removeprefix(b"diff --git ").removesuffix(b"\n")
            first_metadata = b""
            # When a Gitlink replaces a directory or vice versa, outer paths can share
            # the prefix. The inline side only adds or only deletes its own files.
            if _inline_descendant(header, inline_parent) and (
                inline_file_mode is None or (first_metadata := next(lines, b"")).startswith(inline_file_mode)
            ):
                continue
            inline_parent = b""
            if current is not None:
                yield current
            current = _FilePatch(_same_path_header(header), b"", 0, 0, 0, False, False)
            if first_metadata:
                current.read_line(first_metadata)
        elif current is not None:
            current.read_line(line)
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
