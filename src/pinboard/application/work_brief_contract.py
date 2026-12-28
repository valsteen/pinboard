"""Transport-neutral construction contract for strict work briefs; no effects or project facts."""

from typing import Literal, assert_never

import msgspec

from pinboard.application import work_brief_models


class WorkBriefRelationalConstraint(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    constraint_id: work_brief_models.KebabId
    rule: work_brief_models.NonEmptyText


class WorkBriefStructuralVariant(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    selector: work_brief_models.KebabId
    template: msgspec.Raw


class WorkBriefStructuralChoice(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    choice_id: work_brief_models.KebabId
    selection_paths: tuple[work_brief_models.NonEmptyLine, ...]
    variants: tuple[WorkBriefStructuralVariant, ...]


class WorkBriefContract(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief-contract/v1"]
    completion_rule: work_brief_models.NonEmptyText
    structural_selection_rule: work_brief_models.NonEmptyText
    canonicalization_rule: work_brief_models.NonEmptyText
    fact_validation_boundary: work_brief_models.NonEmptyText
    payload_schema: msgspec.Raw
    local_starter: msgspec.Raw
    cross_boundary_starter: msgspec.Raw
    local_structural_choices: tuple[WorkBriefStructuralChoice, ...]
    cross_boundary_structural_choices: tuple[WorkBriefStructuralChoice, ...]
    relational_constraints: tuple[WorkBriefRelationalConstraint, ...]
    small_payload_schema: msgspec.Raw
    small_starter: msgspec.Raw
    small_structural_choices: tuple[WorkBriefStructuralChoice, ...]


class WorkBriefStarterContract(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief-starter/v1"]
    boundary: Literal["local", "cross-boundary", "small"]
    completion_rule: work_brief_models.NonEmptyText
    structural_selection_rule: work_brief_models.NonEmptyText
    canonicalization_rule: work_brief_models.NonEmptyText
    fact_validation_boundary: work_brief_models.NonEmptyText
    starter: msgspec.Raw
    structural_choices: tuple[WorkBriefStructuralChoice, ...]
    relational_constraints: tuple[WorkBriefRelationalConstraint, ...]


class _UnresolvedAcceptedScope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: None
    digest: None


class _UnresolvedNoArchitectureImpact(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="none",
    tag_field="kind",
):
    reason: None


class _UnresolvedReadOnlyArchitecture(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="read-only",
    tag_field="kind",
):
    selector: None
    reason: None


class _UnresolvedUpdateRequiredArchitecture(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="update-required",
    tag_field="kind",
):
    selector: None
    reason: None


class _UnresolvedAcceptedScopeAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="accepted-scope",
    tag_field="kind",
):
    item_id: None
    scope_revision: None


class _UnresolvedAuthorityAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="authority",
    tag_field="kind",
):
    authority_id: None
    family: None


class _UnresolvedRepositoryPolicyAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="repository-policy",
    tag_field="kind",
):
    authority_id: None
    family: None


class _UnresolvedExistingConsumerAuthorization(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="existing-consumer",
    tag_field="kind",
):
    authority_id: None
    family: None


class _UnresolvedAcceptanceCriterion(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    number: None
    requirement: None


class _UnresolvedVerificationRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authorization_basis: _UnresolvedAcceptedScopeAuthorization
    obligation: None


class _UnresolvedContractRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    invariant: None
    authority: None
    consumer: None
    failure: None
    verification: None
    revalidation: None
    authorization_basis: _UnresolvedAcceptedScopeAuthorization


class _UnresolvedReviewedAuthority(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: None
    selector: None
    reviewed_sha256: None
    families: tuple[None, ...]


class _UnresolvedContractRefCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract-ref",
    tag_field="disposition",
):
    contract: None


class _UnresolvedAcceptanceCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="acceptance",
    tag_field="disposition",
):
    criterion: None


class _UnresolvedDeferredCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="deferred",
    tag_field="disposition",
):
    deferral_id: None


class _UnresolvedNotApplicableCoverageOwner(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="not-applicable",
    tag_field="disposition",
):
    reason: None


class _UnresolvedCoverageRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    authority_id: None
    family: None
    distinction: None
    consumer: None
    owner: _UnresolvedContractRefCoverageOwner
    counterexample: None


class _UnresolvedNoLifecyclePartition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="not-applicable",
    tag_field="kind",
):
    reason: None


