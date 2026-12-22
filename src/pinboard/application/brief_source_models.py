import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import PurePosixPath
from typing import Annotated, Literal, override

import msgspec

from pinboard.domain.errors import DescribedCode


class BriefSourceErrorCode(DescribedCode):
    BATCH_NOT_FOUND = (
        "BRIEF_SOURCE_BATCH_NOT_FOUND",
        "The selected brief-source batch has no record at the requested identity.",
    )
    LINE_TOO_LARGE = ("BRIEF_SOURCE_LINE_TOO_LARGE", "A selected source line exceeds the brief-source batch limit.")
    MANIFEST_INVALID = (
        "BRIEF_SOURCE_MANIFEST_INVALID",
        "The brief-source manifest failed validation for this operation.",
    )
    PLAN_INVALID = ("BRIEF_SOURCE_PLAN_INVALID", "The brief-source plan failed validation for this operation.")
    SELECTOR_INVALID = (
        "BRIEF_SOURCE_SELECTOR_INVALID",
        "The brief-source selector failed validation for this operation.",
    )
    SELECTOR_OVERLAP = ("BRIEF_SOURCE_SELECTOR_OVERLAP", "Two brief-source selectors claim overlapping source content.")
    SOURCE_NOT_UTF8 = ("BRIEF_SOURCE_NOT_UTF8", "Selected brief source bytes cannot be decoded as UTF-8.")
    SOURCE_CHANGED = ("BRIEF_SOURCE_CHANGED", "The selected brief source changed after it was selected.")
    SOURCE_UNREADABLE = (
        "BRIEF_SOURCE_UNREADABLE",
        "The selected brief source could not be read from its selected source.",
    )


@dataclass(frozen=True, slots=True)
class BriefSourceFailure:
    code: BriefSourceErrorCode
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type BriefSourceResult[T] = T | BriefSourceFailure

type BriefSourceManifestSchema = Literal["pinboard-brief-sources/v1"]
type SourceRevision = Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
type BriefSourceIdentity = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
type BriefSourceSelector = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\n]+\z")]
type BriefSourceSha256 = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
type NonNegativeInt = Annotated[int, msgspec.Meta(ge=0)]
type PositiveInt = Annotated[int, msgspec.Meta(ge=1)]


@dataclass(frozen=True, slots=True)
class WholeFileSelector:
    relative_path: PurePosixPath


@dataclass(frozen=True, slots=True)
class HeadingSelector:
    relative_path: PurePosixPath
    heading: str


@dataclass(frozen=True, slots=True)
class LineRangeSelector:
    relative_path: PurePosixPath
    first: int
    last: int


type AuthoritySelector = WholeFileSelector | HeadingSelector | LineRangeSelector

_LINE_RANGE = re.compile(r"/lines/([1-9][0-9]*)-([1-9][0-9]*):([^#]+)")


def parse_authority_selector(value: str) -> BriefSourceResult[AuthoritySelector]:
    range_match = _LINE_RANGE.fullmatch(value)
    relative, separator, heading = value.partition("#")
    if range_match is not None:
        relative = range_match[3]
    relative_path = PurePosixPath(relative)
    if (
        not relative
        or "\x00" in value
        or relative_path.is_absolute()
        or ".." in relative_path.parts
        or not relative_path.parts
        or (separator and not heading)
    ):
        return BriefSourceFailure(
            BriefSourceErrorCode.MANIFEST_INVALID,
            f"Authority selector '{value}' must name a project-relative file, file#literal heading, "
            "or /lines/FIRST-LAST:file with positive inclusive line numbers.",
        )
    if range_match is not None:
        try:
            first, last = int(range_match[1]), int(range_match[2])
        except ValueError:
            first, last = 1, 0
        if first > last:
            return BriefSourceFailure(
                BriefSourceErrorCode.MANIFEST_INVALID,
                f"Authority selector '{value}' must specify usable line numbers in ascending order. "
                "Use /lines/FIRST-LAST:file.",
            )
        return LineRangeSelector(relative_path, first, last)
    if separator:
        return HeadingSelector(relative_path, heading)
    return WholeFileSelector(relative_path)


def _validate_source_identity(
    selector: BriefSourceSelector, families: tuple[BriefSourceIdentity, ...]
) -> AuthoritySelector:
    parsed = parse_authority_selector(selector)
    if isinstance(parsed, BriefSourceFailure):
        raise ValueError(parsed.message)
    if not families or len(set(families)) != len(families):
        raise ValueError("families must contain one or more unique kebab-case values")
    return parsed


class BriefSourceRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: BriefSourceIdentity
    selector: BriefSourceSelector
    families: tuple[BriefSourceIdentity, ...]

    def __post_init__(self) -> None:
        _validate_source_identity(self.selector, self.families)


class BriefSourceManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: BriefSourceManifestSchema
    sources: tuple[BriefSourceRequest, ...]

    def __post_init__(self) -> None:
        authority_ids = tuple(source.authority_id for source in self.sources)
        if not authority_ids or len(set(authority_ids)) != len(authority_ids):
            raise ValueError("sources must contain one or more uniquely identified authorities")


@dataclass(frozen=True, slots=True)
class BriefSourceLine:
    number: int
    content: bytes


@dataclass(frozen=True, slots=True)
class SelectedBriefSource:
    selector: AuthoritySelector
    content: bytes
    start_line: int
    end_line: int
    whole_file: bool
    lines: tuple[BriefSourceLine, ...]


