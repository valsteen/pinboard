from dataclasses import replace
from datetime import datetime
from typing import Literal, assert_never

from pinboard.domain import authority_models, routing, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot


def _attempt_token(value: authority_models.AttemptLeaseAuthority) -> work_models.CommandAttemptAuthority:
    return work_models.CommandAttemptAuthority(
        host_epoch=value.host_epoch,
        work_item_id=value.work_item_id,
        item_subject_revision="",
        attempt=value.attempt,
        attempt_subject_revision="",
        task_id=value.task_id,
        host_id=value.host_id,
        lease_id=value.lease_id,
        generation=value.generation,
        expires_at=value.expires_at,
    )


def _same_attempt_token(
    retained: authority_models.AttemptLeaseAuthority, supplied: work_models.CommandAttemptAuthority
) -> bool:
    token = _attempt_token(retained)
    return (
        token.host_epoch,
        token.work_item_id,
        token.attempt,
        token.task_id,
        token.host_id,
        token.lease_id,
        token.generation,
        token.expires_at,
    ) == (
        supplied.host_epoch,
        supplied.work_item_id,
        supplied.attempt,
        supplied.task_id,
        supplied.host_id,
        supplied.lease_id,
        supplied.generation,
        supplied.expires_at,
    )


def decide_attempt_authority(  # noqa: C901, PLR0912
    retained: authority_models.AttemptLeaseAuthority | None,
    counter: int,
    operation: authority_models.AttemptAuthorityOperation,
    *,
    live_attempt: tuple[AttemptId, WorkItemId] | None,
    nonterminal_attempt: tuple[AttemptId, WorkItemId] | None,
    project_host_epoch: int,
) -> DecisionResult[
    authority_models.AttemptAuthorityDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
        DecisionFailureCode.ATTEMPT_LEASE_EXPIRED,
        DecisionFailureCode.LEASE_FENCED,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    match operation:
        case authority_models.AcquireInitialAttemptAuthority(
            host_epoch=host_epoch,
            attempt=attempt,
            work_item_id=item,
            task_id=task_id,
            host_id=host_id,
            lease_id=lease_id,
            acquired_at=acquired_at,
            expires_at=expires_at,
        ):
            if live_attempt != (attempt, item) or project_host_epoch != host_epoch:
                return DecisionFailure(
                    DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
                    "Initial attempt authority requires the exact live attempt and project host epoch.",
                    None,
                )
            if counter != 0 or (
                retained is not None
                and (retained.generation != 0 or retained.state != authority_models.AttemptLeaseStatus.RELEASED)
            ):
                return DecisionFailure(
                    DecisionFailureCode.LEASE_FENCED, "Initial attempt authority is already claimed.", None
                )
            if expires_at <= acquired_at:
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Attempt authority requires a positive bounded interval.",
                    None,
                )
            proposed_replacement = authority_models.AttemptLeaseAuthority(
                host_epoch=host_epoch,
                attempt=attempt,
                work_item_id=item,
                task_id=task_id,
                host_id=host_id,
                lease_id=lease_id,
                generation=1,
                acquired_at=acquired_at,
                expires_at=expires_at,
                state=authority_models.AttemptLeaseStatus.ACTIVE,
            )
            return authority_models.AttemptAuthorityDecision(
                attempt=attempt,
                counter_before=0,
                counter_after=1,
                expected_retained=retained,
                proposed_replacement=proposed_replacement,
            )
        case authority_models.TransferAttemptAuthority(
            current=current,
            task_id=task_id,
            host_id=host_id,
            lease_id=lease_id,
            acquired_at=acquired_at,
            expires_at=expires_at,
        ):
            if retained is None or nonterminal_attempt != (retained.attempt, retained.work_item_id):
                return DecisionFailure(
                    DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
                    "Attempt transfer requires the exact retained nonterminal attempt.",
                    None,
                )
            if (failure := _validate_attempt_transfer(retained, current, acquired_at)) is not None:
                return failure
            assert retained is not None
            if expires_at <= acquired_at:
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Transferred attempt authority requires a positive bounded interval.",
                    None,
                )
            proposed_replacement = replace(
                retained,
                task_id=task_id,
                host_id=host_id,
                lease_id=lease_id,
                generation=counter + 1,
                acquired_at=acquired_at,
                expires_at=expires_at,
                state=authority_models.AttemptLeaseStatus.ACTIVE,
            )
            return authority_models.AttemptAuthorityDecision(
                attempt=retained.attempt,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=proposed_replacement,
            )
        case authority_models.RenewAttemptAuthority(current=current, renewed_at=renewed_at, expires_at=expires_at):
            if (failure := _validate_attempt_change(retained, current, renewed_at)) is not None:
                return failure
            assert retained is not None
            if expires_at <= retained.expires_at:
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Attempt renewal must extend its bounded expiry.",
                    None,
                )
            return authority_models.AttemptAuthorityDecision(
                attempt=retained.attempt,
                counter_before=counter,
                counter_after=counter,
                expected_retained=retained,
                proposed_replacement=replace(retained, expires_at=expires_at),
            )
        case authority_models.ReleaseAttemptAuthority(current=current, released_at=released_at):
            if (failure := _validate_attempt_change(retained, current, released_at)) is not None:
                return failure
            assert retained is not None
            proposed_replacement = replace(
                retained,
                generation=counter + 1,
                expires_at=released_at,
                state=authority_models.AttemptLeaseStatus.RELEASED,
            )
            return authority_models.AttemptAuthorityDecision(
                attempt=retained.attempt,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=proposed_replacement,
            )
        case authority_models.RevokeAttemptAuthority(
            attempt=attempt,
            lease_id=lease_id,
            generation=generation,
            revoked_at=revoked_at,
        ):
            if retained is None or (retained.attempt, retained.lease_id, retained.generation) != (
                attempt,
                lease_id,
                generation,
            ):
                return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Attempt authority is fenced.", None)
            if nonterminal_attempt != (attempt, retained.work_item_id):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Attempt '{attempt}' must be nonterminal to revoke its authority.",
                    FailureDetails(
                        observed=(),
                        mismatches=(FailureMismatch("matching_nonterminal_attempt", True, False),),
                        retry=RetryDisposition.DO_NOT_RETRY,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            proposed_replacement = replace(
                retained,
                generation=counter + 1,
                expires_at=revoked_at,
                state=authority_models.AttemptLeaseStatus.REVOKED,
            )
            return authority_models.AttemptAuthorityDecision(
                attempt=attempt,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=proposed_replacement,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _validate_attempt_change(
    retained: authority_models.AttemptLeaseAuthority | None,
    current: work_models.CommandAttemptAuthority,
    now: datetime,
) -> (
    DecisionFailure[
        Literal[
            DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
            DecisionFailureCode.ATTEMPT_LEASE_EXPIRED,
            DecisionFailureCode.LEASE_FENCED,
        ]
    ]
    | None
):
    if retained is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, "Attempt authority does not exist.", None)
    if retained.state != authority_models.AttemptLeaseStatus.ACTIVE or not _same_attempt_token(retained, current):
        return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Attempt authority is fenced.", None)
    if retained.expires_at <= now:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_LEASE_EXPIRED, "Attempt authority has expired.", None)
    return None


