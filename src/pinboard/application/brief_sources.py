"""Select reviewed source bytes and plan exact context-bounded batches."""

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from heapq import nlargest
from pathlib import PurePosixPath
from typing import Final, Literal, Protocol, TypedDict, assert_never

import msgspec

from pinboard.application.brief_source_models import (
    AuthoritySelector,
    BriefSourceBatch,
    BriefSourceErrorCode,
    BriefSourceFailure,
    BriefSourceLine,
    BriefSourceManifest,
    BriefSourcePlan,
    BriefSourceRequest,
    BriefSourceResult,
    BriefSourceSegment,
    HeadingSelector,
    LineRangeSelector,
    PlannedBriefSource,
    SelectedBriefSource,
    WholeFileSelector,
    parse_authority_selector,
)

MARKDOWN_HEADING: Final = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TEXT_BREAK = re.compile(rb"\r\n|[\n\r\x0b\x0c\x1c-\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9]")
_HEADING_SUGGESTION_COUNT = 5
_HEADING_LABEL_BYTES = 72


class BriefSourceSelector(Protocol):
    """Acquire and select one authority through an outer-owned capability."""

    def __call__(
        self,
        selector: AuthoritySelector,
        require_utf8: bool,
    ) -> BriefSourceResult[SelectedBriefSource]: ...


@dataclass(frozen=True, slots=True)
class AbsentBriefSource:
    """A missing path or literal heading, distinct from a failed or ambiguous selection."""

    failure: BriefSourceFailure


@dataclass(frozen=True, slots=True)
class OutOfRangeBriefSource:
    """An interval past the end of a readable file. Only candidate observation counts it as a lost selection."""

    failure: BriefSourceFailure


def _heading_suggestions(lines: tuple[str, ...], requested: str) -> str:
    headings = dict.fromkeys(match.group(2) for line in lines if (match := MARKDOWN_HEADING.fullmatch(line)))
    if not headings:
        return " No headings found."
    label = "Available headings"
    suggestions: Iterable[str] = headings
    if len(headings) > _HEADING_SUGGESTION_COUNT:
        label = "Closest headings"
        compare = SequenceMatcher(a=(), b=tuple(requested.casefold()[:_HEADING_LABEL_BYTES]))

        def similarity(title: str) -> float:
            compare.set_seq1(tuple(title.casefold()[:_HEADING_LABEL_BYTES]))
            return compare.ratio()

        suggestions = nlargest(_HEADING_SUGGESTION_COUNT, headings, key=similarity)
    labels: list[str] = []
    for title in suggestions:
        quoted = repr(title)
        encoded = quoted.encode()
        if len(encoded) > _HEADING_LABEL_BYTES:
            prefix = encoded[: _HEADING_LABEL_BYTES - len("…'".encode())].decode(errors="ignore")
            quoted = f"{prefix}…{quoted[-1]}"
        labels.append(quoted)
    return f" {label}: {', '.join(labels)}."


def _find_heading_range(
    lines: tuple[str, ...], heading: str, relative_path: PurePosixPath
) -> BriefSourceResult[tuple[int, int]] | AbsentBriefSource:
    matches: list[tuple[int, int]] = []
    for index, line in enumerate(lines):
        match = MARKDOWN_HEADING.fullmatch(line)
        if match is not None and match.group(2) == heading:
            matches.append((index, len(match.group(1))))
    if not matches:
        return AbsentBriefSource(
            BriefSourceFailure(
                BriefSourceErrorCode.SELECTOR_INVALID,
                f"Heading '{heading}' is not in '{relative_path}'." + _heading_suggestions(lines, heading),
            )
        )
    if len(matches) != 1:
        return BriefSourceFailure(
            BriefSourceErrorCode.SELECTOR_INVALID,
            f"Heading '{heading}' is not unique in '{relative_path}'.",
        )
    start, level = matches[0]
    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = MARKDOWN_HEADING.fullmatch(lines[index])
        if match is not None and len(match.group(1)) <= level:
            end = index
            break
    return start, end


def select_brief_source_bytes(
    selector: AuthoritySelector,
    raw: bytes,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource]:
    selected = observe_brief_source_bytes(selector, raw, require_utf8)
    return selected.failure if isinstance(selected, (AbsentBriefSource, OutOfRangeBriefSource)) else selected


def observe_candidate_source_bytes(
    selector: AuthoritySelector,
    raw: bytes,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource:
    """Treat a candidate file shortened past the interval as having lost the selection, like a removed heading."""
    selected = observe_brief_source_bytes(selector, raw, require_utf8)
    return AbsentBriefSource(selected.failure) if isinstance(selected, OutOfRangeBriefSource) else selected


def observe_brief_source_bytes(
    selector: AuthoritySelector,
    raw: bytes,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource | OutOfRangeBriefSource:
    if isinstance(selector, WholeFileSelector):
        if require_utf8:
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                return BriefSourceFailure(
                    BriefSourceErrorCode.SOURCE_NOT_UTF8,
                    f"Authority '{selector.relative_path}' is not UTF-8 text.",
                )
        raw_lines = raw.splitlines(keepends=True)
        lines = tuple(BriefSourceLine(index, content) for index, content in enumerate(raw_lines, start=1))
        return SelectedBriefSource(selector, raw, 1 if lines else 0, len(lines), True, lines)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return BriefSourceFailure(
            BriefSourceErrorCode.SOURCE_NOT_UTF8,
            f"Selected authority '{selector.relative_path}' is not UTF-8 text.",
        )
    match selector:
        case HeadingSelector(heading=heading):
            text_lines = tuple(text.splitlines())
            heading_range = _find_heading_range(text_lines, heading, selector.relative_path)
            if isinstance(heading_range, (BriefSourceFailure, AbsentBriefSource)):
                return heading_range
            start, end = heading_range
            selected_lines = tuple(
                BriefSourceLine(index + 1, f"{text_lines[index]}\n".encode()) for index in range(start, end)
            )
        case LineRangeSelector(first=first, last=last):
            # Use the same logical line breaks as heading selection, preserving the original byte slices.
            stops = [0, *(match.end() for match in _TEXT_BREAK.finditer(raw))]
            if stops[-1] != len(raw):
                stops.append(len(raw))
            if last >= len(stops):
                return OutOfRangeBriefSource(
                    BriefSourceFailure(
                        BriefSourceErrorCode.SELECTOR_INVALID,
                        f"Authority '{selector.relative_path}' has {len(stops) - 1} lines; "
                        f"requested lines {first}-{last} are out of range. "
                        "Select an interval entirely within the file and re-plan.",
                    )
                )
            start, end = first - 1, last
            selected_lines = tuple(
                BriefSourceLine(index + 1, raw[stops[index] : stops[index + 1]]) for index in range(start, end)
            )
        case _ as unreachable:
            assert_never(unreachable)
    return SelectedBriefSource(
        selector,
        b"".join(line.content for line in selected_lines),
        start + 1,
        end,
        False,
        selected_lines,
    )


def _reject_overlap(
    request: BriefSourceRequest,
    selected: SelectedBriefSource,
    prior_ranges: Sequence[tuple[str, PurePosixPath, int, int, bool]],
) -> BriefSourceFailure | None:
    for prior_id, prior_path, prior_start, prior_end, prior_whole_file in prior_ranges:
        if selected.selector.relative_path != prior_path:
            continue
        if (
            selected.whole_file
            or prior_whole_file
            or max(selected.start_line, prior_start) <= min(selected.end_line, prior_end)
        ):
            return BriefSourceFailure(
                BriefSourceErrorCode.SELECTOR_OVERLAP,
                f"Authorities '{prior_id}' (lines {prior_start}-{prior_end}) and '{request.authority_id}' "
                f"(lines {selected.start_line}-{selected.end_line}) overlap in '{selected.selector.relative_path}'.",
            )
    return None


def _compose_segment(
    request: BriefSourceRequest,
    index: int,
    lines: tuple[BriefSourceLine, ...],
) -> BriefSourceSegment:
    content = b"".join(line.content for line in lines)
    return BriefSourceSegment(
        request.authority_id,
        request.selector,
        index,
        lines[0].number if lines else 0,
        lines[-1].number if lines else 0,
        len(content),
        hashlib.sha256(content).hexdigest(),
        content.endswith(b"\n"),
    )


def _append_source_segments(
    request: BriefSourceRequest,
    selected: SelectedBriefSource,
    max_batch_bytes: int,
    delivery: BriefSourceDelivery,
    batches: list[BriefSourceBatch],
    current_batch: list[tuple[BriefSourceSegment, bytes]],
) -> BriefSourceResult[tuple[BriefSourceSegment, ...]]:
    """Build source segments in their actual batches; mutate only these local accumulators."""
    segments: list[BriefSourceSegment] = []
    current_segment_lines: list[BriefSourceLine] = []
    line_groups: Iterable[tuple[BriefSourceLine, ...]] = (
        ((line,) for line in selected.lines) if selected.lines else ((),)
    )
    # ponytail: Reprice each bounded segment; use incremental escaping counts if very long line sets become slow.
    for new_lines in line_groups:
        candidate_lines = (*current_segment_lines, *new_lines)
        candidate = _compose_segment(request, len(segments), candidate_lines)
        content = b"".join(line.content for line in candidate_lines)
        if _batch_oversize(len(batches), (*current_batch, (candidate, content)), max_batch_bytes, delivery) is not None:
            if current_segment_lines:
                segment = _compose_segment(request, len(segments), tuple(current_segment_lines))
                segments.append(segment)
                current_batch.append((segment, b"".join(line.content for line in current_segment_lines)))
                current_segment_lines = []
            if current_batch:
                batches.append(_compose_batch(len(batches), tuple(segment for segment, _ in current_batch)))
                current_batch.clear()
            candidate = _compose_segment(request, len(segments), new_lines)
            content = b"".join(line.content for line in new_lines)
            oversize = _batch_oversize(len(batches), ((candidate, content),), max_batch_bytes, delivery)
            if oversize is not None:
                selection = (
                    f"Line {new_lines[0].number} selected by '{request.authority_id}'"
                    if new_lines
                    else f"Empty selection '{request.authority_id}'"
                )
                return BriefSourceFailure(
                    BriefSourceErrorCode.LINE_TOO_LARGE,
                    f"{selection} {oversize}. Retry the same planning operation with max_batch_bytes "
                    "set to 'host-profile' if the requested payload ceiling was lower. If the SDK envelope is too "
                    "large for the current host, use the same manifest on a supported host whose measured budget fits.",
                )
        current_segment_lines.extend(new_lines)
    segment = _compose_segment(request, len(segments), tuple(current_segment_lines))
    segments.append(segment)
    current_batch.append((segment, b"".join(line.content for line in current_segment_lines)))
    return tuple(segments)


def _segment_header(segment: BriefSourceSegment) -> bytes:
    return (
        f"===== BEGIN BRIEF SOURCE authority={segment.authority_id} selector={segment.selector} "
        f"lines={segment.start_line}-{segment.end_line} segment={segment.index} =====\n"
    ).encode()


def _segment_footer(segment: BriefSourceSegment) -> bytes:
    return f"===== END BRIEF SOURCE authority={segment.authority_id} segment={segment.index} =====\n".encode()


def _render_segments(segments: tuple[tuple[BriefSourceSegment, bytes], ...]) -> bytes:
    rendered: list[bytes] = []
    for segment, content in segments:
        rendered.append(_segment_header(segment))
        rendered.append(content)
        if content and not content.endswith(b"\n"):
            rendered.append(b"\n")
        rendered.append(_segment_footer(segment))
    return b"".join(rendered)


class BriefSourceBatchPayload(TypedDict, closed=True):
    schema: Literal["pinboard-brief-source-batch/v1"]
    batch_index: int
    content_byte_count: int
    rendered_byte_count: int
    presented_byte_count: int
    text: str


def brief_source_batch_payload(index: int, content_byte_count: int, rendered: bytes) -> BriefSourceBatchPayload:
    payload: BriefSourceBatchPayload = {
        "schema": "pinboard-brief-source-batch/v1",
        "batch_index": index,
        "content_byte_count": content_byte_count,
        "rendered_byte_count": len(rendered),
        "presented_byte_count": 0,
        "text": rendered.decode("utf-8"),
    }
    while (size := len(msgspec.json.encode(payload))) != payload["presented_byte_count"]:
        payload["presented_byte_count"] = size
    return payload


@dataclass(frozen=True, slots=True)
class BriefSourceDelivery:
    max_envelope_bytes: int
    measure_envelope: Callable[[BriefSourceBatchPayload], int]


def _batch_oversize(
    index: int,
    segments: tuple[tuple[BriefSourceSegment, bytes], ...],
    max_batch_bytes: int,
    delivery: BriefSourceDelivery,
) -> str | None:
    rendered = _render_segments(segments)
    payload = brief_source_batch_payload(index, sum(len(content) for _, content in segments), rendered)
    presented_byte_count = payload["presented_byte_count"]
    if presented_byte_count > max_batch_bytes:
        return f"requires {presented_byte_count} payload bytes; max_batch_bytes is {max_batch_bytes}"
    envelope_bytes = delivery.measure_envelope(payload)
    if envelope_bytes > delivery.max_envelope_bytes:
        return f"requires {envelope_bytes} SDK result bytes; the current host limit is {delivery.max_envelope_bytes}"
    return None


def _compose_batch(index: int, segments: tuple[BriefSourceSegment, ...]) -> BriefSourceBatch:
    return BriefSourceBatch(
        index,
        sum(segment.content_byte_count for segment in segments),
        sum(
            len(_segment_header(segment))
            + segment.content_byte_count
            + (1 if segment.content_byte_count and not segment.ends_with_newline else 0)
            + len(_segment_footer(segment))
            for segment in segments
        ),
        segments,
    )


def plan_brief_sources(
    revision: str | None,
    select_source: BriefSourceSelector,
    manifest: BriefSourceManifest,
    max_batch_bytes: int,
    delivery: BriefSourceDelivery,
) -> BriefSourceResult[BriefSourcePlan]:
    selected_ranges: list[tuple[str, PurePosixPath, int, int, bool]] = []
    planned_sources: list[PlannedBriefSource] = []
    batches: list[BriefSourceBatch] = []
    current_batch: list[tuple[BriefSourceSegment, bytes]] = []
    for request in manifest.sources:
        selector = parse_authority_selector(request.selector)
        if isinstance(selector, BriefSourceFailure):
            return selector
        selected = select_source(selector, True)
        if isinstance(selected, BriefSourceFailure):
            return selected
        if (failure := _reject_overlap(request, selected, selected_ranges)) is not None:
            return failure
        selected_ranges.append(
            (
                request.authority_id,
                selected.selector.relative_path,
                selected.start_line,
                selected.end_line,
                selected.whole_file,
            )
        )
        segments = _append_source_segments(request, selected, max_batch_bytes, delivery, batches, current_batch)
        if isinstance(segments, BriefSourceFailure):
            return segments
        planned_sources.append(
            PlannedBriefSource(
                request.authority_id,
                request.selector,
                request.families,
                hashlib.sha256(selected.content).hexdigest(),
                len(selected.content),
                selected.start_line,
                selected.end_line,
                selected.whole_file,
                segments,
            )
        )
    canonical_manifest = msgspec.json.encode(manifest, order="sorted")
    if current_batch:
        batches.append(_compose_batch(len(batches), tuple(segment for segment, _ in current_batch)))
    return BriefSourcePlan(
        revision,
        hashlib.sha256(canonical_manifest).hexdigest(),
        max_batch_bytes,
        tuple(planned_sources),
        tuple(batches),
    )


def render_brief_source_batch(
    select_source: BriefSourceSelector, plan: BriefSourcePlan, batch_index: int, delivery: BriefSourceDelivery
) -> BriefSourceResult[bytes]:
    if batch_index < 0 or batch_index >= len(plan.batches):
        return BriefSourceFailure(
            BriefSourceErrorCode.BATCH_NOT_FOUND,
            f"Batch {batch_index} is outside the available range 0..{len(plan.batches) - 1}.",
        )
    batch = plan.batches[batch_index]
    if batch.estimated_rendered_byte_count > min(plan.max_batch_bytes, delivery.max_envelope_bytes):
        return BriefSourceFailure(
            BriefSourceErrorCode.PLAN_INVALID,
            f"Batch {batch_index} plans {batch.estimated_rendered_byte_count} rendered bytes, exceeding its payload "
            f"limit of {plan.max_batch_bytes} bytes or this host's SDK limit of {delivery.max_envelope_bytes} bytes.",
        )
    sources = {source.authority_id: source for source in plan.sources}
    rendered_segments: list[tuple[BriefSourceSegment, bytes]] = []
    selected_id: str | None = None
    selected_source: SelectedBriefSource | None = None
    for segment in plan.batches[batch_index].segments:
        source = sources[segment.authority_id]
        if segment.authority_id != selected_id:
            selector = parse_authority_selector(source.selector)
            if isinstance(selector, BriefSourceFailure):
                return selector
            selected = select_source(selector, True)
            if isinstance(selected, BriefSourceFailure):
                return selected
            if (
                hashlib.sha256(selected.content).hexdigest() != source.selected_sha256
                or len(selected.content) != source.selected_byte_count
                or selected.start_line != source.start_line
                or selected.end_line != source.end_line
            ):
                return BriefSourceFailure(
                    BriefSourceErrorCode.SOURCE_CHANGED,
                    f"Authority '{segment.authority_id}' changed after its source plan was created.",
                )
            selected_source = selected
            selected_id = segment.authority_id
        assert selected_source is not None
        content = b"".join(
            line.content for line in selected_source.lines if segment.start_line <= line.number <= segment.end_line
        )
        if (
            len(content) != segment.content_byte_count
            or hashlib.sha256(content).hexdigest() != segment.content_sha256
            or content.endswith(b"\n") != segment.ends_with_newline
        ):
            return BriefSourceFailure(
                BriefSourceErrorCode.SOURCE_CHANGED,
                f"Authority '{segment.authority_id}' changed after its source plan was created.",
            )
        rendered_segments.append((segment, content))
    rendered = _render_segments(tuple(rendered_segments))
    if len(rendered) != plan.batches[batch_index].estimated_rendered_byte_count:
        return BriefSourceFailure(
            BriefSourceErrorCode.PLAN_INVALID,
            f"Batch {batch_index} rendered size does not match its source plan.",
        )
    oversize = _batch_oversize(batch_index, tuple(rendered_segments), plan.max_batch_bytes, delivery)
    if oversize is not None:
        return BriefSourceFailure(
            BriefSourceErrorCode.PLAN_INVALID,
            f"Batch {batch_index} {oversize}. Re-plan the same selected manifest under this host, "
            "or emit using the authorized host that produced the plan.",
        )
    return rendered
