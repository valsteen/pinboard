from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pinboard.application import artifact_identity, stored_state, work_brief_models
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId


@dataclass(frozen=True, slots=True)
class NewArtifact:
    kind: work_models.ArtifactKind
    key: str
    revision: int
    suffix: str
    content: bytes


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    kind: work_models.ArtifactKind
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int
    content: bytes


@dataclass(frozen=True, slots=True)
class PreparedArtifactIdentity:
    """Content identity available before acceptance assigns a reference ID."""

    selector: str
    content_sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class VerifiedArtifactContents:
    """Verified available contents and explicitly purged identities from one snapshot."""

    available: Mapping[ArtifactRefId, bytes]
    purged: frozenset[ArtifactRefId]


@dataclass(frozen=True, slots=True)
class ArtifactPayloadFailure:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class BriefArtifactRef:
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int
    kind: Literal[work_models.ArtifactKind.BRIEF]


@dataclass(frozen=True, slots=True)
class ResultArtifactRef:
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int
    content: bytes
    kind: Literal[work_models.ArtifactKind.RESULT] = field(init=False, default=work_models.ArtifactKind.RESULT)


@dataclass(frozen=True, slots=True)
class EvidenceArtifactRef:
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int
    content: bytes
    kind: Literal[work_models.ArtifactKind.EVIDENCE] = field(init=False, default=work_models.ArtifactKind.EVIDENCE)


@dataclass(frozen=True, slots=True)
class CheckpointArtifacts:
    candidate: EvidenceArtifactRef
    result: ResultArtifactRef
    review: EvidenceArtifactRef
    package: EvidenceArtifactRef


@dataclass(frozen=True, slots=True)
class CompletionArtifacts:
    result: ResultArtifactRef
    review: EvidenceArtifactRef
    package: EvidenceArtifactRef


@dataclass(frozen=True, slots=True)
class VerifiedCompletionArtifact:
    package: EvidenceArtifactRef
    candidate_recorded_at: datetime


@dataclass(frozen=True, slots=True)
class WorkBriefIdentity:
    attempt_id: str
    item_id: str
    branch: str
    base_revision: str
    accepted_scope_revision: int
    accepted_scope_digest: str
    phasing_owners: tuple[work_brief_models.OwningItem, ...]


@dataclass(frozen=True, slots=True)
class CurrentAttemptWorkBriefIdentity(WorkBriefIdentity):
    artifact_ref_id: ArtifactRefId
    disposition: Literal["continue", "terminal", "final-human-steps"]


def unsupported_available_archive(
    references: tuple[stored_state.ArtifactReference, ...],
    purged: frozenset[ArtifactRefId],
) -> work_brief_models.ReviewEvidenceFailure | None:
    for reference in references:
        if reference.artifact_ref_id not in purged and artifact_identity.archive_attempt_ids(reference.owners):
            return work_brief_models.ReviewEvidenceFailure(
                work_brief_models.ReviewEvidenceErrorCode.PACKAGE_PROVENANCE_INVALID,
                f"Available historical archive '{reference.selector}' has an unsupported payload. Preserve its bytes.",
            )
    return None