def _validate_attempt_transfer(
    retained: authority_models.AttemptLeaseAuthority | None,
    current: authority_models.InactiveAttemptAuthority,
    now: datetime,
) -> DecisionFailure[Literal[DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, DecisionFailureCode.LEASE_FENCED]] | None:
    if retained is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, "Attempt authority does not exist.", None)
    if retained.state == authority_models.AttemptLeaseStatus.ACTIVE and retained.expires_at > now:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, "Attempt authority remains live.", None)
    expected_state = (
        authority_models.AttemptLeaseStatus.EXPIRED
        if retained.state == authority_models.AttemptLeaseStatus.ACTIVE
        else retained.state
    )
    if expected_state not in {
        authority_models.AttemptLeaseStatus.RELEASED,
        authority_models.AttemptLeaseStatus.REVOKED,
        authority_models.AttemptLeaseStatus.EXPIRED,
    }:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, "Attempt authority is not inactive.", None)
    expected = authority_models.InactiveAttemptAuthority(
        host_epoch=retained.host_epoch,
        attempt=retained.attempt,
        work_item_id=retained.work_item_id,
        task_id=retained.task_id,
        host_id=retained.host_id,
        lease_id=retained.lease_id,
        generation=retained.generation,
        expires_at=retained.expires_at,
        state=expected_state,
    )
    if current != expected:
        return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Attempt authority is fenced.", None)
    return None


def _preparation_token(value: authority_models.PreparationLeaseAuthority) -> work_models.PreparationCommandAuthority:
    return work_models.PreparationCommandAuthority(
        host_epoch=value.host_epoch,
        work_item_id=value.work_item_id,
        definition_revision=value.definition_revision,
        definition_digest=value.definition_digest,
        task_id=value.task_id,
        host_id=value.host_id,
        lease_id=value.lease_id,
        generation=value.generation,
        expires_at=value.expires_at,
    )


