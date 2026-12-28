"""Frozen inputs to pinboard-history-archive/v1, independent of prompt and view text.

The Markdown is part of the certificate wire format. Remove this codec only
when no supported history reader needs v1 certificates.
"""

from datetime import datetime
from enum import Enum
from hashlib import sha256
from typing import NewType, assert_never

import msgspec

from pinboard.application import stored_state, work_briefs
from pinboard.application import work_brief_compatibility_models as historical
from pinboard.application import work_brief_models as models

CertificateText = NewType("CertificateText", str)


class ArtifactKind(Enum):
    """The released v1 certificate kind vocabulary."""

    REQUIREMENTS = "requirements"
    BRIEF = "brief"
    RESULT = "result"
    EVIDENCE = "evidence"


class _Attempt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: str
    item_id: str
    state: str
    branch: str
    base_revision: str
    provenance: str
    brief_artifact_ref_id: int
    result_artifact_ref_id: int | None
    candidate_revision: str | None
    candidate_recorded_at: datetime | None
    accepted_scope_revision: int
    accepted_scope_digest: str
    subject_revision: int
    recorded_at: datetime
    updated_at: datetime


class _Receipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: int
    project_revision: int
    action_id: str
    action_kind: str
    subject_id: str
    artifact_ref_id: int | None
    authorization: str
    actor_task_id: str | None
    actor_host_id: str | None
    input_schema: str
    input_payload: bytes
    outcome_schema: str
    outcome_payload: bytes
    committed_at: datetime


def attempt_digest(attempt: stored_state.StoredAttempt) -> str:
    value = _Attempt(
        attempt.attempt_id,
        attempt.item_id,
        attempt.state.value,
        attempt.branch,
        attempt.base_revision,
        attempt.provenance,
        attempt.brief_artifact_ref_id,
        attempt.result_artifact_ref_id,
        attempt.candidate_revision,
        attempt.candidate_recorded_at,
        attempt.accepted_scope_revision,
        attempt.accepted_scope_digest,
        attempt.subject_revision,
        attempt.recorded_at,
        attempt.updated_at,
    )
    return sha256(msgspec.json.encode(value, order="sorted")).hexdigest()


def receipt_digest(receipt: stored_state.StoredTransitionReceipt) -> str:
    value = _Receipt(
        receipt.history_id,
        receipt.project_revision,
        receipt.action_id,
        receipt.action_kind.value,
        receipt.subject_id,
        receipt.artifact_ref_id,
        receipt.authorization.value,
        receipt.actor_task_id,
        receipt.actor_host_id,
        receipt.input_schema,
        receipt.input_payload,
        receipt.outcome_schema,
        receipt.outcome_payload,
        receipt.committed_at,
    )
    return sha256(msgspec.json.encode(value, order="sorted")).hexdigest()


def _authorization(value: models.AuthorizationBasis) -> str:
    match value:
        case models.AcceptedScopeAuthorization():
            return f"accepted-scope:{value.item_id}@{value.scope_revision}"
        case models.AuthorityAuthorization():
            return f"authority:{value.authority_id}#{value.family}"
        case models.RepositoryPolicyAuthorization():
            return f"repository-policy:{value.authority_id}#{value.family}"
        case models.ExistingConsumerAuthorization():
            return f"existing-consumer:{value.authority_id}#{value.family}"
        case _ as unreachable:
            assert_never(unreachable)


def _impact(value: models.ArchitectureImpact) -> str:
    match value:
        case models.NoArchitectureImpact():
            return f"none — {value.reason}"
        case models.ReadOnlyArchitecture():
            return f"read-only — `{value.selector}` — {value.reason}"
        case models.UpdateRequiredArchitecture():
            return f"update-required — `{value.selector}` — {value.reason}"
        case _ as unreachable:
            assert_never(unreachable)


def _target(value: models.ObligationTarget | models.CurrentObligationTarget) -> str:
    match value:
        case models.ContractRefObligationTarget():
            return f"contract-ref:{value.contract}"
        case models.CompatibilityInvariantObligationTarget():
            return f"contract:{value.invariant}"
        case models.CriterionObligationTarget():
            return f"criterion:{value.number}"
        case models.DeferralObligationTarget():
            return f"deferral:{value.deferral_id}"
        case models.CheckpointPhasingObligationTarget():
            return f"checkpoint-phasing:{value.remaining_work}"
        case _ as unreachable:
            assert_never(unreachable)