class _UnresolvedLifecycleRecord(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    operation: None
    source_state: None
    authority: None
    evidence: None
    effects: None
    illegal_sibling: None


class _UnresolvedRequiredLifecyclePartition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="required",
    tag_field="kind",
):
    operations: tuple[_UnresolvedLifecycleRecord, ...]


class _UnresolvedContractRefObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="contract-ref",
    tag_field="kind",
):
    contract: None


class _UnresolvedCriterionObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="criterion",
    tag_field="kind",
):
    number: None


class _UnresolvedDeferralObligationTarget(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="deferral",
    tag_field="kind",
):
    deferral_id: None


class _UnresolvedCheckpointPhasingObligationTarget(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="checkpoint-phasing", tag_field="kind"
):
    remaining_work: None


type _UnresolvedObligationTarget = (
    _UnresolvedContractRefObligationTarget
    | _UnresolvedCriterionObligationTarget
    | _UnresolvedDeferralObligationTarget
    | _UnresolvedCheckpointPhasingObligationTarget
)


class _UnresolvedObligationCorrespondence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    obligation_id: None
    target: _UnresolvedObligationTarget


class _UnresolvedContinueCheckpointDisposition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="continue",
    tag_field="kind",
):
    remaining_work: None


class _UnresolvedTerminalCheckpointDisposition(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="terminal",
    tag_field="kind",
):
    pass


class _UnresolvedFinalHumanStep(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    step_id: None
    description: None


class _UnresolvedFinalHumanStepsDisposition(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="final-human-steps", tag_field="kind"
):
    steps: tuple[_UnresolvedFinalHumanStep, ...]


type _UnresolvedCheckpointDisposition = (
    _UnresolvedContinueCheckpointDisposition
    | _UnresolvedTerminalCheckpointDisposition
    | _UnresolvedFinalHumanStepsDisposition
)


class _UnresolvedLocalCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="local",
    tag_field="boundary",
):
    checkpoint_id: None
    title: None
    architecture_impact: _UnresolvedNoArchitectureImpact
    outcome_description: None
    disposition: _UnresolvedCheckpointDisposition
    acceptance_criteria: tuple[_UnresolvedAcceptanceCriterion, ...]
    verification: tuple[_UnresolvedVerificationRecord, ...]
    deferrals: tuple[None, ...]


class _UnresolvedCrossBoundaryCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="cross-boundary",
    tag_field="boundary",
):
    checkpoint_id: None
    title: None
    architecture_impact: _UnresolvedNoArchitectureImpact
    outcome: Literal["independently-buildable"]
    outcome_description: None
    disposition: _UnresolvedCheckpointDisposition
    contracts: tuple[_UnresolvedContractRecord, ...]
    acceptance_criteria: tuple[_UnresolvedAcceptanceCriterion, ...]
    reviewed_authorities: tuple[_UnresolvedReviewedAuthority, ...]
    coverage: tuple[_UnresolvedCoverageRecord, ...]
    lifecycle_partition: _UnresolvedNoLifecyclePartition
    verification: tuple[_UnresolvedVerificationRecord, ...]
    deferrals: tuple[None, ...]


type _UnresolvedCheckpoint = _UnresolvedLocalCheckpoint | _UnresolvedCrossBoundaryCheckpoint