def _validate_preparation_change(
    retained: authority_models.PreparationLeaseAuthority | None,
    current: work_models.PreparationCommandAuthority,
    now: datetime,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.LEASE_FENCED]] | None:
    if retained is None:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation authority does not exist.", None)
    if retained.state != authority_models.PreparationLeaseStatus.ACTIVE or _preparation_token(retained) != current:
        return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Preparation authority is fenced.", None)
    if retained.expires_at <= now:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation authority has expired.", None)
    return None


def _validate_preparation_transfer(
    retained: authority_models.PreparationLeaseAuthority | None,
    current: authority_models.InactivePreparationAuthority,
    now: datetime,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.LEASE_FENCED]] | None:
    if retained is None:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation authority does not exist.", None)
    if retained.state == authority_models.PreparationLeaseStatus.ACTIVE and retained.expires_at > now:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation authority remains live.", None)
    state = (
        authority_models.PreparationLeaseStatus.EXPIRED
        if retained.state == authority_models.PreparationLeaseStatus.ACTIVE
        else retained.state
    )
    expected = authority_models.InactivePreparationAuthority(
        host_epoch=retained.host_epoch,
        work_item_id=retained.work_item_id,
        definition_revision=retained.definition_revision,
        definition_digest=retained.definition_digest,
        task_id=retained.task_id,
        host_id=retained.host_id,
        lease_id=retained.lease_id,
        generation=retained.generation,
        expires_at=retained.expires_at,
        state=state,
    )
    if (
        state
        not in {
            authority_models.PreparationLeaseStatus.EXPIRED,
            authority_models.PreparationLeaseStatus.RELEASED,
            authority_models.PreparationLeaseStatus.REVOKED,
        }
        or current != expected
    ):
        return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Preparation authority is fenced.", None)
    return None