def _section(name: str, values: tuple[str, ...]) -> str:
    return f"## {name}\n\n" + "".join(f"- {entry}\n" for entry in values) + "\n"


def _limits(brief: work_briefs.CheckpointWorkBriefValue) -> str:
    if not isinstance(brief, (models.WorkBrief, models.CompatibilityWorkBriefV5)):
        return _section("Non-goals", brief.non_goals)
    accepted: list[str] = []
    phased: list[str] = []
    for entry in brief.exclusions:
        match entry:
            case models.ItemNonScope():
                accepted.append(f"non_scope[{entry.position}] — {entry.text}")
            case models.CheckpointPhasing(owner=owner):
                match owner:
                    case models.RemainingWork():
                        phased.append(f"Continue checkpoint — {owner.remaining_work}")
                    case models.OwningItem():
                        phased.append(
                            f"{owner.item_id} revision {owner.accepted_scope.revision}, {owner.obligation_id} — {owner.statement}"
                        )
                    case _ as unreachable:
                        assert_never(unreachable)
            case _ as unreachable:
                assert_never(unreachable)
    boundaries = tuple(
        f"{entry.surface} — {entry.reason} Bounded read-only inspection is permitted."
        for entry in brief.edit_boundaries
    )
    return (
        _section("Human-accepted non-scope", tuple(accepted))
        + _section("Checkpoint phasing", tuple(phased))
        + _section("Coordinator write limits (no human scope authority)", boundaries)
    )


def _contracts(checkpoint: models.CrossBoundaryCheckpoint | historical.HistoricalCrossBoundaryCheckpoint) -> str:
    parts = ["## Contract\n\n"]
    parts.extend(
        f"### {contract.invariant}\n\n- Authority: {contract.authority}\n- Consumer: {contract.consumer}\n"
        f"- Failure: {contract.failure}\n- Verification: {contract.verification}\n"
        f"- Revalidation: {contract.revalidation}\n- Authorization: `{_authorization(contract.authorization_basis)}`\n\n"
        for contract in checkpoint.contracts
    )
    parts.append("## Reviewed authorities\n\n")
    for source in checkpoint.reviewed_authorities:
        families = ", ".join(f"`{family}`" for family in source.families)
        parts.append(f"- `{source.authority_id}` — `{source.selector}` — `{source.reviewed_sha256}` — {families}\n")
    parts.append("\n## Authoritative coverage\n\n")
    for row in checkpoint.coverage:
        kind, key = work_briefs.coverage_owner_key(row.owner)
        note = (
            f" ({checkpoint.contracts[row.owner.contract - 1].invariant})"
            if isinstance(row.owner, models.ContractRefCoverageOwner)
            else ""
        )
        parts.append(
            f"### {row.authority_id}#{row.family}\n\n- Distinction: {row.distinction}\n- Consumer: {row.consumer}\n"
            f"- Owner: `{kind}:{key}`{note}\n- Counterexample: {row.counterexample}\n\n"
        )
    parts.append("## Lifecycle partition\n\n")
    match checkpoint.lifecycle_partition:
        case models.NoLifecyclePartition(reason=reason):
            parts.append(f"Not applicable — {reason}\n\n")
        case models.RequiredLifecyclePartition(operations=operations):
            parts.extend(
                f"### {op.operation}\n\n- Source state: {op.source_state}\n- Authority: {op.authority}\n"
                f"- Evidence: {op.evidence}\n- Effects: {op.effects}\n- Illegal sibling: {op.illegal_sibling}\n\n"
                for op in operations
            )
        case _ as unreachable:
            assert_never(unreachable)
    return "".join(parts)


