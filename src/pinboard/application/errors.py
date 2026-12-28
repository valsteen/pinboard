"""Storage- and transport-independent application failure codes and records."""

from dataclasses import dataclass
from typing import override

from pinboard.domain.errors import DescribedCode


class WorkStoreError(RuntimeError):
    """Infrastructure failure owned by the work-store port."""

    retryable = False
    invariant_violation = False
    write_unconfirmed = False


class WorkBriefErrorCode(DescribedCode):
    BRIEF_INVALID = ("WORK_BRIEF_INVALID", "The canonical work brief failed validation for this operation.")
    BRIEF_NOT_CANONICAL = (
        "WORK_BRIEF_NOT_CANONICAL",
        "The canonical work brief does not match the canonical representation.",
    )
    REVIEW_INVALID = (
        "WORK_BRIEF_REVIEW_INVALID",
        "The independent work-brief review failed validation for this operation.",
    )
    REVIEW_NOT_CANONICAL = (
        "WORK_BRIEF_REVIEW_NOT_CANONICAL",
        "The independent work-brief review does not match the canonical representation.",
    )
    REVIEW_NOT_INDEPENDENT = (
        "WORK_BRIEF_REVIEW_NOT_INDEPENDENT",
        "The independent work-brief review was not supplied by a separate reviewer.",
    )
    REVIEW_STALE = (
        "WORK_BRIEF_REVIEW_STALE",
        "The independent work-brief review no longer matches the current recorded revision.",
    )


class ReviewEvidenceErrorCode(DescribedCode):
    """Readiness and package defects in review evidence, which brief and brief-review reads never produce."""

    REVIEW_NOT_READY = (
        "WORK_BRIEF_REVIEW_NOT_READY",
        "The independent work-brief review has not satisfied the recorded review prerequisites.",
    )
    PACKAGE_INVALID = (
        "CHECKPOINT_REVIEW_PACKAGE_INVALID",
        "The checkpoint review package failed validation for this operation.",
    )
    PACKAGE_NOT_CANONICAL = (
        "CHECKPOINT_REVIEW_PACKAGE_NOT_CANONICAL",
        "The checkpoint review package does not match the canonical representation.",
    )
    PACKAGE_PROVENANCE_INVALID = (
        "CHECKPOINT_REVIEW_PACKAGE_PROVENANCE_INVALID",
        "The checkpoint package does not match its referenced candidate, review, or accepted evidence.",
    )


@dataclass(frozen=True, slots=True)
class WorkBriefFailure:
    code: WorkBriefErrorCode
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


@dataclass(frozen=True, slots=True)
class ReviewEvidenceFailure:
    code: ReviewEvidenceErrorCode
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"
