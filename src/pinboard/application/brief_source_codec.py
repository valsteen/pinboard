"""Source-plan boundary conversion and canonical plan bytes."""

from dataclasses import dataclass
from typing import assert_never

import msgspec

from pinboard.application import brief_source_models as models


def _segment_view(segment: models.BriefSourceSegment) -> models.BriefSourceSegmentView:
    return models.BriefSourceSegmentView(
        segment.authority_id,
        segment.selector,
        segment.index,
        segment.start_line,
        segment.end_line,
        segment.content_byte_count,
        segment.content_sha256,
        segment.ends_with_newline,
    )


def project_brief_source_plan(plan: models.BriefSourcePlan) -> models.BriefSourcePlanView:
    sources = tuple(
        models.BriefSourceView(
            source.authority_id,
            source.selector,
            source.families,
            source.selected_sha256,
            source.selected_byte_count,
            source.start_line,
            source.end_line,
            source.whole_file,
            tuple(_segment_view(segment) for segment in source.segments),
        )
        for source in plan.sources
    )
    batches = tuple(
        models.BriefSourceBatchView(
            batch.index,
            batch.content_byte_count,
            batch.estimated_rendered_byte_count,
            tuple(_segment_view(segment) for segment in batch.segments),
        )
        for batch in plan.batches
    )
    if plan.revision is None:
        return models.CheckoutPlanView(plan.manifest_sha256, plan.max_batch_bytes, sources, batches)
    return models.RevisionPlanView(plan.manifest_sha256, plan.max_batch_bytes, sources, batches, plan.revision)


def plan_from_view(plan: models.BriefSourcePlanView) -> models.BriefSourcePlan:
    def segment_from_view(segment: models.BriefSourceSegmentView) -> models.BriefSourceSegment:
        return models.BriefSourceSegment(
            segment.authority_id,
            segment.selector,
            segment.index,
            segment.start_line,
            segment.end_line,
            segment.content_byte_count,
            segment.content_sha256,
            segment.ends_with_newline,
        )

    sources = tuple(
        models.PlannedBriefSource(
            source.authority_id,
            source.selector,
            source.families,
            source.selected_sha256,
            source.selected_byte_count,
            source.start_line,
            source.end_line,
            source.whole_file,
            tuple(segment_from_view(segment) for segment in source.segments),
        )
        for source in plan.sources
    )
    batches = tuple(
        models.BriefSourceBatch(
            batch.index,
            batch.content_byte_count,
            batch.estimated_rendered_byte_count,
            tuple(segment_from_view(segment) for segment in batch.segments),
        )
        for batch in plan.batches
    )
    match plan:
        case models.CheckoutPlanView():
            revision = None
        case models.RevisionPlanView(revision=revision):
            pass
        case _ as unreachable:
            assert_never(unreachable)
    return models.BriefSourcePlan(revision, plan.manifest_sha256, plan.max_batch_bytes, sources, batches)


@dataclass(frozen=True, slots=True)
class BriefSourcePlanDecodeFailure:
    error: msgspec.DecodeError | ValueError


def decode_brief_source_plan(raw: bytes) -> models.BriefSourcePlan | BriefSourcePlanDecodeFailure:
    """Decode a saved plan or return the original validation detail."""
    try:
        return plan_from_view(msgspec.json.decode(raw, type=models.BriefSourcePlanView))
    except (msgspec.DecodeError, ValueError) as error:
        return BriefSourcePlanDecodeFailure(error)


def encode_brief_source_plan(plan: models.BriefSourcePlan) -> bytes:
    return msgspec.json.format(msgspec.json.encode(project_brief_source_plan(plan), order="sorted"), indent=2) + b"\n"