def _ending(brief: work_briefs.CheckpointWorkBriefValue) -> str:
    match brief:
        case historical.HistoricalWorkBriefV2() | historical.HistoricalWorkBriefV3():
            return f"## Remaining work\n\n{brief.remaining_work}\n"
        case models.WorkBrief() | models.CompatibilityWorkBriefV4() | models.CompatibilityWorkBriefV5():
            match brief.checkpoint.disposition:
                case models.TerminalCheckpointDisposition():
                    return "## Checkpoint disposition\n\nTerminal\n"
                case models.ContinueCheckpointDisposition(remaining_work=remaining):
                    return f"## Checkpoint disposition\n\nContinue\n\n## Remaining work\n\n{remaining}\n"
                case models.FinalHumanStepsDisposition(steps=steps):
                    return "## Final human steps\n\n" + "\n".join(
                        f"- `{step.step_id}` — {step.description}" for step in steps
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def brief_text(brief: work_briefs.HistoricalWorkBriefValue) -> CertificateText:
    checkout = (
        ""
        if isinstance(brief, historical.HistoricalWorkBriefV2)
        else f"checkout_selection: {brief.checkout_selection.value}\n"
    )
    header = (
        f"---\nkind: work-attempt-view\nauthority: {brief.schema}\nattempt: {brief.attempt_id}\nitem_id: {brief.item_id}\n"
        f"branch: {brief.branch}\nbase_revision: {brief.base_revision}\nowner_task_id: {brief.owner_task_id}\n"
        f"accepted_scope_revision: {brief.accepted_scope.revision}\naccepted_scope_digest: {brief.accepted_scope.digest}\n"
        f"artifact_revision: {brief.artifact_revision}\n{checkout}---\n\n> Generated projection; canonical JSON is authoritative.\n\n"
        f"# {brief.title}\n\n{brief.outcome}\n\n"
    )
    if isinstance(brief, models.SmallWorkBrief):
        scope = tuple(
            f"{row.statement} (discharges " + ", ".join(f"`{obligation}`" for obligation in row.obligations) + ")"
            for row in brief.scope
        )
        return CertificateText(
            header + f"## Checkpoint: {brief.title}\n\n- Checkpoint ID: `delivery`\n- Boundary: `small`\n"
            f"- Architecture impact: {_impact(brief.architecture_impact)}\n\n"
            + _section("Scope", scope)
            + _section("Exclusions", brief.exclusions)
            + f"## Check\n\n{brief.check}\n\n## Checkpoint disposition\n\nTerminal\n"
        )
    point = brief.checkpoint
    match point:
        case models.LocalCheckpoint() | historical.HistoricalLocalCheckpoint():
            boundary = "local"
            contracts = ""
        case models.CrossBoundaryCheckpoint() | historical.HistoricalCrossBoundaryCheckpoint():
            boundary = "cross-boundary"
            contracts = _contracts(point)
        case _ as unreachable:
            assert_never(unreachable)
    correspondence = (
        ""
        if isinstance(brief, historical.HistoricalWorkBriefV2)
        else _section(
            "Obligation correspondence",
            tuple(f"`{row.obligation_id}` — `{_target(row.target)}`" for row in brief.obligation_correspondence),
        )
    )
    criteria = "".join(f"{criterion.number}. {criterion.requirement}\n" for criterion in point.acceptance_criteria)
    checks = tuple(
        f"`{_authorization(check.authorization_basis)}` — `{check.obligation}`" for check in point.verification
    )
    deferrals = tuple(f"`{row.deferral_id}` — {row.reason} Reopen when: {row.reopen_when}" for row in point.deferrals)
    return CertificateText(
        header + f"## Checkpoint: {point.title}\n\n- Checkpoint ID: `{point.checkpoint_id}`\n- Boundary: `{boundary}`\n"
        f"- Architecture impact: {_impact(point.architecture_impact)}\n\n{point.outcome_description}\n\n"
        + _section("Supported production roots", brief.supported_production_roots)
        + _section("Scope", brief.scope)
        + _section("Bootstrap", brief.bootstrap)
        + _section("Compatibility", brief.compatibility)
        + _limits(brief)
        + f"## Product decision and provenance\n\n{brief.product_decision_and_provenance}\n\n## Testing strategy\n\n{brief.testing_strategy}\n\n"
        + correspondence
        + contracts
        + f"## Acceptance criteria\n\n{criteria}\n"
        + _section("Verification", checks)
        + _section("Deferrals", deferrals)
        + _ending(brief)
    )
