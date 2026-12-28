import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, assert_never, override

import msgspec

from pinboard.application import action_models, landing_decisions, stored_state
from pinboard.application.brief_source_models import BriefSourceFailure, parse_authority_selector
from pinboard.domain import history, work_models
from pinboard.domain.errors import DescribedCode
from pinboard.domain.history import RecordText
from pinboard.domain.identifiers import RuntimeIdentity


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


type WorkBriefResult[T] = T | WorkBriefFailure


@dataclass(frozen=True, slots=True)
class BriefSourceBindingDecodeFailure:
    context: str
    error: msgspec.DecodeError | ValueError


@dataclass(frozen=True, slots=True)
class ReviewEvidenceFailure:
    code: ReviewEvidenceErrorCode
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type ReviewEvidenceResult[T] = T | ReviewEvidenceFailure
# History closure reads decode accepted briefs and validate review packages, so they carry either family.
type BriefEvidenceResult[T] = T | WorkBriefFailure | ReviewEvidenceFailure
type WorkBriefJsonValue = bool | int | float | str | list[WorkBriefJsonValue] | dict[str, WorkBriefJsonValue] | None

type NonEmptyText = Annotated[str, msgspec.Meta(min_length=1)]
type NonEmptyLine = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A\S(?:[^\n]*\S)?\z")]
type KebabId = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
type Sha256 = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
type PositiveInt = Annotated[int, msgspec.Meta(ge=1)]
type NonNegativeInt = Annotated[int, msgspec.Meta(ge=0)]
type NonEmptyTexts = Annotated[tuple[NonEmptyText, ...], msgspec.Meta(min_length=1)]

PROHIBITION: re.Pattern[str] = re.compile(
    r"\b(?:must not|do not|cannot|never|prohibition|prohibited)\b",
    re.IGNORECASE,
)
GIT_COMMIT_REVISION: re.Pattern[str] = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


class AcceptedScope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: PositiveInt
    digest: Sha256


class NoArchitectureImpact(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="none",
    tag_field="kind",
):
    reason: NonEmptyText


class ReadOnlyArchitecture(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="read-only",
    tag_field="kind",
):
    selector: NonEmptyLine
    reason: NonEmptyText


class UpdateRequiredArchitecture(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="update-required",
    tag_field="kind",
):
    selector: NonEmptyLine
    reason: NonEmptyText


type ArchitectureImpact = NoArchitectureImpact | ReadOnlyArchitecture | UpdateRequiredArchitecture


class AcceptedScopeAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="accepted-scope",
    tag_field="kind",
):
    item_id: KebabId
    scope_revision: PositiveInt


class AuthorityAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="authority",
    tag_field="kind",
):
    authority_id: KebabId
    family: KebabId


class RepositoryPolicyAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="repository-policy",
    tag_field="kind",
):
    authority_id: KebabId
    family: KebabId


class ExistingConsumerAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="existing-consumer",
    tag_field="kind",
):
    authority_id: KebabId
    family: KebabId


type AuthorizationBasis = (
    AcceptedScopeAuthorization | AuthorityAuthorization | RepositoryPolicyAuthorization | ExistingConsumerAuthorization
)


class ContractRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    invariant: NonEmptyText
    authority: NonEmptyText
    consumer: NonEmptyText
    failure: NonEmptyText
    verification: NonEmptyText
    revalidation: NonEmptyText
    authorization_basis: AuthorizationBasis


class VerificationRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authorization_basis: AuthorizationBasis
    obligation: NonEmptyText


class AcceptanceCriterion(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    number: PositiveInt
    requirement: NonEmptyText


class ReviewedAuthority(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: KebabId
    selector: NonEmptyLine
    reviewed_sha256: Sha256
    families: Annotated[tuple[KebabId, ...], msgspec.Meta(min_length=1)]


@dataclass(frozen=True, slots=True)
class ReviewedAuthoritySelectionFailure:
    authority_id: str
    selector: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReviewedAuthorityDigestMismatch:
    authority_id: str
    selector: str
    expected_sha256: str
    observed_sha256: str


type ReviewedAuthorityValidationFailure = ReviewedAuthoritySelectionFailure | ReviewedAuthorityDigestMismatch


class ContractRefCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract-ref",
    tag_field="disposition",
):
    """Point at the owning contract by its 1-based position in checkpoint.contracts."""

    contract: PositiveInt


class CompatibilityInvariantCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract",
    tag_field="disposition",
):
    """Read-only retained form that repeats the owning contract's invariant text.

    Declared here, beside the current variants, because the shared owner union that retained briefs and review
    records decode through must name it. Publication refuses it for new briefs. Remove it when no retained brief or
    review record uses the invariant-text form.
    """

    contract_invariant: NonEmptyText


class AcceptanceCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="acceptance",
    tag_field="disposition",
):
    criterion: PositiveInt


class DeferredCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="deferred",
    tag_field="disposition",
):
    deferral_id: KebabId


class NotApplicableCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="not-applicable",
    tag_field="disposition",
):
    reason: NonEmptyText


type CoverageOwner = (
    ContractRefCoverageOwner
    | AcceptanceCoverageOwner
    | DeferredCoverageOwner
    | NotApplicableCoverageOwner
    | CompatibilityInvariantCoverageOwner
)


class CoverageRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: KebabId
    family: KebabId
    distinction: NonEmptyText
    consumer: NonEmptyText
    owner: CoverageOwner
    counterexample: NonEmptyText


class LifecycleRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    operation: KebabId
    source_state: NonEmptyText
    authority: NonEmptyText
    evidence: NonEmptyText
    effects: NonEmptyText
    illegal_sibling: NonEmptyText


class NoLifecyclePartition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="not-applicable",
    tag_field="kind",
):
    reason: NonEmptyText


class RequiredLifecyclePartition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="required",
    tag_field="kind",
):
    operations: Annotated[tuple[LifecycleRecord, ...], msgspec.Meta(min_length=1)]


type LifecyclePartition = NoLifecyclePartition | RequiredLifecyclePartition


class Deferral(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    deferral_id: KebabId
    reason: NonEmptyText
    reopen_when: NonEmptyText


class ContractRefObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract-ref",
    tag_field="kind",
):
    """Point at the discharging contract by its 1-based position in checkpoint.contracts."""

    contract: PositiveInt


class CompatibilityInvariantObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract",
    tag_field="kind",
):
    """Historical target that repeats the discharging contract's invariant text."""

    invariant: NonEmptyText


class CriterionObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="criterion",
    tag_field="kind",
):
    number: PositiveInt


class DeferralObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="deferral",
    tag_field="kind",
):
    deferral_id: KebabId


type ObligationTarget = (
    ContractRefObligationTarget
    | CriterionObligationTarget
    | DeferralObligationTarget
    | CompatibilityInvariantObligationTarget
)


class ObligationCorrespondence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Correspondence for the released v3 through v5 briefs."""

    obligation_id: KebabId
    target: ObligationTarget


class CheckpointPhasingObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="checkpoint-phasing",
    tag_field="kind",
):
    """Assign the obligation to the same item's remaining checkpoint work."""

    remaining_work: NonEmptyText


type CurrentObligationTarget = (
    ContractRefObligationTarget
    | CriterionObligationTarget
    | DeferralObligationTarget
    | CheckpointPhasingObligationTarget
)


class CurrentObligationCorrespondence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    obligation_id: KebabId
    target: CurrentObligationTarget


class ContinueCheckpointDisposition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="continue",
    tag_field="kind",
):
    remaining_work: NonEmptyText


class TerminalCheckpointDisposition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="terminal",
    tag_field="kind",
):
    pass