class _UnresolvedWorkBrief(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-work-brief/v6"]
    artifact_revision: None
    attempt_id: None
    item_id: None
    branch: None
    base_revision: None
    owner_task_id: None
    accepted_scope: _UnresolvedAcceptedScope
    title: None
    outcome: None
    supported_production_roots: tuple[None, ...]
    product_decision_and_provenance: None
    testing_strategy: None
    scope: tuple[None, ...]
    bootstrap: tuple[None, ...]
    compatibility: tuple[None, ...]
    exclusions: tuple[None, ...]
    edit_boundaries: tuple[None, ...]
    checkpoint: _UnresolvedCheckpoint
    checkout_selection: None
    obligation_correspondence: tuple[_UnresolvedObligationCorrespondence, ...]


class _UnresolvedSmallScopeEntry(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    statement: None
    obligations: tuple[None, ...]


class _UnresolvedSmallWorkBrief(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-small-work-brief/v1"]
    artifact_revision: None
    attempt_id: None
    item_id: None
    branch: None
    base_revision: None
    owner_task_id: None
    accepted_scope: _UnresolvedAcceptedScope
    checkout_selection: None
    title: None
    outcome: None
    scope: tuple[_UnresolvedSmallScopeEntry, ...]
    exclusions: tuple[None, ...]
    check: None
    architecture_impact: _UnresolvedNoArchitectureImpact


def _small_starter() -> _UnresolvedSmallWorkBrief:
    return _UnresolvedSmallWorkBrief(
        schema="pinboard-small-work-brief/v1",
        artifact_revision=None,
        attempt_id=None,
        item_id=None,
        branch=None,
        base_revision=None,
        owner_task_id=None,
        accepted_scope=_UnresolvedAcceptedScope(None, None),
        checkout_selection=None,
        title=None,
        outcome=None,
        scope=(_UnresolvedSmallScopeEntry(None, (None,)),),
        exclusions=(),
        check=None,
        architecture_impact=_UnresolvedNoArchitectureImpact(None),
    )


def _local_starter() -> _UnresolvedWorkBrief:
    return _UnresolvedWorkBrief(
        schema="pinboard-work-brief/v6",
        artifact_revision=None,
        attempt_id=None,
        item_id=None,
        branch=None,
        base_revision=None,
        owner_task_id=None,
        accepted_scope=_UnresolvedAcceptedScope(None, None),
        title=None,
        outcome=None,
        supported_production_roots=(None,),
        product_decision_and_provenance=None,
        testing_strategy=None,
        scope=(None,),
        bootstrap=(),
        compatibility=(),
        exclusions=(),
        edit_boundaries=(),
        checkpoint=_UnresolvedLocalCheckpoint(
            checkpoint_id=None,
            title=None,
            architecture_impact=_UnresolvedNoArchitectureImpact(None),
            outcome_description=None,
            disposition=_UnresolvedContinueCheckpointDisposition(None),
            acceptance_criteria=(_UnresolvedAcceptanceCriterion(None, None),),
            verification=(_UnresolvedVerificationRecord(_UnresolvedAcceptedScopeAuthorization(None, None), None),),
            deferrals=(),
        ),
        checkout_selection=None,
        obligation_correspondence=(
            _UnresolvedObligationCorrespondence(None, _UnresolvedCriterionObligationTarget(None)),
        ),
    )


def _cross_boundary_starter() -> _UnresolvedWorkBrief:
    checkpoint = _UnresolvedCrossBoundaryCheckpoint(
        checkpoint_id=None,
        title=None,
        architecture_impact=_UnresolvedNoArchitectureImpact(None),
        outcome="independently-buildable",
        outcome_description=None,
        disposition=_UnresolvedContinueCheckpointDisposition(None),
        contracts=(
            _UnresolvedContractRecord(
                invariant=None,
                authority=None,
                consumer=None,
                failure=None,
                verification=None,
                revalidation=None,
                authorization_basis=_UnresolvedAcceptedScopeAuthorization(None, None),
            ),
        ),
        acceptance_criteria=(_UnresolvedAcceptanceCriterion(None, None),),
        reviewed_authorities=(_UnresolvedReviewedAuthority(None, None, None, (None,)),),
        coverage=(
            _UnresolvedCoverageRecord(
                authority_id=None,
                family=None,
                distinction=None,
                consumer=None,
                owner=_UnresolvedContractRefCoverageOwner(None),
                counterexample=None,
            ),
        ),
        lifecycle_partition=_UnresolvedNoLifecyclePartition(None),
        verification=(_UnresolvedVerificationRecord(_UnresolvedAcceptedScopeAuthorization(None, None), None),),
        deferrals=(),
    )
    local = _local_starter()
    return msgspec.structs.replace(
        local,
        checkpoint=checkpoint,
        obligation_correspondence=(
            _UnresolvedObligationCorrespondence(None, _UnresolvedContractRefObligationTarget(None)),
        ),
    )


def _raw[T](value: T) -> msgspec.Raw:
    return msgspec.Raw(msgspec.json.encode(value, order="sorted"))


_ARCHITECTURE_VARIANTS = (
    WorkBriefStructuralVariant("none", _raw(_UnresolvedNoArchitectureImpact(None))),
    WorkBriefStructuralVariant("read-only", _raw(_UnresolvedReadOnlyArchitecture(None, None))),
    WorkBriefStructuralVariant(
        "update-required",
        _raw(_UnresolvedUpdateRequiredArchitecture(None, None)),
    ),
)
_ARCHITECTURE_CHOICE = WorkBriefStructuralChoice(
    "architecture-impact", ("$.checkpoint.architecture_impact",), _ARCHITECTURE_VARIANTS
)
_SMALL_ARCHITECTURE_CHOICE = WorkBriefStructuralChoice(
    "architecture-impact", ("$.architecture_impact",), _ARCHITECTURE_VARIANTS
)

_AUTHORIZATION_CHOICE = WorkBriefStructuralChoice(
    "authorization-basis",
    (
        "$.checkpoint.contracts[*].authorization_basis",
        "$.checkpoint.verification[*].authorization_basis",
    ),
    (
        WorkBriefStructuralVariant(
            "accepted-scope",
            _raw(_UnresolvedAcceptedScopeAuthorization(None, None)),
        ),
        WorkBriefStructuralVariant("authority", _raw(_UnresolvedAuthorityAuthorization(None, None))),
        WorkBriefStructuralVariant(
            "repository-policy",
            _raw(_UnresolvedRepositoryPolicyAuthorization(None, None)),
        ),
        WorkBriefStructuralVariant(
            "existing-consumer",
            _raw(_UnresolvedExistingConsumerAuthorization(None, None)),
        ),
    ),
)

_COVERAGE_OWNER_CHOICE = WorkBriefStructuralChoice(
    "coverage-owner",
    ("$.checkpoint.coverage[*].owner",),
    (
        WorkBriefStructuralVariant("contract-ref", _raw(_UnresolvedContractRefCoverageOwner(None))),
        WorkBriefStructuralVariant("acceptance", _raw(_UnresolvedAcceptanceCoverageOwner(None))),
        WorkBriefStructuralVariant("deferred", _raw(_UnresolvedDeferredCoverageOwner(None))),
        WorkBriefStructuralVariant(
            "not-applicable",
            _raw(_UnresolvedNotApplicableCoverageOwner(None)),
        ),
    ),
)

_LIFECYCLE_PARTITION_CHOICE = WorkBriefStructuralChoice(
    "lifecycle-partition",
    ("$.checkpoint.lifecycle_partition",),
    (
        WorkBriefStructuralVariant("not-applicable", _raw(_UnresolvedNoLifecyclePartition(None))),
        WorkBriefStructuralVariant(
            "required",
            _raw(
                _UnresolvedRequiredLifecyclePartition((_UnresolvedLifecycleRecord(None, None, None, None, None, None),))
            ),
        ),
    ),
)

_CHECKOUT_SELECTION_CHOICE = WorkBriefStructuralChoice(
    "checkout-selection",
    ("$.checkout_selection",),
    (
        WorkBriefStructuralVariant("main", _raw("main")),
        WorkBriefStructuralVariant("isolated", _raw("isolated")),
    ),
)

_CHECKPOINT_DISPOSITION_CHOICE = WorkBriefStructuralChoice(
    "checkpoint-disposition",
    ("$.checkpoint.disposition",),
    (
        WorkBriefStructuralVariant("continue", _raw(_UnresolvedContinueCheckpointDisposition(None))),
        WorkBriefStructuralVariant("terminal", _raw(_UnresolvedTerminalCheckpointDisposition())),
        WorkBriefStructuralVariant(
            "final-human-steps", _raw(_UnresolvedFinalHumanStepsDisposition((_UnresolvedFinalHumanStep(None, None),)))
        ),
    ),
)

_OBLIGATION_TARGET_CHOICE = WorkBriefStructuralChoice(
    "obligation-target",
    ("$.obligation_correspondence[*].target",),
    (
        WorkBriefStructuralVariant("contract-ref", _raw(_UnresolvedContractRefObligationTarget(None))),
        WorkBriefStructuralVariant("criterion", _raw(_UnresolvedCriterionObligationTarget(None))),
        WorkBriefStructuralVariant("deferral", _raw(_UnresolvedDeferralObligationTarget(None))),
        WorkBriefStructuralVariant("checkpoint-phasing", _raw(_UnresolvedCheckpointPhasingObligationTarget(None))),
    ),
)


class _UnresolvedItemNonScope(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="item-non-scope", tag_field="kind"
):
    position: None
    text: None


class _UnresolvedRemainingWork(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="remaining-work", tag_field="source"
):
    remaining_work: None


class _UnresolvedCheckpointPhasing(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="checkpoint-phasing", tag_field="kind"
):
    owner: _UnresolvedRemainingWork


class _UnresolvedOwningItem(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="owning-item", tag_field="source"
):
    item_id: None
    accepted_scope: _UnresolvedAcceptedScope
    obligation_id: None
    statement: None


class _UnresolvedEditBoundary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    surface: None
    reason: None
    inspection: Literal["bounded-read-only"]


_BRIEF_LIMIT_CHOICES = (
    WorkBriefStructuralChoice(
        "non-goal",
        ("$.exclusions[*]",),
        (
            WorkBriefStructuralVariant("item-non-scope", _raw(_UnresolvedItemNonScope(None, None))),
            WorkBriefStructuralVariant(
                "checkpoint-phasing", _raw(_UnresolvedCheckpointPhasing(_UnresolvedRemainingWork(None)))
            ),
        ),
    ),
    WorkBriefStructuralChoice(
        "phasing-owner",
        ("$.exclusions[*].owner",),
        (
            WorkBriefStructuralVariant("remaining-work", _raw(_UnresolvedRemainingWork(None))),
            WorkBriefStructuralVariant(
                "owning-item", _raw(_UnresolvedOwningItem(None, _UnresolvedAcceptedScope(None, None), None, None))
            ),
        ),
    ),
    WorkBriefStructuralChoice(
        "edit-boundary",
        ("$.edit_boundaries[*]",),
        (
            WorkBriefStructuralVariant(
                "bounded-read-only", _raw(_UnresolvedEditBoundary(None, None, "bounded-read-only"))
            ),
        ),
    ),
)

_LOCAL_STRUCTURAL_CHOICES = (
    *_BRIEF_LIMIT_CHOICES,
    _ARCHITECTURE_CHOICE,
    _CHECKPOINT_DISPOSITION_CHOICE,
    _CHECKOUT_SELECTION_CHOICE,
    _OBLIGATION_TARGET_CHOICE,
)
_SMALL_STRUCTURAL_CHOICES = (_SMALL_ARCHITECTURE_CHOICE, _CHECKOUT_SELECTION_CHOICE)
_CROSS_BOUNDARY_STRUCTURAL_CHOICES = (
    *_BRIEF_LIMIT_CHOICES,
    _ARCHITECTURE_CHOICE,
    _CHECKPOINT_DISPOSITION_CHOICE,
    _AUTHORIZATION_CHOICE,
    _COVERAGE_OWNER_CHOICE,
    _LIFECYCLE_PARTITION_CHOICE,
    _CHECKOUT_SELECTION_CHOICE,
    _OBLIGATION_TARGET_CHOICE,
)


_RELATIONAL_CONSTRAINTS = (
    WorkBriefRelationalConstraint(
        "brief-limits",
        "In v6 copy accepted non_scope by 1-based position and exact text. Phase only the exact continue remaining_work or another item's current pinned obligation and exact statement. Coordinator edit_boundaries restrict writes and allow bounded read-only checks. They grant no product authority.",
    ),
    WorkBriefRelationalConstraint(
        "accepted-scope-identity",
        "Every accepted-scope authorization must repeat the brief item_id and accepted_scope.revision exactly.",
    ),
    WorkBriefRelationalConstraint(
        "local-verification-authorization",
        "Every local-checkpoint verification authorization must use accepted-scope and repeat the brief identity exactly.",
    ),
    WorkBriefRelationalConstraint(
        "architecture-selector",
        "A read-only or update-required architecture selector must be a valid authority selector.",
    ),
    WorkBriefRelationalConstraint(
        "unique-criteria-and-deferrals",
        "Acceptance criterion numbers and deferral identities must each be unique within the checkpoint.",
    ),
    WorkBriefRelationalConstraint(
        "checkpoint-disposition",
        "Continue disposition requires its sole remaining_work text; terminal disposition carries no remaining work.",
    ),
    WorkBriefRelationalConstraint(
        "unique-authority-families",
        "Reviewed authority identities must be unique; each authority family pair and every family within one authority must be unique; each selector must be valid.",
    ),
    WorkBriefRelationalConstraint(
        "unique-contracts",
        "Cross-boundary contract invariants must be unique.",
    ),
    WorkBriefRelationalConstraint(
        "authority-authorization",
        "An authority, repository-policy, or existing-consumer authorization must name a reviewed authority_id and family pair exactly.",
    ),
    WorkBriefRelationalConstraint(
        "complete-coverage",
        "Cross-boundary coverage must contain exactly one record for every reviewed authority_id and family pair and no other records.",
    ),
    WorkBriefRelationalConstraint(
        "coverage-owner",
        "Each coverage owner must name an existing contract by its 1-based position in checkpoint.contracts, an acceptance criterion number, or a deferral identity, unless it gives a not-applicable reason.",
    ),
    WorkBriefRelationalConstraint(
        "contract-reference-form",
        "Coverage owners and obligation targets reference a contract with contract-ref and its 1-based position, never by repeating its invariant text; publication refuses the retained invariant-text form for new briefs.",
    ),
    WorkBriefRelationalConstraint(
        "prohibition-disposition",
        "A distinction containing an in-scope prohibition cannot be deferred or marked not-applicable.",
    ),
    WorkBriefRelationalConstraint(
        "unique-lifecycle-operations",
        "When a lifecycle partition is required, operation identities must be unique.",
    ),
    WorkBriefRelationalConstraint(
        "complete-obligation-correspondence",
        "Map every accepted obligation exactly once. Target an existing contract by position, a criterion, an allowed out-of-item deferral, or checkpoint-phasing within this item. Checkpoint phasing is legal only for a continue disposition and must copy its exact remaining_work. It is allowed for obligations that forbid deferral.",
    ),
    WorkBriefRelationalConstraint(
        "small-brief-route",
        "A small brief is published exactly for an item whose current definition records size_class small and declares no checkpoints, and a v6 brief for every other item; its scope entries together must name every accepted definition obligation exactly once and no other obligation.",
    ),
)


def describe_work_brief_contract() -> WorkBriefContract:
    """Return the strict schema and structural starters without choosing project facts."""
    return WorkBriefContract(
        schema="pinboard-work-brief-contract/v1",
        completion_rule=(
            "After selecting every applicable structural variant, every null is an unresolved required value. Fill it "
            "from accepted scope, reviewed authorities, and observed production consumers before publication; never "
            "infer missing facts. Empty optional collections may remain empty. When a null's JSON type is unclear, "
            "request the full contract and follow its generated payload schema instead of guessing from nearby fields."
        ),
        structural_selection_rule=(
            "For every applicable selection path, choose exactly one returned variant and replace the starter value at "
            "that path with its complete template before filling nulls. A starter's existing tagged value is only the "
            "first valid option, not a fixed semantic choice. Preserve all fields outside those explicit replacements."
        ),
        canonicalization_rule=(
            "Supply any valid JSON matching the work-brief schema (including normal indented JSON with any key order). "
            "Pinboard canonicalizes the decoded brief on publication to lexicographically sorted object keys, no "
            "insignificant whitespace, and exactly one trailing newline."
        ),
        fact_validation_boundary=(
            "Publication validates structure and cross-references, then stores canonical bytes. It does not resolve "
            "branch or base_revision against Git or prove semantic scope, authority, consumer, or verification claims; "
            "the caller and independent review own those facts."
        ),
        payload_schema=msgspec.Raw(
            msgspec.json.encode(msgspec.json.schema(work_brief_models.WorkBrief), order="sorted")
        ),
        local_starter=msgspec.Raw(msgspec.json.encode(_local_starter(), order="sorted")),
        cross_boundary_starter=msgspec.Raw(msgspec.json.encode(_cross_boundary_starter(), order="sorted")),
        local_structural_choices=_LOCAL_STRUCTURAL_CHOICES,
        cross_boundary_structural_choices=_CROSS_BOUNDARY_STRUCTURAL_CHOICES,
        relational_constraints=_RELATIONAL_CONSTRAINTS,
        small_payload_schema=msgspec.Raw(
            msgspec.json.encode(msgspec.json.schema(work_brief_models.SmallWorkBrief), order="sorted")
        ),
        small_starter=_raw(_small_starter()),
        small_structural_choices=_SMALL_STRUCTURAL_CHOICES,
    )


def describe_work_brief_starter(boundary: Literal["local", "cross-boundary", "small"]) -> WorkBriefStarterContract:
    """Return one complete unresolved starter without the much larger validation schema."""
    contract = describe_work_brief_contract()
    match boundary:
        case "local":
            starter, structural_choices = contract.local_starter, contract.local_structural_choices
        case "cross-boundary":
            starter, structural_choices = contract.cross_boundary_starter, contract.cross_boundary_structural_choices
        case "small":
            starter, structural_choices = contract.small_starter, contract.small_structural_choices
        case _ as unreachable:
            assert_never(unreachable)
    return WorkBriefStarterContract(
        schema="pinboard-work-brief-starter/v1",
        boundary=boundary,
        completion_rule=contract.completion_rule,
        structural_selection_rule=contract.structural_selection_rule,
        canonicalization_rule=contract.canonicalization_rule,
        fact_validation_boundary=contract.fact_validation_boundary,
        starter=starter,
        structural_choices=structural_choices,
        relational_constraints=contract.relational_constraints,
    )
