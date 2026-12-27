"""Summarize the canonical Git patch and independent review-history observations."""

import codecs
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from hashlib import blake2b
from io import BytesIO
from pathlib import PurePosixPath
from typing import Annotated, assert_never

import msgspec

from pinboard.domain.return_decisions import CONSOLIDATION_RETURN_NUMBER

_RANKED_LIST_LIMIT = 5
_PROMPT_SHAPE_LIMIT = 3


@dataclass(frozen=True, slots=True)
class _TriggerThresholds:
    fanout_files: int
    scatter_hunks: int
    retouches: int
    correction_returns: int
    delta_cluster_files: int


_THRESHOLDS = _TriggerThresholds(
    fanout_files=5,
    scatter_hunks=8,
    retouches=3,
    correction_returns=CONSOLIDATION_RETURN_NUMBER,
    delta_cluster_files=2,
)

type NonNegativeCount = Annotated[int, msgspec.Meta(ge=0)]
type RepeatedCount = Annotated[int, msgspec.Meta(ge=2)]


class DiffShapeTrigger(Enum):
    SAME_DIRECTORY_FANOUT = "same-directory-fanout"
    FILE_HUNK_SCATTER = "file-hunk-scatter"
    COMMIT_RETOUCH_CHURN = "commit-retouch-churn"
    SUBMISSION_RETOUCH_CHURN = "submission-retouch-churn"
    REPEATED_CORRECTION_RETURNS = "repeated-correction-returns"
    CORRECTION_DELTA_EXPANSION = "correction-delta-expansion"


class DirectoryCluster(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    directory: str
    changed_file_count: RepeatedCount


class ScatteredFile(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    hunk_count: RepeatedCount


class RetouchHotspot(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    touch_count: RepeatedCount


class RetouchSource(Enum):
    COMMITS = "commits"
    SUBMISSIONS = "submissions"


class RetouchHistoryUnavailable(
    msgspec.Struct, tag="unavailable", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """No usable history for this candidate."""


class RetouchHistoryObserved(msgspec.Struct, tag="observed", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    source: Annotated[
        RetouchSource,
        msgspec.Meta(
            description="Commits count Git path touches. Submissions count path appearances and changes to +/- text "
            "body lines between consecutive accepted snapshots. Use exact patch evidence for binary payload and mode."
        ),
    ]
    hotspots: tuple[RetouchHotspot, ...]


type RetouchHistory = RetouchHistoryObserved | RetouchHistoryUnavailable


class RoundDeltaSummary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Path appearances and +/- text-body changes since the selected return's exact submission."""

    newly_added_files: tuple[str, ...]
    modified_files: tuple[str, ...]
    delta_directory_clusters: tuple[DirectoryCluster, ...]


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
    retouch_history: RetouchHistory
    round_delta: RoundDeltaSummary | None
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
    body: blake2b | None


@dataclass(frozen=True, slots=True)
class _PatchShape:
    signatures: dict[bytes, bytes]
    paths_without_file_records: frozenset[bytes]
    hunks: Counter[bytes]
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


def _hash_file_records(file: _FilePatch, records: bytes | bytearray, bodies: dict[bytes, blake2b]) -> None:
    if file.body is None:
        # A type change can emit two patches for the same path.
        file.body = bodies.setdefault(file.path, blake2b())
    file.body.update(records)


def _file_patches(diff: bytes, *, compare_file_records: bool) -> Iterator[_FilePatch]:
    # Only LF ends records in the Git patch, including when a file contains CR or vertical tab.
    current = None
    bodies: dict[bytes, blake2b] = {}
    unresolved_body = bytearray()
    for line in BytesIO(diff):
        if line.startswith(b"diff --git "):
            if current is not None:
                yield current
            path = _same_path_header(line.removeprefix(b"diff --git ").removesuffix(b"\n"))
            current = _FilePatch(path, b"", 0, 0, 0, None)
            unresolved_body.clear()
        elif current is not None:
            if line.startswith((b"rename from ", b"copy from ")):
                current.previous_path = _unquote_path(line.partition(b" from ")[2].removesuffix(b"\n"))
            elif line.startswith((b"rename to ", b"copy to ")):
                current.path = _unquote_path(line.partition(b" to ")[2].removesuffix(b"\n"))
                if current.path and unresolved_body:
                    _hash_file_records(current, unresolved_body, bodies)
                    unresolved_body.clear()
            elif line.startswith(b"@@ "):
                current.hunk_count += 1
            elif (current.hunk_count and line.startswith((b"+", b"-"))) or (
                compare_file_records
                and line.startswith((b"index ", b"old mode ", b"new mode ", b"new file mode ", b"deleted file mode "))
            ):
                current.added_lines += bool(current.hunk_count and line.startswith(b"+"))
                current.deleted_lines += bool(current.hunk_count and line.startswith(b"-"))
                if not current.path:
                    # Mode records can precede the destination name.
                    unresolved_body.extend(line)
                    continue
                _hash_file_records(current, line, bodies)
    if current is not None:
        yield current


def _ranked_repetitions(counts: Counter[bytes]) -> list[tuple[str, int]]:
    return [
        (path.decode(errors="replace"), count)
        for path, count in sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
        if count >= 2
    ][:_RANKED_LIST_LIMIT]


def _read_patch_shape(diff: bytes, *, compare_file_records: bool) -> _PatchShape:
    bodies: dict[bytes, blake2b | None] = {}
    hunks: Counter[bytes] = Counter()
    total_added = total_deleted = 0
    for file in _file_patches(diff, compare_file_records=compare_file_records):
        if file.previous_path:
            bodies.setdefault(file.previous_path, None)
        if file.path:
            bodies.setdefault(file.path, None)
            if file.body is not None:
                bodies[file.path] = file.body
        hunks[file.path] += file.hunk_count
        total_added += file.added_lines
        total_deleted += file.deleted_lines
    empty_signature = blake2b().digest()
    signatures = {path: empty_signature if body is None else body.digest() for path, body in bodies.items()}
    paths_without_file_records = (
        frozenset(path for path, body in bodies.items() if body is None) if compare_file_records else frozenset()
    )
    return _PatchShape(signatures, paths_without_file_records, hunks, total_added, total_deleted)


def repeated_correction_paths(earlier_diff: bytes, returned_diff: bytes, current_diff: bytes) -> tuple[str, ...]:
    """Find path changes supported by file records in both comparisons of three review patches."""
    earlier = _read_patch_shape(earlier_diff, compare_file_records=True)
    returned = _read_patch_shape(returned_diff, compare_file_records=True)
    current = _read_patch_shape(current_diff, compare_file_records=True)
    # A path seen only in a Git rename or copy pairing supplies inconclusive evidence.
    inconclusive = (
        earlier.paths_without_file_records | returned.paths_without_file_records | current.paths_without_file_records
    )
    paths = earlier.signatures.keys() | returned.signatures.keys() | current.signatures.keys()
    repeated = (
        path
        for path in paths - inconclusive
        if earlier.signatures.get(path) != returned.signatures.get(path)
        and returned.signatures.get(path) != current.signatures.get(path)
    )
    return tuple(path.decode(errors="replace") for path in sorted(repeated)[:_RANKED_LIST_LIMIT])


def _directory(path: bytes) -> bytes:
    return str(PurePosixPath(path.decode(errors="surrogateescape")).parent).encode(errors="surrogateescape")


def _submission_touches(
    current: dict[bytes, bytes],
    prior_diffs: tuple[bytes, ...],
    returned_diff: bytes | None,
    returned: dict[bytes, bytes] | None,
) -> Counter[bytes]:
    touches: Counter[bytes] = Counter()
    previous: dict[bytes, bytes] = {}
    for diff in prior_diffs:
        signatures = (
            returned
            if returned is not None and diff is returned_diff
            else _read_patch_shape(diff, compare_file_records=False).signatures
        )
        touches.update(path for path, signature in signatures.items() if previous.get(path) != signature)
        previous = signatures
    touches.update(path for path, signature in current.items() if previous.get(path) != signature)
    return touches


def _round_delta(current: dict[bytes, bytes], prior: dict[bytes, bytes]) -> tuple[RoundDeltaSummary, bool]:
    added = current.keys() - prior.keys()
    modified = {path for path in current.keys() & prior.keys() if current[path] != prior[path]}
    counts = Counter(_directory(path) for path in added | modified)
    clusters = tuple(DirectoryCluster(path, count) for path, count in _ranked_repetitions(counts))
    expanded = any(counts[_directory(path)] >= _THRESHOLDS.delta_cluster_files for path in added)
    return (
        RoundDeltaSummary(
            tuple(path.decode(errors="replace") for path in sorted(added)),
            tuple(path.decode(errors="replace") for path in sorted(modified)),
            clusters,
        ),
        expanded,
    )


def _retouch_trigger(history: RetouchHistory) -> DiffShapeTrigger | None:
    if isinstance(history, RetouchHistoryUnavailable):
        return None
    if not history.hotspots or history.hotspots[0].touch_count < _THRESHOLDS.retouches:
        return None
    match history.source:
        case RetouchSource.COMMITS:
            return DiffShapeTrigger.COMMIT_RETOUCH_CHURN
        case RetouchSource.SUBMISSIONS:
            return DiffShapeTrigger.SUBMISSION_RETOUCH_CHURN
        case _ as unreachable:
            assert_never(unreachable)


def _triggers(
    clusters: tuple[DirectoryCluster, ...],
    scattered: tuple[ScatteredFile, ...],
    history: RetouchHistory,
    correction_returns: int,
    delta_expanded: bool,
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
            (_retouch_trigger(history), True),
            (DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, correction_returns >= _THRESHOLDS.correction_returns),
            (DiffShapeTrigger.CORRECTION_DELTA_EXPANSION, delta_expanded),
        )
        if fired and trigger is not None
    )


def analyze_diff(
    diff: bytes,
    commit_paths: tuple[bytes, ...] | None,
    correction_returns: int,
    *,
    prior_submission_diffs: tuple[bytes, ...] | None,
    returned_diff: bytes | None,
) -> DiffAnalysis:
    """Count each patch once, assigning rename and copy hunks to the destination path."""
    patch = _read_patch_shape(diff, compare_file_records=False)
    paths = patch.signatures
    returned = (
        None if returned_diff is None else _read_patch_shape(returned_diff, compare_file_records=False).signatures
    )
    delta, expanded = (None, False) if returned is None else _round_delta(paths, returned)
    directories = Counter(_directory(path) for path in paths)
    clusters = tuple(DirectoryCluster(path, count) for path, count in _ranked_repetitions(directories))
    scattered = tuple(ScatteredFile(path, count) for path, count in _ranked_repetitions(patch.hunks))
    history: RetouchHistory = RetouchHistoryUnavailable()
    if commit_paths is not None:
        history = RetouchHistoryObserved(
            RetouchSource.COMMITS,
            tuple(RetouchHotspot(path, count) for path, count in _ranked_repetitions(Counter(commit_paths))),
        )
    elif prior_submission_diffs is not None:
        touches = _submission_touches(paths, prior_submission_diffs, returned_diff, returned)
        history = RetouchHistoryObserved(
            RetouchSource.SUBMISSIONS,
            tuple(RetouchHotspot(path, count) for path, count in _ranked_repetitions(touches)),
        )
    triggers = _triggers(clusters, scattered, history, correction_returns, expanded)
    summary = DiffShapeSummary(
        len(paths),
        patch.hunks.total(),
        patch.added_lines,
        patch.deleted_lines,
        correction_returns,
        clusters,
        scattered,
        history,
        delta,
        DiffShapeElevated(triggers) if triggers else DiffShapeQuiet(),
    )
    return DiffAnalysis(tuple(sorted(path.decode(errors="replace") for path in paths)), summary)


def _round_delta_prompt(delta: RoundDeltaSummary) -> str:
    facts = [f"{len(delta.newly_added_files)} paths newly in the diff", f"{len(delta.modified_files)} modified paths"]
    if delta.newly_added_files:
        facts.append("new paths " + ", ".join(repr(path) for path in delta.newly_added_files[:_PROMPT_SHAPE_LIMIT]))
    if delta.modified_files:
        facts.append("modified paths " + ", ".join(repr(path) for path in delta.modified_files[:_PROMPT_SHAPE_LIMIT]))
    facts.extend(
        f"{cluster.directory!r} has {cluster.changed_file_count} delta files"
        for cluster in delta.delta_directory_clusters[:_PROMPT_SHAPE_LIMIT]
    )
    return "\n- Correction delta (path appearances and +/- text-body changes): " + ", ".join(facts) + "."


def format_diff_shape_summary(summary: DiffShapeSummary) -> str:
    """Format ranked diff-shape signals, hotspots, and round delta for prompts and diagnostics."""
    signal = summary.signal
    facts: list[str] = []
    if isinstance(signal, DiffShapeElevated):
        facts.extend(
            (
                f"{summary.changed_file_count} changed files",
                f"{summary.total_hunks} hunks (+{summary.total_added_lines}/-{summary.total_deleted_lines} lines)",
                f"{summary.correction_return_count} correction returns",
            )
        )
    facts.extend(
        f"{cluster.directory!r} has {cluster.changed_file_count} changed files"
        for cluster in summary.directory_clusters[:_PROMPT_SHAPE_LIMIT]
    )
    facts.extend(f"{file.path!r} has {file.hunk_count} hunks" for file in summary.scattered_files[:_PROMPT_SHAPE_LIMIT])
    history = summary.retouch_history
    if isinstance(history, RetouchHistoryObserved):
        facts.extend(
            f"{hotspot.path!r} was touched in {hotspot.touch_count} {history.source.value}"
            for hotspot in history.hotspots[:_PROMPT_SHAPE_LIMIT]
        )
        if history.source == RetouchSource.SUBMISSIONS:
            facts.append("submission touches count path appearances and +/- text-body changes")
    elif isinstance(signal, DiffShapeElevated):
        facts.append("retouch history unavailable")
    lines: list[str] = []
    if isinstance(signal, DiffShapeElevated):
        triggers = ", ".join(trigger.value for trigger in signal.triggers)
        lines.append(f"\n- Elevated diff shape ({triggers}): {', '.join(facts)}.")
    elif facts:
        lines.append(f"\n- Diff shape: {', '.join(facts)}.")
    if summary.round_delta is not None:
        lines.append(_round_delta_prompt(summary.round_delta))
    if (
        isinstance(history, RetouchHistoryObserved) and history.source == RetouchSource.SUBMISSIONS
    ) or summary.round_delta is not None:
        lines.append("\n- Use the exact candidate patches to compare binary payloads and file modes.")
    return "".join(lines)