def decide_preparation_authority(  # noqa: C901, PLR0912
    retained: authority_models.PreparationLeaseAuthority | None,
    counter: int,
    operation: authority_models.PreparationAuthorityOperation,
    snapshot: LedgerSnapshot | None,
    now: datetime,
) -> DecisionResult[
    authority_models.PreparationAuthorityDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
        DecisionFailureCode.LEASE_FENCED,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    match operation:
        case authority_models.AcquireInitialPreparationAuthority(
            host_epoch=host_epoch,
            work_item_id=item,
            expected_project_revision=expected_project_revision,
            expected_item_subject_revision=expected_item_subject_revision,
            expected_definition_revision=expected_definition_revision,
            expected_definition_digest=expected_definition_digest,
            task_id=task_id,
            host_id=host_id,
            lease_id=lease_id,
            acquired_at=acquired_at,
            expires_at=expires_at,
        ):
            if snapshot is None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation requires ledger state.", None
                )
            item_value = snapshot.work_item(item)
            definition = snapshot.definition(item)
            if snapshot.host_epoch != host_epoch:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "Initial preparation requires the exact dependency-satisfied ready item and definition.",
                    None,
                )
            if snapshot.revision != expected_project_revision:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "Project revision differs from the initial preparation request.",
                    None,
                )
            if item_value is None:
                return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Item '{item}' does not exist.", None)
            if snapshot.subject_revision(item) != expected_item_subject_revision:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' subject revision differs from the initial preparation request.",
                    None,
                )
            if item_value.state != work_models.WorkState.READY:
                return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Item '{item}' is not ready.", None)
            if snapshot.unresolved_replacement(item) is not None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' has an unresolved planned replacement.",
                    None,
                )
            if bool(snapshot.unsatisfied_dependencies(item_value.depends_on)):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' has unsatisfied prerequisites.",
                    None,
                )
            if definition is None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' has no accepted definition.",
                    None,
                )
            if definition.revision != expected_definition_revision:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' definition revision differs from the initial preparation request.",
                    None,
                )
            if definition.digest != expected_definition_digest:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{item}' definition digest differs from the initial preparation request.",
                    None,
                )
            if isinstance(route := routing.require_route_facts(definition), DecisionFailure):
                return route
            if counter != 0 or retained is not None:
                return DecisionFailure(
                    DecisionFailureCode.LEASE_FENCED, "Initial preparation is already claimed.", None
                )
            if expires_at <= acquired_at:
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Preparation authority requires a positive bounded interval.",
                    None,
                )
            proposed_replacement = authority_models.PreparationLeaseAuthority(
                host_epoch=host_epoch,
                work_item_id=item,
                definition_revision=definition.revision,
                definition_digest=definition.digest,
                task_id=task_id,
                host_id=host_id,
                lease_id=lease_id,
                generation=1,
                acquired_at=acquired_at,
                expires_at=expires_at,
                state=authority_models.PreparationLeaseStatus.ACTIVE,
            )
            return authority_models.PreparationAuthorityDecision(
                work_item_id=item,
                counter_before=0,
                counter_after=1,
                expected_retained=None,
                proposed_replacement=proposed_replacement,
            )
        case authority_models.TransferPreparationAuthority(
            current=current,
            task_id=task_id,
            host_id=host_id,
            lease_id=lease_id,
            acquired_at=acquired_at,
            expires_at=expires_at,
        ):
            if snapshot is None or retained is None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation transfer is unavailable.", None
                )
            if (failure := _validate_preparation_transfer(retained, current, now)) is not None:
                return failure
            item_value = snapshot.work_item(retained.work_item_id)
            definition = snapshot.definition(retained.work_item_id)
            if item_value is not None and item_value.state == work_models.WorkState.PAUSED:
                paused_attempt = None if item_value.attempt is None else snapshot.attempt(item_value.attempt)
                if paused_attempt is not None and paused_attempt.protected_candidate_revision is not None:
                    guidance = (
                        "Continue its existing attempt: resolve the pause condition and resume back to review with "
                        "its protected candidate intact (or revise the item definition and rebind if scope changed)."
                    )
                else:
                    guidance = (
                        "Continue its existing attempt: replace and rebind the brief first if scope or Git lineage "
                        "changed, then resume when available."
                    )
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{retained.work_item_id}' is paused, not ready for preparation. {guidance}",
                    None,
                )
            if item_value is not None and item_value.state == work_models.WorkState.ACTIVE:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    f"Item '{retained.work_item_id}' has an active attempt, and preparation authority transfers only "
                    "for a ready, unstarted item. Inspect the active attempt and follow its returned continuation: "
                    "if its brief or Git lineage is stale, publish a replacement brief and use rebind-attempt first.",
                    None,
                )
            if (
                item_value is None
                or item_value.state != work_models.WorkState.READY
                or snapshot.unresolved_replacement(retained.work_item_id) is not None
                or bool(snapshot.unsatisfied_dependencies(item_value.depends_on))
                or definition is None
                or expires_at <= acquired_at
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation cannot be transferred.", None
                )
            if isinstance(route := routing.require_route_facts(definition), DecisionFailure):
                return route
            proposed_replacement = replace(
                retained,
                definition_revision=definition.revision,
                definition_digest=definition.digest,
                task_id=task_id,
                host_id=host_id,
                lease_id=lease_id,
                generation=counter + 1,
                acquired_at=acquired_at,
                expires_at=expires_at,
                state=authority_models.PreparationLeaseStatus.ACTIVE,
            )
            return authority_models.PreparationAuthorityDecision(
                work_item_id=retained.work_item_id,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=proposed_replacement,
            )
        case authority_models.RenewPreparationAuthority(current=current, renewed_at=renewed_at, expires_at=expires_at):
            if (failure := _validate_preparation_change(retained, current, now)) is not None:
                return failure
            assert retained is not None
            if expires_at <= renewed_at or expires_at <= retained.expires_at:
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Preparation renewal must extend its bounded expiry.",
                    None,
                )
            return authority_models.PreparationAuthorityDecision(
                work_item_id=retained.work_item_id,
                counter_before=counter,
                counter_after=counter,
                expected_retained=retained,
                proposed_replacement=replace(retained, expires_at=expires_at),
            )
        case authority_models.ReleasePreparationAuthority(current=current, released_at=released_at):
            if (failure := _validate_preparation_change(retained, current, now)) is not None:
                return failure
            assert retained is not None
            return authority_models.PreparationAuthorityDecision(
                work_item_id=retained.work_item_id,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=replace(
                    retained,
                    generation=counter + 1,
                    expires_at=released_at,
                    state=authority_models.PreparationLeaseStatus.RELEASED,
                ),
            )
        case authority_models.RevokePreparationAuthority(
            work_item_id=item,
            lease_id=lease_id,
            generation=generation,
            revoked_at=revoked_at,
        ):
            if snapshot is None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE, "Preparation revocation is unavailable.", None
                )
            if retained is None or (retained.work_item_id, retained.lease_id, retained.generation) != (
                item,
                lease_id,
                generation,
            ):
                return DecisionFailure(DecisionFailureCode.LEASE_FENCED, "Preparation authority is fenced.", None)
            return authority_models.PreparationAuthorityDecision(
                work_item_id=item,
                counter_before=counter,
                counter_after=counter + 1,
                expected_retained=retained,
                proposed_replacement=replace(
                    retained,
                    generation=counter + 1,
                    expires_at=revoked_at,
                    state=authority_models.PreparationLeaseStatus.REVOKED,
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
