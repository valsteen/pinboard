"""Dormant alternatives of shared released tags for schema verification.

The application owns current commit snapshots and correction reviews. These models
describe the other published shapes of those same tags for the schema freeze.
"""

from typing import Annotated, Literal

import msgspec

from pinboard.application import work_brief_models
from pinboard.application.candidate_snapshots import NonEmptyLine
from pinboard.domain import history


class HistoricalWorkingTreeCandidateSnapshotV1(
    msgspec.Struct,
    tag="working-tree",
    tag_field="candidate_kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    schema: Literal["pinboard-candidate-snapshot/v1"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-sha256:[0-9a-f]{64}\z")]
    branch: NonEmptyLine
    preimage_revision: NonEmptyLine
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes


class HistoricalWorkBriefReviewV2(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief-review/v2"]
    attempt_id: work_brief_models.KebabId
    checkpoint_id: work_brief_models.KebabId
    checkpoint_sha256: work_brief_models.Sha256
    reviewed_authority_set_sha256: work_brief_models.Sha256
    reviewer_task_id: work_brief_models.NonEmptyLine
    status: Literal["complete"]
    verdict: Literal["ready"]
    coverage: Annotated[tuple[work_brief_models.ReviewCoverageResult, ...], msgspec.Meta(min_length=1)]


class HistoricalPortableArtifactIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of portable artifact identity decoupled from live models."""

    role: Literal["accepted-brief", "candidate", "result", "implementation-review", "brief-review"]
    kind: Literal["brief", "result", "evidence"]
    key: work_brief_models.NonEmptyLine
    revision: work_brief_models.PositiveInt
    selector: work_brief_models.NonEmptyLine
    content_sha256: work_brief_models.Sha256
    size_bytes: work_brief_models.NonNegativeInt


class HistoricalReasonInputPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of return-for-correction input decoupled from live action models."""

    reason: history.RecordText


class HistoricalCorrectionSourceReviewV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-correction-source-review/v1"]
    contract_review: HistoricalWorkBriefReviewV2
    starting_candidate: HistoricalPortableArtifactIdentity
    correction_input: HistoricalReasonInputPayload
    assessment: work_brief_models.NonEmptyText