class FinalHumanStep(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    step_id: KebabId
    description: NonEmptyText


class FinalHumanStepsDisposition(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="final-human-steps", tag_field="kind"
):
    steps: Annotated[tuple[FinalHumanStep, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        if len({step.step_id for step in self.steps}) != len(self.steps):
            raise ValueError("Final human step identities must be unique.")


type CheckpointDisposition = ContinueCheckpointDisposition | TerminalCheckpointDisposition | FinalHumanStepsDisposition


class LocalCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="local",
    tag_field="boundary",
):
    checkpoint_id: KebabId
    title: NonEmptyLine
    architecture_impact: ArchitectureImpact
    outcome_description: NonEmptyText
    disposition: CheckpointDisposition
    acceptance_criteria: Annotated[tuple[AcceptanceCriterion, ...], msgspec.Meta(min_length=1)]
    verification: Annotated[tuple[VerificationRecord, ...], msgspec.Meta(min_length=1)]
    deferrals: tuple[Deferral, ...]


class CrossBoundaryCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="cross-boundary",
    tag_field="boundary",
):
    checkpoint_id: KebabId
    title: NonEmptyLine
    architecture_impact: ArchitectureImpact
    outcome: Literal["independently-buildable"]
    outcome_description: NonEmptyText
    disposition: CheckpointDisposition
    contracts: Annotated[tuple[ContractRecord, ...], msgspec.Meta(min_length=1)]
    acceptance_criteria: Annotated[tuple[AcceptanceCriterion, ...], msgspec.Meta(min_length=1)]
    reviewed_authorities: Annotated[tuple[ReviewedAuthority, ...], msgspec.Meta(min_length=1)]
    coverage: Annotated[tuple[CoverageRecord, ...], msgspec.Meta(min_length=1)]
    lifecycle_partition: LifecyclePartition
    verification: Annotated[tuple[VerificationRecord, ...], msgspec.Meta(min_length=1)]
    deferrals: tuple[Deferral, ...]


type WorkBriefCheckpoint = LocalCheckpoint | CrossBoundaryCheckpoint


def _validate_authorization(
    basis: AuthorizationBasis,
    brief: ReadableWorkBrief,
    authority_keys: frozenset[tuple[str, str]],
) -> None:
    match basis:
        case AcceptedScopeAuthorization(item_id=item_id, scope_revision=scope_revision):
            if item_id != brief.item_id or scope_revision != brief.accepted_scope.revision:
                raise ValueError("Accepted-scope authorization does not match the work brief identity.")
        case (
            AuthorityAuthorization(authority_id=authority_id, family=family)
            | RepositoryPolicyAuthorization(authority_id=authority_id, family=family)
            | ExistingConsumerAuthorization(authority_id=authority_id, family=family)
        ):
            if (authority_id, family) not in authority_keys:
                raise ValueError(f"Authorization references unknown authority family '{authority_id}#{family}'.")
        case _ as unreachable:
            assert_never(unreachable)


def _validate_architecture_impact(impact: ArchitectureImpact) -> None:
    match impact:
        case NoArchitectureImpact():
            return
        case ReadOnlyArchitecture(selector=selector) | UpdateRequiredArchitecture(selector=selector):
            if isinstance(failure := parse_authority_selector(selector), BriefSourceFailure):
                raise ValueError(f"Architecture impact selector is invalid: {failure.message}")
        case _ as unreachable:
            assert_never(unreachable)


def _validate_common_checkpoint(checkpoint: ReadableCheckpoint) -> tuple[frozenset[int], frozenset[str]]:
    _validate_architecture_impact(checkpoint.architecture_impact)
    criterion_numbers = tuple(value.number for value in checkpoint.acceptance_criteria)
    if len(set(criterion_numbers)) != len(criterion_numbers):
        raise ValueError("Acceptance criterion numbers must be unique.")
    deferral_ids = tuple(value.deferral_id for value in checkpoint.deferrals)
    if len(set(deferral_ids)) != len(deferral_ids):
        raise ValueError("Deferral identities must be unique.")
    return frozenset(criterion_numbers), frozenset(deferral_ids)


def _reviewed_authority_keys(checkpoint: ReadableCrossBoundaryCheckpoint) -> frozenset[tuple[str, str]]:
    authority_ids = tuple(value.authority_id for value in checkpoint.reviewed_authorities)
    if len(set(authority_ids)) != len(authority_ids):
        raise ValueError("Reviewed authority identities must be unique.")
    authority_keys_list = [
        (authority.authority_id, family)
        for authority in checkpoint.reviewed_authorities
        for family in authority.families
    ]
    authority_keys = frozenset(authority_keys_list)
    if len(authority_keys) != len(authority_keys_list):
        raise ValueError("Reviewed authority families must be unique.")
    for authority in checkpoint.reviewed_authorities:
        if len(set(authority.families)) != len(authority.families):
            raise ValueError(f"Reviewed authority '{authority.authority_id}' repeats a family.")
        if isinstance(failure := parse_authority_selector(authority.selector), BriefSourceFailure):
            raise ValueError(
                f"Reviewed authority '{authority.authority_id}' has an invalid selector: {failure.message}"
            )
    return authority_keys


def _family_names(keys: Iterable[tuple[str, str]]) -> str:
    return ", ".join(f"{authority_id}#{family}" for authority_id, family in sorted(keys)) or "none"


def _repeated[T](values: Iterable[T]) -> tuple[T, ...]:
    counts = Counter(values)
    return tuple(value for value, count in counts.items() if count > 1)


def _validate_coverage(
    checkpoint: ReadableCrossBoundaryCheckpoint,
    authority_keys: frozenset[tuple[str, str]],
    criteria: frozenset[int],
    deferrals: frozenset[str],
) -> None:
    coverage_keys = tuple((value.authority_id, value.family) for value in checkpoint.coverage)
    duplicated = _repeated(coverage_keys)
    if duplicated or frozenset(coverage_keys) != authority_keys:
        raise ValueError(
            "Coverage must contain exactly one record for every reviewed authority family "
            f"(missing: {_family_names(authority_keys - frozenset(coverage_keys))}; "
            f"not reviewed: {_family_names(frozenset(coverage_keys) - authority_keys)}; "
            f"duplicated: {_family_names(duplicated)})."
        )
    for record in checkpoint.coverage:
        _validate_coverage_owner(record, checkpoint.contracts, criteria, deferrals)


def _validate_coverage_owner(
    record: CoverageRecord,
    contracts: tuple[ContractRecord, ...],
    criteria: frozenset[int],
    deferrals: frozenset[str],
) -> None:
    match record.owner:
        case ContractRefCoverageOwner(contract=position):
            if position > len(contracts):
                raise ValueError(
                    f"Coverage {record.authority_id}#{record.family} names contract {position}, but "
                    f"checkpoint.contracts ends at position {len(contracts)}."
                )
        case CompatibilityInvariantCoverageOwner(contract_invariant=invariant):
            if invariant not in {contract.invariant for contract in contracts}:
                raise ValueError(f"Coverage names unknown contract invariant '{invariant}'.")
        case AcceptanceCoverageOwner(criterion=criterion):
            if criterion not in criteria:
                raise ValueError(f"Coverage names unknown acceptance criterion '{criterion}'.")
        case DeferredCoverageOwner(deferral_id=deferral_id):
            if deferral_id not in deferrals:
                raise ValueError(f"Coverage names unknown deferral '{deferral_id}'.")
            if PROHIBITION.search(record.distinction):
                raise ValueError("An in-scope prohibition cannot be deferred.")
        case NotApplicableCoverageOwner():
            if PROHIBITION.search(record.distinction):
                raise ValueError("An in-scope prohibition cannot be marked not applicable.")
        case _ as unreachable:
            assert_never(unreachable)


def _validate_cross_boundary_checkpoint(
    brief: ReadableWorkBrief,
    checkpoint: ReadableCrossBoundaryCheckpoint,
    criteria: frozenset[int],
    deferrals: frozenset[str],
) -> None:
    authority_keys = _reviewed_authority_keys(checkpoint)
    contract_invariants = tuple(value.invariant for value in checkpoint.contracts)
    if len(set(contract_invariants)) != len(contract_invariants):
        raise ValueError("Contract invariants must be unique.")
    for contract in checkpoint.contracts:
        _validate_authorization(contract.authorization_basis, brief, authority_keys)
    for record in checkpoint.verification:
        _validate_authorization(record.authorization_basis, brief, authority_keys)
    _validate_coverage(checkpoint, authority_keys, criteria, deferrals)
    match checkpoint.lifecycle_partition:
        case NoLifecyclePartition():
            pass
        case RequiredLifecyclePartition(operations=operations):
            operation_ids = tuple(value.operation for value in operations)
            if len(set(operation_ids)) != len(operation_ids):
                raise ValueError("Lifecycle operation identities must be unique.")
        case _ as unreachable:
            assert_never(unreachable)


def validate_work_brief_relations(
    brief: ReadableWorkBrief,
    cross_boundary: ReadableCrossBoundaryCheckpoint | None,
    correspondence: tuple[ObligationCorrespondence | CurrentObligationCorrespondence, ...],
    disposition: CheckpointDisposition | None,
) -> None:
    """Validate shared original/current relations without constructing execution values."""
    checkpoint = brief.checkpoint
    criteria, deferrals = _validate_common_checkpoint(checkpoint)
    if cross_boundary is None:
        for record in checkpoint.verification:
            _validate_authorization(record.authorization_basis, brief, frozenset())
    else:
        _validate_cross_boundary_checkpoint(brief, cross_boundary, criteria, deferrals)
    if duplicated := _repeated(row.obligation_id for row in correspondence):
        raise ValueError(
            f"Obligation correspondence identities must be unique (duplicated: {', '.join(sorted(duplicated))})."
        )
    contracts = () if cross_boundary is None else cross_boundary.contracts
    criteria = frozenset(record.number for record in checkpoint.acceptance_criteria)
    deferrals = frozenset(record.deferral_id for record in checkpoint.deferrals)
    for row in correspondence:
        _validate_obligation_target(row, contracts, criteria, deferrals, disposition)


def _validate_obligation_target(
    row: ObligationCorrespondence | CurrentObligationCorrespondence,
    contracts: tuple[ContractRecord, ...],
    criteria: frozenset[int],
    deferrals: frozenset[str],
    disposition: CheckpointDisposition | None,
) -> None:
    match row.target:
        case ContractRefObligationTarget(contract=position):
            if position > len(contracts):
                raise ValueError(
                    f"Obligation correspondence '{row.obligation_id}' names contract {position}, but "
                    f"checkpoint.contracts ends at position {len(contracts)}."
                )
        case CompatibilityInvariantObligationTarget(invariant=invariant):
            if invariant not in {contract.invariant for contract in contracts}:
                raise ValueError(f"Obligation correspondence names unknown contract '{invariant}'.")
        case CriterionObligationTarget(number=number):
            if number not in criteria:
                raise ValueError(f"Obligation correspondence names unknown criterion '{number}'.")
        case DeferralObligationTarget(deferral_id=deferral_id):
            if deferral_id not in deferrals:
                raise ValueError(f"Obligation correspondence names unknown deferral '{deferral_id}'.")
        case CheckpointPhasingObligationTarget(remaining_work=text):
            if not isinstance(disposition, ContinueCheckpointDisposition) or disposition.remaining_work != text:
                raise ValueError(
                    f"Checkpoint-phased obligation '{row.obligation_id}' must copy a continue disposition's "
                    "exact remaining_work."
                )
        case _ as unreachable:
            assert_never(unreachable)


class ItemNonScope(msgspec.Struct, tag="item-non-scope", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    position: PositiveInt
    text: NonEmptyText


class RemainingWork(msgspec.Struct, tag="remaining-work", tag_field="source", frozen=True, forbid_unknown_fields=True):
    remaining_work: NonEmptyText


class OwningItem(msgspec.Struct, tag="owning-item", tag_field="source", frozen=True, forbid_unknown_fields=True):
    item_id: KebabId
    accepted_scope: AcceptedScope
    obligation_id: KebabId
    statement: NonEmptyText


class CheckpointPhasing(
    msgspec.Struct, tag="checkpoint-phasing", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    owner: RemainingWork | OwningItem


class EditBoundary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    surface: NonEmptyLine
    reason: NonEmptyLine
    inspection: Literal["bounded-read-only"]


class _StandardBrief(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_revision: PositiveInt
    attempt_id: KebabId
    item_id: KebabId
    branch: NonEmptyLine
    base_revision: NonEmptyLine
    owner_task_id: RuntimeIdentity
    accepted_scope: AcceptedScope
    title: NonEmptyLine
    outcome: NonEmptyText
    supported_production_roots: NonEmptyTexts
    product_decision_and_provenance: NonEmptyText
    testing_strategy: NonEmptyText
    scope: NonEmptyTexts
    bootstrap: tuple[NonEmptyText, ...]
    compatibility: tuple[NonEmptyText, ...]
    checkpoint: WorkBriefCheckpoint
    checkout_selection: work_models.CheckoutSelection


class _CompatibilityStandardBrief(_StandardBrief, frozen=True):
    obligation_correspondence: Annotated[tuple[ObligationCorrespondence, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        validate_work_brief_relations(
            self,
            self.checkpoint if isinstance(self.checkpoint, CrossBoundaryCheckpoint) else None,
            self.obligation_correspondence,
            self.checkpoint.disposition,
        )


class CompatibilityWorkBriefV4(_CompatibilityStandardBrief, frozen=True):
    """Read-only stored brief with historical non-goals."""

    schema: Literal["pinboard-work-brief/v4"]
    non_goals: tuple[NonEmptyText, ...]


class CompatibilityWorkBriefV5(_CompatibilityStandardBrief, frozen=True):
    """Read-only stored brief with typed exclusions and the released correspondence."""

    schema: Literal["pinboard-work-brief/v5"]
    exclusions: tuple[ItemNonScope | CheckpointPhasing, ...]
    edit_boundaries: tuple[EditBoundary, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        _validate_exclusions(self.item_id, self.checkpoint.disposition, self.exclusions)


class WorkBrief(_StandardBrief, frozen=True):
    obligation_correspondence: Annotated[tuple[CurrentObligationCorrespondence, ...], msgspec.Meta(min_length=1)]
    schema: Literal["pinboard-work-brief/v6"]
    exclusions: tuple[ItemNonScope | CheckpointPhasing, ...]
    edit_boundaries: tuple[EditBoundary, ...]

    def __post_init__(self) -> None:
        validate_work_brief_relations(
            self,
            self.checkpoint if isinstance(self.checkpoint, CrossBoundaryCheckpoint) else None,
            self.obligation_correspondence,
            self.checkpoint.disposition,
        )
        _validate_exclusions(self.item_id, self.checkpoint.disposition, self.exclusions)


def _validate_exclusions(
    item_id: str, disposition: CheckpointDisposition, exclusions: tuple[ItemNonScope | CheckpointPhasing, ...]
) -> None:
    for entry in exclusions:
        if isinstance(entry, CheckpointPhasing):
            match entry.owner:
                case RemainingWork(remaining_work=text):
                    if not isinstance(disposition, ContinueCheckpointDisposition) or disposition.remaining_work != text:
                        raise ValueError(
                            "Checkpoint phasing must copy a continue disposition's exact remaining_work or name another item's accepted obligation."
                        )
                case OwningItem(item_id=owner_item_id):
                    if owner_item_id == item_id:
                        raise ValueError("Checkpoint phasing requires a different owning item.")
                case _ as unreachable:
                    assert_never(unreachable)


SMALL_BRIEF_CHECKPOINT_ID = "delivery"


class SmallScopeEntry(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One scope statement and the accepted obligations it discharges."""

    statement: NonEmptyText
    obligations: Annotated[tuple[KebabId, ...], msgspec.Meta(min_length=1)]


class SmallWorkBrief(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The four-part brief of a recorded small item delivered inline by its coordinator.

    It denotes one implicit terminal local checkpoint, SMALL_BRIEF_CHECKPOINT_ID, titled by the brief title.
    Publication requires its scope entries to discharge every accepted obligation exactly once.
    """

    schema: Literal["pinboard-small-work-brief/v1"]
    artifact_revision: PositiveInt
    attempt_id: KebabId
    item_id: KebabId
    branch: NonEmptyLine
    base_revision: NonEmptyLine
    owner_task_id: RuntimeIdentity
    accepted_scope: AcceptedScope
    checkout_selection: work_models.CheckoutSelection
    title: NonEmptyLine
    outcome: NonEmptyText
    scope: Annotated[tuple[SmallScopeEntry, ...], msgspec.Meta(min_length=1)]
    exclusions: tuple[NonEmptyText, ...]
    check: NonEmptyText
    architecture_impact: ArchitectureImpact

    def __post_init__(self) -> None:
        _validate_architecture_impact(self.architecture_impact)
        obligation_ids = small_brief_obligation_ids(self)
        if len(obligation_ids) != len(set(obligation_ids)):
            raise ValueError("Each accepted obligation must be discharged by exactly one small-brief scope entry.")


def small_brief_obligation_ids(brief: SmallWorkBrief) -> tuple[str, ...]:
    return tuple(obligation for entry in brief.scope for obligation in entry.obligations)


type CurrentBrief = WorkBrief | SmallWorkBrief
ReadOnlyWorkBrief = CompatibilityWorkBriefV4 | CompatibilityWorkBriefV5
type StandardWorkBrief = WorkBrief | ReadOnlyWorkBrief
type AcceptedBrief = StandardWorkBrief | SmallWorkBrief


class ReadableCheckpoint(Protocol):
    @property
    def checkpoint_id(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def architecture_impact(self) -> ArchitectureImpact: ...

    @property
    def outcome_description(self) -> str: ...

    @property
    def acceptance_criteria(self) -> tuple[AcceptanceCriterion, ...]: ...

    @property
    def verification(self) -> tuple[VerificationRecord, ...]: ...

    @property
    def deferrals(self) -> tuple[Deferral, ...]: ...


class ReadableCrossBoundaryCheckpoint(ReadableCheckpoint, Protocol):
    @property
    def contracts(self) -> tuple[ContractRecord, ...]: ...

    @property
    def reviewed_authorities(self) -> tuple[ReviewedAuthority, ...]: ...

    @property
    def coverage(self) -> tuple[CoverageRecord, ...]: ...

    @property
    def lifecycle_partition(self) -> LifecyclePartition: ...


class ReadableWorkBrief(Protocol):
    @property
    def artifact_revision(self) -> int: ...

    @property
    def attempt_id(self) -> str: ...

    @property
    def item_id(self) -> str: ...

    @property
    def branch(self) -> str: ...

    @property
    def base_revision(self) -> str: ...

    @property
    def owner_task_id(self) -> RuntimeIdentity: ...

    @property
    def accepted_scope(self) -> AcceptedScope: ...

    @property
    def title(self) -> str: ...

    @property
    def outcome(self) -> str: ...

    @property
    def supported_production_roots(self) -> tuple[str, ...]: ...

    @property
    def product_decision_and_provenance(self) -> str: ...

    @property
    def testing_strategy(self) -> str: ...

    @property
    def scope(self) -> tuple[str, ...]: ...

    @property
    def bootstrap(self) -> tuple[str, ...]: ...

    @property
    def compatibility(self) -> tuple[str, ...]: ...

    @property
    def checkpoint(self) -> ReadableCheckpoint: ...


class ReviewCoverageResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: KebabId
    family: KebabId
    owner: CoverageOwner
    verdict: Literal["covered"]
    counterexample_result: NonEmptyText


def validate_review_coverage(coverage: tuple[ReviewCoverageResult, ...]) -> None:
    coverage_keys = tuple((record.authority_id, record.family) for record in coverage)
    if len(set(coverage_keys)) != len(coverage_keys):
        raise ValueError("Brief review coverage must identify every authority family at most once.")


class WorkBriefReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief-review/v3"]
    attempt_id: KebabId
    checkpoint_id: KebabId
    accepted_brief_sha256: Sha256
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256
    reviewer_task_id: NonEmptyLine
    status: Literal["complete"]
    verdict: Literal["ready"]
    coverage: Annotated[tuple[ReviewCoverageResult, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        validate_review_coverage(self.coverage)


class BlockingReviewFinding(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    finding_id: KebabId
    summary: NonEmptyLine
    detail: NonEmptyText
    correction: NonEmptyText


class WorkBriefReviewNeedsCorrection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief-review-needs-correction/v1"]
    artifact_revision: PositiveInt
    accepted_brief_sha256: Sha256
    attempt_id: KebabId
    checkpoint_id: KebabId
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256
    reviewer_task_id: NonEmptyLine
    status: Literal["complete"]
    verdict: Literal["needs-correction"]
    findings: Annotated[tuple[BlockingReviewFinding, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        finding_ids = tuple(finding.finding_id for finding in self.findings)
        if len(set(finding_ids)) != len(finding_ids):
            raise ValueError("Blocking finding identities must be unique.")


type AuthorityChangeKind = Literal["digest-changed", "metadata-changed", "added", "removed"]


class BriefDraftAuthorityChange(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: KebabId
    selector: NonEmptyLine
    previous_sha256: Sha256 | None
    current_sha256: Sha256 | None
    change: AuthorityChangeKind


@dataclass(frozen=True, slots=True)
class AcceptedBriefRecord:
    """Any verified accepted brief (local, cross-boundary, or small) and its reference."""

    reference: stored_state.BriefArtifactReference
    brief: AcceptedBrief


@dataclass(frozen=True, slots=True)
class AcceptedWorkBrief:
    """The verified cross-boundary subject of a brief review."""

    reference: stored_state.BriefArtifactReference
    brief: StandardWorkBrief
    checkpoint: CrossBoundaryCheckpoint


@dataclass(frozen=True, slots=True)
class NoNeedsCorrectionEvidence:
    accepted_brief: AcceptedWorkBrief


@dataclass(frozen=True, slots=True)
class NeedsCorrectionEvidence:
    accepted_brief: AcceptedWorkBrief
    reference: stored_state.EvidenceArtifactReference
    review: WorkBriefReviewNeedsCorrection


type BriefReviewStatus = NoNeedsCorrectionEvidence | NeedsCorrectionEvidence


class CheckpointIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    id: KebabId
    sha256: Sha256


class PortableArtifactIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    role: Literal["accepted-brief", "candidate", "result", "implementation-review", "brief-review"]
    kind: Literal["brief", "result", "evidence"]
    key: NonEmptyLine
    revision: PositiveInt
    selector: NonEmptyLine
    content_sha256: Sha256
    size_bytes: NonNegativeInt


class CandidateReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A ready verdict recorded for the reviewer that one Pinboard-published reviewer prompt commissioned.

    Retained pinboard-candidate-review/v1 artifacts carry no commission link; they stay opaque accepted history
    and no current read decodes them.
    """

    schema: Literal["pinboard-candidate-review/v2"]
    attempt_id: KebabId
    item_id: KebabId
    candidate: NonEmptyLine
    candidate_snapshot: PortableArtifactIdentity
    accepted_brief: PortableArtifactIdentity
    result_sha256: Sha256
    review_sha256: Sha256
    reviewer_prompt_sha256: Sha256
    reviewer_task_id: NonEmptyLine
    verdict: Literal["ready"]
    acceptance_evidence: NonEmptyText

    def __post_init__(self) -> None:
        if (
            self.candidate_snapshot.role,
            self.candidate_snapshot.kind,
            self.accepted_brief.role,
            self.accepted_brief.kind,
        ) != ("candidate", "evidence", "accepted-brief", "brief"):
            raise ValueError("Candidate review artifact roles do not match their bindings.")
        if (
            re.fullmatch(r"working-tree-state-sha256:[0-9a-f]{64}", self.candidate) is None
            and GIT_COMMIT_REVISION.fullmatch(self.candidate) is None
        ):
            raise ValueError("Candidate review requires a complete working-tree state or full Git commit revision.")


class CorrectionSourceReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Independent assessment of an exact accepted starting candidate and proposed fix."""

    schema: Literal["pinboard-correction-source-review/v1"]
    contract_review: WorkBriefReview
    starting_candidate: PortableArtifactIdentity
    correction_input: action_models.ReasonInputPayload
    assessment: NonEmptyText

    def __post_init__(self) -> None:
        if (self.starting_candidate.role, self.starting_candidate.kind) != ("candidate", "evidence"):
            raise ValueError("Correction review requires one accepted candidate Evidence identity.")


class ReusedCoverageCorrectionReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Independent correction assessment reusing exact accepted ready coverage."""

    schema: Literal["pinboard-correction-source-review/v2"]
    accepted_brief_sha256: Sha256
    reviewer_task_id: NonEmptyLine
    starting_candidate: PortableArtifactIdentity
    correction_input: action_models.ReasonInputPayload
    assessment: NonEmptyText

    def __post_init__(self) -> None:
        if (self.starting_candidate.role, self.starting_candidate.kind) != ("candidate", "evidence"):
            raise ValueError("Correction review requires one accepted candidate Evidence identity.")


class LocalCorrectionSourceReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Independent local assessment of the accepted brief and returned candidate."""

    schema: Literal["pinboard-local-correction-source-review/v1"]
    accepted_brief_sha256: Sha256
    reviewer_task_id: NonEmptyLine
    starting_candidate: PortableArtifactIdentity
    correction_input: action_models.ReasonInputPayload
    assessment: NonEmptyText

    def __post_init__(self) -> None:
        if (self.starting_candidate.role, self.starting_candidate.kind) != ("candidate", "evidence"):
            raise ValueError("Local correction review requires one accepted candidate Evidence identity.")


class CorrectionCandidateBinding(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An assessed tracked candidate and exact names omitted from its identity."""

    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z")]
    omitted_untracked_paths: tuple[action_models.CanonicalRepoRelativeFile, ...]

    def __post_init__(self) -> None:
        action_models.require_canonical_excluded_paths(self.omitted_untracked_paths)


class CurrentCrossBoundaryCorrectionReview(
    msgspec.Struct, tag="cross-boundary", tag_field="boundary", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-current-correction-source-review/v1"]
    source_review: CorrectionSourceReview
    current_candidate: CorrectionCandidateBinding


class CurrentLocalCorrectionReview(
    msgspec.Struct, tag="local", tag_field="boundary", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-current-correction-source-review/v1"]
    source_review: LocalCorrectionSourceReview
    current_candidate: CorrectionCandidateBinding


type CurrentCorrectionReview = CurrentCrossBoundaryCorrectionReview | CurrentLocalCorrectionReview


class LocalReviewBasis(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="local",
    tag_field="boundary",
):
    pass


class CrossBoundaryReviewBasis(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="cross-boundary",
    tag_field="boundary",
):
    brief_review: PortableArtifactIdentity
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256


class SmallWorkReviewBasis(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="small", tag_field="boundary"):
    # The exact definition makes the exemption portable and verifiable against accepted_scope.
    definition: history.ClassifiedWorkItemDefinitionPayload | history.ClassifiedOriginWorkItemDefinitionPayload

    def __post_init__(self) -> None:
        if self.definition.route_facts.size_class != work_models.SizeClass.SMALL:
            raise ValueError("Small-work review basis requires a recorded small definition.")


type ReviewBasis = LocalReviewBasis | CrossBoundaryReviewBasis | SmallWorkReviewBasis


class CheckpointReviewPackageV3(
    msgspec.Struct,
    tag="pinboard-checkpoint-review-package/v3",
    tag_field="schema",
    frozen=True,
    forbid_unknown_fields=True,
):
    attempt_id: KebabId
    item_id: KebabId
    candidate: NonEmptyLine
    acceptance_evidence: RecordText
    accepted_scope: AcceptedScope
    checkpoint: CheckpointIdentity
    candidate_snapshot: PortableArtifactIdentity
    accepted_brief: PortableArtifactIdentity
    result: PortableArtifactIdentity
    implementation_review: PortableArtifactIdentity
    verdict: Literal["ready"]
    review_basis: ReviewBasis

    def __post_init__(self) -> None:
        identities = (self.candidate_snapshot, self.accepted_brief, self.result, self.implementation_review)
        expected = (
            ("candidate", "evidence"),
            ("accepted-brief", "brief"),
            ("result", "result"),
            ("implementation-review", "evidence"),
        )
        if tuple((value.role, value.kind) for value in identities) != expected:
            raise ValueError("Checkpoint package artifact roles and kinds do not match their bindings.")
        if (
            re.fullmatch(r"working-tree-state-sha256:[0-9a-f]{64}", self.candidate) is None
            and GIT_COMMIT_REVISION.fullmatch(self.candidate) is None
        ):
            raise ValueError("Checkpoint candidate must be a complete working-tree state or full Git commit revision.")
        match self.review_basis:
            case LocalReviewBasis():
                pass
            case SmallWorkReviewBasis(definition=definition):
                if (
                    hashlib.sha256(msgspec.json.encode(definition, order="sorted") + b"\n").hexdigest()
                    != self.accepted_scope.digest
                ):
                    raise ValueError("Small-work review basis must bind the exact accepted definition.")
            case CrossBoundaryReviewBasis(brief_review=brief_review, checkpoint_sha256=checkpoint_sha256):
                if (brief_review.role, brief_review.kind) != ("brief-review", "evidence"):
                    raise ValueError("Cross-boundary checkpoint packages require one brief-review Evidence identity.")
                if checkpoint_sha256 != self.checkpoint.sha256:
                    raise ValueError("Cross-boundary review basis must bind the package checkpoint digest.")
                identities = (*identities, brief_review)
            case _ as unreachable:
                assert_never(unreachable)
        portable_keys = tuple((value.kind, value.key, value.revision) for value in identities)
        if len(portable_keys) != len(set(portable_keys)):
            raise ValueError("Checkpoint package portable artifact identities must be unique.")


class AcceptedBriefCompletionIdentity(
    msgspec.Struct, tag="accepted-brief", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["brief"]
    key: NonEmptyLine
    revision: PositiveInt
    selector: NonEmptyLine
    content_sha256: Sha256
    size_bytes: NonNegativeInt


class TerminalResultCompletionIdentity(
    msgspec.Struct, tag="terminal-result", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["result"]
    key: NonEmptyLine
    revision: PositiveInt
    selector: NonEmptyLine
    content_sha256: Sha256
    size_bytes: NonNegativeInt


class FinalReviewCompletionIdentity(
    msgspec.Struct, tag="final-review", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["evidence"]
    key: NonEmptyLine
    revision: PositiveInt
    selector: NonEmptyLine
    content_sha256: Sha256
    size_bytes: NonNegativeInt


class CheckpointPackageCompletionIdentity(
    msgspec.Struct, tag="checkpoint-review-package", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["evidence"]
    key: NonEmptyLine
    revision: PositiveInt
    selector: NonEmptyLine
    content_sha256: Sha256
    size_bytes: NonNegativeInt


type CompletionPortableArtifactIdentity = (
    AcceptedBriefCompletionIdentity
    | TerminalResultCompletionIdentity
    | FinalReviewCompletionIdentity
    | CheckpointPackageCompletionIdentity
)


class CompletionCheckpointCoverage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: PositiveInt
    checkpoint: CheckpointIdentity
    candidate: NonEmptyLine
    package: CheckpointPackageCompletionIdentity
    disposition: Literal["reused", "revalidated"]
    evidence: NonEmptyLine


class CompletionReviewPackage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-completion-review-package/v2"]
    attempt_id: KebabId
    item_id: KebabId
    candidate: NonEmptyLine
    outcome_evidence: NonEmptyLine
    reviewer_task_id: NonEmptyLine
    accepted_scope: AcceptedScope
    accepted_brief: AcceptedBriefCompletionIdentity
    terminal_result: TerminalResultCompletionIdentity
    final_review: FinalReviewCompletionIdentity
    checkpoint_coverage: tuple[CompletionCheckpointCoverage, ...]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.checkpoint_coverage)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("checkpoint_coverage must be unique and strictly ascending by history_id")


class AcceptedCompletionEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: PositiveInt
    sha256: Sha256


def validate_landing_range(
    target_revision: str,
    target_depths: action_models.LandingTargetDepthsPayload,
    pre_landing_revision: str,
    landed_revision: str,
) -> None:
    if (
        target_depths.pre_landing <= target_depths.landed
        or pre_landing_revision == landed_revision
        or (target_depths.landed == 0) != (target_revision == landed_revision)
    ):
        raise ValueError("Completion landing evidence must describe an ordered first-parent range.")


class CompletionLandingEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    target: action_models.IntegrationTarget
    target_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload
    pre_landing_revision: action_models.FullGitCommit
    landed_revision: action_models.FullGitCommit
    diff_sha256: Sha256
    decisions: landing_decisions.LandingDecisionBasis
    difference_review: AcceptedCompletionEvidence | None

    def __post_init__(self) -> None:
        validate_landing_range(
            self.target_revision, self.target_depths, self.pre_landing_revision, self.landed_revision
        )


class LandingDifferenceSubject(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: KebabId
    candidate: NonEmptyLine
    accepted_brief_sha256: Sha256
    candidate_snapshot_sha256: Sha256
    candidate_review_sha256: Sha256
    target: action_models.IntegrationTarget
    pre_landing_revision: action_models.FullGitCommit
    landed_revision: action_models.FullGitCommit
    diff_sha256: Sha256
    decisions: landing_decisions.LandingDecisionBasis


class ExternalLandingReviewCommission(
    msgspec.Struct, tag="external", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    commissioning_task_id: NonEmptyLine
    human_commission: RecordText


class PinboardLandingReviewCommission(
    msgspec.Struct, tag="pinboard", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    prompt: AcceptedCompletionEvidence


type LandingReviewCommission = ExternalLandingReviewCommission | PinboardLandingReviewCommission


class LandingDifferenceReview(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-landing-difference-review/v1"]
    subject: LandingDifferenceSubject
    commission: LandingReviewCommission
    reviewer_task_id: NonEmptyLine
    verdict: Literal["ready"]
    verified_target_baseline: Literal[True]
    covered_complete_difference: Literal[True]
    coverage: RecordText


class VerifiedCompletionReviewPackage(
    msgspec.Struct,
    tag="pinboard-completion-review-package/v4",
    tag_field="schema",
    frozen=True,
    forbid_unknown_fields=True,
):
    attempt_id: KebabId
    item_id: KebabId
    candidate: NonEmptyLine
    outcome_evidence: NonEmptyLine
    reviewer_task_id: NonEmptyLine
    accepted_scope: AcceptedScope
    accepted_brief: AcceptedBriefCompletionIdentity
    checkpoint_coverage: tuple[CompletionCheckpointCoverage, ...]
    snapshot: AcceptedCompletionEvidence
    ready_review: AcceptedCompletionEvidence
    continued_acceptance_history_id: PositiveInt | None
    accounting: action_models.CompletionAccountingPayload | None
    landing: CompletionLandingEvidence | None

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.checkpoint_coverage)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("checkpoint_coverage must be unique and strictly ascending by history_id")
