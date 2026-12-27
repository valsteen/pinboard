"""Typed failure and effect evidence at the dispatch adapter boundary."""

from dataclasses import dataclass
from typing import Literal, override

from pinboard.application.artifact_publication import PublishedFailureDetails
from pinboard.domain.errors import (
    DecisionFailureCode,
    DescribedCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)


class DispatchErrorCode(DescribedCode):
    DISPATCH_ACTION_INVALID = (
        "DISPATCH_ACTION_INVALID",
        "The dispatch action receipt failed validation for this operation.",
    )
    DISPATCH_ACTION_UNAVAILABLE = (
        "DISPATCH_ACTION_UNAVAILABLE",
        "The selected dispatch action is not legal for the current attempt.",
    )
    DISPATCH_ATTEMPT_NOT_ACTIVE = (
        "DISPATCH_ATTEMPT_NOT_ACTIVE",
        "The selected attempt is not active for worker dispatch.",
    )
    DISPATCH_AUTHORITY_STALE = (
        "DISPATCH_AUTHORITY_STALE",
        "The dispatch authority no longer matches the current recorded revision.",
    )
    DISPATCH_AUTHORITY_UNREADABLE = (
        "DISPATCH_AUTHORITY_UNREADABLE",
        "The dispatch authority could not be read from its selected source.",
    )
    DISPATCH_BASE_REVISION_MISMATCH = (
        "DISPATCH_BASE_REVISION_MISMATCH",
        "The checkout base revision does not match the recorded attempt or request facts.",
    )
    DISPATCH_BRANCH_MISMATCH = (
        "DISPATCH_BRANCH_MISMATCH",
        "The checkout branch does not match the recorded attempt or request facts.",
    )
    DISPATCH_BRIEF_INVALID = (
        "DISPATCH_BRIEF_INVALID",
        "The accepted dispatch brief failed validation for this operation.",
    )
    DISPATCH_BRIEF_MISSING = ("DISPATCH_BRIEF_MISSING", "The attempt has no accepted brief for worker dispatch.")
    DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID = (
        "DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID",
        "The selected correction history or brief-review arguments are invalid for this dispatch.",
    )
    DISPATCH_BRIEF_REVIEW_COLLISION = (
        "DISPATCH_BRIEF_REVIEW_COLLISION",
        "The independent dispatch brief review conflicts with an existing publication.",
    )
    DISPATCH_BRIEF_REVIEW_INVALID = (
        "DISPATCH_BRIEF_REVIEW_INVALID",
        "The independent dispatch brief review failed validation for this operation.",
    )
    DISPATCH_BRIEF_REVIEW_MISSING = (
        "DISPATCH_BRIEF_REVIEW_MISSING",
        "The independent dispatch brief review is required but has no selected record.",
    )
    DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT = (
        "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT",
        "The independent dispatch brief review was not supplied by a separate reviewer.",
    )
    DISPATCH_BRIEF_REVIEW_NOT_READY = (
        "DISPATCH_BRIEF_REVIEW_NOT_READY",
        "The independent dispatch brief review has not satisfied the recorded review prerequisites.",
    )
    DISPATCH_BRIEF_REVIEW_STALE = (
        "DISPATCH_BRIEF_REVIEW_STALE",
        "The independent dispatch brief review no longer matches the current recorded revision.",
    )
    DISPATCH_CHECKOUT_MISSING = (
        "DISPATCH_CHECKOUT_MISSING",
        "The declared worker checkout does not exist at its selected path.",
    )
    DISPATCH_CHECKOUT_MISMATCH = (
        "DISPATCH_CHECKOUT_MISMATCH",
        "The worker checkout does not match the recorded attempt or request facts.",
    )
    DISPATCH_CHECKPOINT_MISSING = (
        "DISPATCH_CHECKPOINT_MISSING",
        "The accepted brief does not contain the requested checkpoint.",
    )
    DISPATCH_PROMPT_NOT_CANONICAL = (
        "DISPATCH_PROMPT_NOT_CANONICAL",
        "The worker prompt does not match the canonical representation.",
    )
    DISPATCH_REVIEW_READ_FAILED = (
        "DISPATCH_REVIEW_READ_FAILED",
        "The selected dispatch brief review could not be read or verified.",
    )
    DISPATCH_PROMPT_PUBLICATION_FAILED = (
        "DISPATCH_PROMPT_PUBLICATION_FAILED",
        "The worker prompt could not be published; inspect changed surfaces before retrying.",
    )
    DISPATCH_AUTHORITY_RECHECK_FAILED = (
        "DISPATCH_AUTHORITY_RECHECK_FAILED",
        "Dispatch authority could not be verified again before prompt publication.",
    )
    DISPATCH_BINDING_FAILED = (
        "DISPATCH_BINDING_FAILED",
        "The selected dispatch review binding could not be written.",
    )
    STALE_ACTION = ("STALE_ACTION", "The selected action receipt no longer matches the current subject revision.")


type DispatchFailureCode = DispatchErrorCode | DecisionFailureCode


@dataclass(frozen=True, slots=True)
class DispatchFailure:
    code: DispatchFailureCode
    message: str
    # Published details mark a failure after publication changed durable surfaces; plain details are unchanged.
    details: FailureDetails | PublishedFailureDetails | None

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type DispatchResult[T] = T | DispatchFailure


@dataclass(frozen=True, slots=True)
class CorrectionReadDetails:
    observed: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]
    retry: Literal[RetryDisposition.CORRECT_INPUT]


@dataclass(frozen=True, slots=True)
class CorrectionReadFailure:
    """A failed correction or returned-evidence read; each one asks the caller to correct its selection or binding.

    Dispatch paths that share these reads report the same facts as a ``DispatchFailure``.
    """

    code: DispatchErrorCode
    message: str
    details: CorrectionReadDetails | None

    def dispatch_failure(self) -> DispatchFailure:
        details = self.details
        return DispatchFailure(
            self.code,
            self.message,
            None
            if details is None
            else FailureDetails(
                observed=details.observed,
                mismatches=details.mismatches,
                retry=details.retry,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