@dataclass(frozen=True, slots=True)
class BriefSourceSegment:
    authority_id: str
    selector: str
    index: int
    start_line: int
    end_line: int
    content_byte_count: int
    content_sha256: str
    ends_with_newline: bool


@dataclass(frozen=True, slots=True)
class PlannedBriefSource:
    authority_id: str
    selector: str
    families: tuple[str, ...]
    selected_sha256: str
    selected_byte_count: int
    start_line: int
    end_line: int
    whole_file: bool
    segments: tuple[BriefSourceSegment, ...]


@dataclass(frozen=True, slots=True)
class BriefSourceBatch:
    index: int
    content_byte_count: int
    estimated_rendered_byte_count: int
    segments: tuple[BriefSourceSegment, ...]


@dataclass(frozen=True, slots=True)
class BriefSourcePlan:
    revision: str | None
    manifest_sha256: str
    max_batch_bytes: int
    sources: tuple[PlannedBriefSource, ...]
    batches: tuple[BriefSourceBatch, ...]


class BriefSourceSegmentView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: BriefSourceIdentity
    selector: BriefSourceSelector
    index: NonNegativeInt
    start_line: NonNegativeInt
    end_line: NonNegativeInt
    content_byte_count: NonNegativeInt
    content_sha256: BriefSourceSha256
    ends_with_newline: bool


class BriefSourceView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: BriefSourceIdentity
    selector: BriefSourceSelector
    families: tuple[BriefSourceIdentity, ...]
    selected_sha256: BriefSourceSha256
    selected_byte_count: NonNegativeInt
    start_line: NonNegativeInt
    end_line: NonNegativeInt
    whole_file: bool
    segments: tuple[BriefSourceSegmentView, ...]

    def __post_init__(self) -> None:
        parsed = _validate_source_identity(self.selector, self.families)
        if self.whole_file != isinstance(parsed, WholeFileSelector):
            raise ValueError("source whole-file flag must match the selector")
        if not self.segments or tuple(segment.index for segment in self.segments) != tuple(range(len(self.segments))):
            raise ValueError("source segments must be nonempty and have contiguous zero-based indexes")
        if any(
            segment.authority_id != self.authority_id or segment.selector != self.selector for segment in self.segments
        ):
            raise ValueError("source segments must repeat their owning authority and selector")
        empty_partition = (
            self.start_line == 0
            and self.end_line == 0
            and len(self.segments) == 1
            and self.segments[0].start_line == 0
            and self.segments[0].end_line == 0
        )
        nonempty_partition = (
            self.start_line >= 1
            and self.end_line >= self.start_line
            and self.segments[0].start_line == self.start_line
            and self.segments[-1].end_line == self.end_line
            and all(segment.end_line >= segment.start_line for segment in self.segments)
            and all(previous.end_line + 1 == following.start_line for previous, following in pairwise(self.segments))
        )
        if not empty_partition and not nonempty_partition:
            raise ValueError("source segments must exactly partition the selected line range in order")
        if sum(segment.content_byte_count for segment in self.segments) != self.selected_byte_count:
            raise ValueError("source segment sizes must equal the selected source size")


class BriefSourceBatchView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    index: NonNegativeInt
    content_byte_count: NonNegativeInt
    estimated_rendered_byte_count: NonNegativeInt
    segments: tuple[BriefSourceSegmentView, ...]

    def __post_init__(self) -> None:
        if not self.segments:
            raise ValueError("source batches must contain at least one segment")
        if sum(segment.content_byte_count for segment in self.segments) != self.content_byte_count:
            raise ValueError("batch segment sizes must equal the batch content size")


class _PlanFields(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    manifest_sha256: BriefSourceSha256
    max_batch_bytes: PositiveInt
    sources: tuple[BriefSourceView, ...]
    batches: tuple[BriefSourceBatchView, ...]

    def __post_init__(self) -> None:
        authority_ids = tuple(source.authority_id for source in self.sources)
        if not authority_ids or len(set(authority_ids)) != len(authority_ids):
            raise ValueError("plan sources must contain one or more uniquely identified authorities")
        if tuple(batch.index for batch in self.batches) != tuple(range(len(self.batches))):
            raise ValueError("source batches must have contiguous zero-based indexes")
        if any(batch.content_byte_count > self.max_batch_bytes for batch in self.batches):
            raise ValueError("source batch content sizes must not exceed the plan limit")
        source_segments = tuple(segment for source in self.sources for segment in source.segments)
        batch_segments = tuple(segment for batch in self.batches for segment in batch.segments)
        if source_segments != batch_segments:
            raise ValueError("source batches must contain every planned segment exactly once in source order")


class CheckoutPlanView(_PlanFields, tag="pinboard-brief-source-plan/v1", tag_field="schema", frozen=True):
    pass


class RevisionPlanView(_PlanFields, tag="pinboard-brief-source-plan/v2", tag_field="schema", frozen=True):
    revision: SourceRevision


type BriefSourcePlanView = CheckoutPlanView | RevisionPlanView


class BriefSourcePlanOutputReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-brief-source-plan-output/v1"]
    destination: str
    created: bool
    plan_sha256: BriefSourceSha256
    plan_byte_count: PositiveInt
    source_count: PositiveInt
    batch_count: PositiveInt
    selected_source_byte_count: NonNegativeInt
