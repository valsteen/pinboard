"""Pure domain checks for return-for-correction preconditions and consolidation gating."""

from typing import Literal

from pinboard.domain import work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    RetryDisposition,
)


def validate_return_preconditions(
    authorities: tuple[work_models.AttemptAuthority, ...],
    attempt: work_models.AttemptRecord | None,
    value: work_models.ReturnForCorrectionInput,
) -> (
    DecisionFailure[
        Literal[DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED, DecisionFailureCode.TRANSITION_INPUT_INVALID]
    ]
    | None
):
    if len(authorities) != 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Returning a review requires exactly one current attempt-authority record to fence.",
            None,
        )
    if attempt is None or attempt.protected_candidate_revision is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Returning a review requires the exact protected candidate.",
            None,
        )
    if not (value.consolidation_required and value.consolidation_decision is None):
        return None
    message = (
        "Repeated correction returns require an explicit consolidation_decision "
        "(kind='consolidate' with seam and target_owner, or kind='patch-forward' with reason)."
    )
    if value.diagnostic_summary:
        message = f"{message} {value.diagnostic_summary}"
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=(),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )
