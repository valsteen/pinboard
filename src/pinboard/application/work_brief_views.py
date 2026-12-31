"""Mutable attempt views and the scope labels shared by launch prompts."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import assert_never

import msgspec

from pinboard.application import (
    query_models,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.application.artifacts import BriefArtifactRef
from pinboard.application.work_briefs import (
    coverage_owner_key,
    decode_attempt_brief,
)
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId


def _authorization_text(
    basis: work_brief_models.AcceptedScopeAuthorization
    | work_brief_models.AuthorityAuthorization
    | work_brief_models.RepositoryPolicyAuthorization
    | work_brief_models.ExistingConsumerAuthorization,
) -> str:
    match basis:
        case work_brief_models.AcceptedScopeAuthorization(item_id=item_id, scope_revision=revision):
            return f"accepted-scope:{item_id}@{revision}"
        case work_brief_models.AuthorityAuthorization(authority_id=authority_id, family=family):
            return f"authority:{authority_id}#{family}"
        case work_brief_models.RepositoryPolicyAuthorization(authority_id=authority_id, family=family):
            return f"repository-policy:{authority_id}#{family}"
        case work_brief_models.ExistingConsumerAuthorization(authority_id=authority_id, family=family):
            return f"existing-consumer:{authority_id}#{family}"
        case _ as unreachable:
            assert_never(unreachable)


def _architecture_text(impact: work_brief_models.ArchitectureImpact) -> str:
    match impact:
        case work_brief_models.NoArchitectureImpact(reason=reason):
            return f"none — {reason}"
        case work_brief_models.ReadOnlyArchitecture(selector=selector, reason=reason):
            return f"read-only — `{selector}` — {reason}"
        case work_brief_models.UpdateRequiredArchitecture(selector=selector, reason=reason):
            return f"update-required — `{selector}` — {reason}"
        case _ as unreachable:
            assert_never(unreachable)


def _section(lines: list[str], heading: str, values: tuple[str, ...]) -> None:
    lines.extend((f"## {heading}", ""))
    lines.extend(f"- {value}" for value in values)
    lines.append("")


def _obligation_target_text(
    target: work_brief_models.CurrentObligationTarget,
) -> str:
    match target:
        case work_brief_models.ContractRefObligationTarget(contract=position):
            return f"contract-ref:{position}"
        case work_brief_models.CriterionObligationTarget(number=number):
            return f"criterion:{number}"
        case work_brief_models.DeferralObligationTarget(deferral_id=deferral_id):
            return f"deferral:{deferral_id}"
        case work_brief_models.CheckpointPhasingObligationTarget(remaining_work=text):
            return f"checkpoint-phasing:{text}"
        case _ as unreachable:
            assert_never(unreachable)


def _contract_ref_note(
    owner: work_brief_models.CoverageOwner, contracts: tuple[work_brief_models.ContractRecord, ...]
) -> str:
    """Name the referenced contract's invariant beside a positional owner in the generated projection."""
    match owner:
        case work_brief_models.ContractRefCoverageOwner(contract=position):
            return f" ({contracts[position - 1].invariant})"
        case (
            work_brief_models.AcceptanceCoverageOwner()
            | work_brief_models.DeferredCoverageOwner()
            | work_brief_models.NotApplicableCoverageOwner()
            | work_brief_models.CompatibilityInvariantCoverageOwner()
        ):
            return ""
        case _ as unreachable:
            assert_never(unreachable)


def _boundary_text(
    checkpoint: work_brief_models.WorkBriefCheckpoint,
) -> str:
    match checkpoint:
        case work_brief_models.LocalCheckpoint():
            return "local"
        case work_brief_models.CrossBoundaryCheckpoint():
            return "cross-boundary"
        case _ as unreachable:
            assert_never(unreachable)


def render_work_brief_markdown(brief: work_brief_models.AcceptedBrief) -> bytes:
    """Render the selected operational brief family."""
    match brief:
        case work_brief_models.SmallWorkBrief():
            return _render_small_work_brief_markdown(brief)
        case work_brief_models.WorkBrief():
            return _render_work_brief_markdown(brief)
        case _ as unreachable:
            assert_never(unreachable)


def _brief_view_front_matter(brief: work_brief_models.AcceptedBrief) -> list[str]:
    return [
        "---",
        "kind: work-attempt-view",
        f"authority: {brief.schema}",
        f"attempt: {brief.attempt_id}",
        f"item_id: {brief.item_id}",
        f"branch: {brief.branch}",
        f"base_revision: {brief.base_revision}",
        f"owner_task_id: {brief.owner_task_id}",
        f"accepted_scope_revision: {brief.accepted_scope.revision}",
        f"accepted_scope_digest: {brief.accepted_scope.digest}",
        f"artifact_revision: {brief.artifact_revision}",
        f"checkout_selection: {brief.checkout_selection.value}",
        "---",
        "",
        "> Generated projection; canonical JSON is authoritative.",
        "",
    ]


def _render_small_work_brief_markdown(brief: work_brief_models.SmallWorkBrief) -> bytes:
    lines = [
        *_brief_view_front_matter(brief),
        f"# {brief.title}",
        "",
        brief.outcome,
        "",
        f"## Checkpoint: {brief.title}",
        "",
        f"- Checkpoint ID: `{work_brief_models.SMALL_BRIEF_CHECKPOINT_ID}`",
        "- Boundary: `small`",
        f"- Architecture impact: {_architecture_text(brief.architecture_impact)}",
        "",
        "## Scope",
        "",
    ]
    lines.extend(
        f"- {entry.statement} (discharges " + ", ".join(f"`{value}`" for value in entry.obligations) + ")"
        for entry in brief.scope
    )
    lines.append("")
    _section(lines, "Exclusions", brief.exclusions)
    lines.extend(("## Check", "", brief.check, "", "## Checkpoint disposition", "", "Terminal", ""))
    return "\n".join(lines).encode()


def _checkpoint_disposition_markdown(disposition: work_brief_models.CheckpointDisposition) -> tuple[str, ...]:
    match disposition:
        case work_brief_models.ContinueCheckpointDisposition(remaining_work=remaining_work):
            return ("", "## Checkpoint disposition", "", "Continue", "", "## Remaining work", "", remaining_work, "")
        case work_brief_models.TerminalCheckpointDisposition():
            return ("", "## Checkpoint disposition", "", "Terminal", "")
        case work_brief_models.FinalHumanStepsDisposition(steps=steps):
            return ("", "## Final human steps", "", *(f"- `{step.step_id}` — {step.description}" for step in steps))
        case _ as unreachable:
            assert_never(unreachable)


def brief_limits(brief: work_brief_models.AcceptedBrief) -> str:
    """Give both launch roles the same labelled view as the Markdown projection."""
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return ""
    accepted: list[str] = []
    phased: list[str] = []
    for entry in brief.exclusions:
        match entry:
            case work_brief_models.ItemNonScope(position=position, text=text):
                accepted.append(f"non_scope[{position}] — {text}")
            case work_brief_models.CheckpointPhasing(owner=owner):
                match owner:
                    case work_brief_models.RemainingWork(remaining_work=text):
                        phased.append(f"Continue checkpoint — {text}")
                    case work_brief_models.OwningItem():
                        phased.append(
                            f"{owner.item_id} revision {owner.accepted_scope.revision}, {owner.obligation_id} — {owner.statement}"
                        )
                    case _ as unreachable:
                        assert_never(unreachable)
            case _ as unreachable:
                assert_never(unreachable)
    lines: list[str] = []
    _section(lines, "Human-accepted non-scope", tuple(accepted))
    _section(lines, "Checkpoint phasing", tuple(phased))
    _section(
        lines,
        "Coordinator write limits (no human scope authority)",
        tuple(
            f"{boundary.surface} — {boundary.reason} Bounded read-only inspection is permitted."
            for boundary in brief.edit_boundaries
        ),
    )
    return "\n".join(lines)


def _render_work_brief_markdown(brief: work_brief_models.WorkBrief) -> bytes:
    checkpoint = brief.checkpoint
    lines = [
        *_brief_view_front_matter(brief),
        f"# {brief.title}",
        "",
        brief.outcome,
        "",
        f"## Checkpoint: {checkpoint.title}",
        "",
        f"- Checkpoint ID: `{checkpoint.checkpoint_id}`",
        f"- Boundary: `{_boundary_text(checkpoint)}`",
        f"- Architecture impact: {_architecture_text(checkpoint.architecture_impact)}",
        "",
        checkpoint.outcome_description,
        "",
    ]
    _section(lines, "Supported production roots", brief.supported_production_roots)
    _section(lines, "Scope", brief.scope)
    _section(lines, "Bootstrap", brief.bootstrap)
    _section(lines, "Compatibility", brief.compatibility)
    lines.append(brief_limits(brief))
    lines.extend(("## Product decision and provenance", "", brief.product_decision_and_provenance, ""))
    lines.extend(("## Testing strategy", "", brief.testing_strategy, ""))
    lines.extend(("## Obligation correspondence", ""))
    lines.extend(
        f"- `{row.obligation_id}` — `{_obligation_target_text(row.target)}`" for row in brief.obligation_correspondence
    )
    lines.append("")
    if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        lines.extend(("## Contract", ""))
        for record in checkpoint.contracts:
            lines.extend(
                (
                    f"### {record.invariant}",
                    "",
                    f"- Authority: {record.authority}",
                    f"- Consumer: {record.consumer}",
                    f"- Failure: {record.failure}",
                    f"- Verification: {record.verification}",
                    f"- Revalidation: {record.revalidation}",
                    f"- Authorization: `{_authorization_text(record.authorization_basis)}`",
                    "",
                )
            )
        lines.extend(("## Reviewed authorities", ""))
        lines.extend(
            (
                f"- `{authority.authority_id}` — `{authority.selector}` — `{authority.reviewed_sha256}` — "
                + ", ".join(f"`{family}`" for family in authority.families)
            )
            for authority in checkpoint.reviewed_authorities
        )
        lines.extend(("", "## Authoritative coverage", ""))
        for record in checkpoint.coverage:
            lines.extend(
                (
                    f"### {record.authority_id}#{record.family}",
                    "",
                    f"- Distinction: {record.distinction}",
                    f"- Consumer: {record.consumer}",
                    f"- Owner: `{coverage_owner_key(record.owner)[0]}:{coverage_owner_key(record.owner)[1]}`"
                    + _contract_ref_note(record.owner, checkpoint.contracts),
                    f"- Counterexample: {record.counterexample}",
                    "",
                )
            )
        match checkpoint.lifecycle_partition:
            case work_brief_models.NoLifecyclePartition(reason=reason):
                lines.extend(("## Lifecycle partition", "", f"Not applicable — {reason}", ""))
            case work_brief_models.RequiredLifecyclePartition(operations=operations):
                lines.extend(("## Lifecycle partition", ""))
                for operation in operations:
                    lines.extend(
                        (
                            f"### {operation.operation}",
                            "",
                            f"- Source state: {operation.source_state}",
                            f"- Authority: {operation.authority}",
                            f"- Evidence: {operation.evidence}",
                            f"- Effects: {operation.effects}",
                            f"- Illegal sibling: {operation.illegal_sibling}",
                            "",
                        )
                    )
            case _ as unreachable:
                assert_never(unreachable)
    lines.extend(("## Acceptance criteria", ""))
    lines.extend(f"{value.number}. {value.requirement}" for value in checkpoint.acceptance_criteria)
    lines.extend(("", "## Verification", ""))
    lines.extend(
        f"- `{_authorization_text(value.authorization_basis)}` — `{value.obligation}`"
        for value in checkpoint.verification
    )
    lines.extend(("", "## Deferrals", ""))
    lines.extend(
        f"- `{value.deferral_id}` — {value.reason} Reopen when: {value.reopen_when}" for value in checkpoint.deferrals
    )
    lines.extend(_checkpoint_disposition_markdown(checkpoint.disposition))
    return "\n".join(lines).encode()


def _render_attempt_brief_view(
    attempt: stored_state.StoredAttempt,
    reference: stored_state.ArtifactReference | BriefArtifactRef | None,
    artifacts: ArtifactReader,
) -> work_brief_models.WorkBriefResult[bytes]:
    brief = decode_attempt_brief(attempt, reference, artifacts)
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief
    return render_work_brief_markdown(brief)


def build_attempt_brief_views(
    state: stored_state.StoredWorkState, artifacts: ArtifactReader
) -> work_brief_models.WorkBriefResult[Mapping[AttemptId, bytes]]:
    result: dict[AttemptId, bytes] = {}
    references = {value.artifact_ref_id: value for value in state.artifact_references}
    for attempt in state.lifecycle.attempts:
        if attempt.state == work_models.AttemptState.DONE:
            continue
        reference = references.get(attempt.brief_artifact_ref_id)
        rendered = _render_attempt_brief_view(attempt, reference, artifacts)
        if isinstance(rendered, work_brief_models.WorkBriefFailure):
            return rendered
        result[attempt.attempt_id] = rendered
    return MappingProxyType(result)


def build_selected_attempt_brief_views(
    attempts: tuple[query_models.AttemptProjectionFacts, ...], artifacts: ArtifactReader
) -> work_brief_models.WorkBriefResult[Mapping[AttemptId, bytes]]:
    """Render only the accepted briefs required by selected attempt views."""

    result: dict[AttemptId, bytes] = {}
    for selected in attempts:
        attempt = selected.attempt
        if attempt.state == work_models.AttemptState.DONE:
            continue
        rendered = _render_attempt_brief_view(attempt, selected.brief_reference, artifacts)
        if isinstance(rendered, work_brief_models.WorkBriefFailure):
            return rendered
        result[attempt.attempt_id] = rendered
    return MappingProxyType(result)


def describe_attempt_state(attempt: stored_state.StoredAttempt, item_state: stored_state.StoredWorkItemState) -> str:
    if item_state == stored_state.StoredWorkItemState.SUPERSEDED:
        return "superseded (item superseded)"
    if item_state == stored_state.StoredWorkItemState.DROPPED:
        return "cancelled (item dropped)"
    return attempt.state.value


def render_attempt_history(
    attempt: stored_state.StoredAttempt,
    item_state: stored_state.StoredWorkItemState,
    archive_purged: bool,
    purged: frozenset[ArtifactRefId],
    receipts: tuple[stored_state.StoredTransitionReceipt, ...],
) -> bytes | None:
    """Render a closed attempt from receipt facts when its evidence was purged."""
    if archive_purged or attempt.brief_artifact_ref_id in purged:
        return render_closed_attempt_history(attempt, item_state, receipts)
    return None


def _receipt_belongs_to_attempt(receipt: stored_state.StoredTransitionReceipt, attempt_id: str) -> bool:
    if str(receipt.subject_id) != attempt_id:
        return False
    if receipt.input_schema == "attempt-authority/v1":
        return str(receipt.action_id).startswith(f"continue:attempt-authority:{attempt_id}:")
    if receipt.input_schema in ("preparation-authority/v1", "proposal-intake/v1"):
        return False
    return (
        isinstance(receipt.action_kind, decision_models.ActionKind)
        and decision_models.action_semantics(receipt.action_kind).subject_kind
        == decision_models.ActionSubjectKind.ATTEMPT
        and str(receipt.action_id) == f"{receipt.action_kind.value}:{attempt_id}"
    )


def render_closed_attempt_history(
    attempt: stored_state.StoredAttempt,
    item_state: stored_state.StoredWorkItemState,
    receipts: tuple[stored_state.StoredTransitionReceipt, ...],
) -> bytes:
    """Render the stored history of an attempt whose content was intentionally purged."""
    lines = [
        f"# Closed attempt {attempt.attempt_id}",
        "",
        f"Item: {attempt.item_id}",
        f"State: {describe_attempt_state(attempt, item_state)}",
        f"Branch: {attempt.branch}",
        f"Base revision: {attempt.base_revision}",
        f"Candidate revision: {attempt.candidate_revision or 'none'}",
        f"Accepted definition revision: {attempt.accepted_scope_revision}",
        "",
        "Closed-only artifact payloads were intentionally purged.",
        "",
        "## Acceptance receipts",
        "",
    ]
    for receipt in receipts:
        if not _receipt_belongs_to_attempt(receipt, str(attempt.attempt_id)):
            continue
        if receipt.outcome_schema == "checkpoint-acceptance/v2":
            outcome = msgspec.json.decode(bytes(receipt.outcome_payload), type=history.CheckpointAcceptanceOutcome)
            lines.append(
                f"- [{receipt.history_id}](../history/{receipt.history_id}.md) "
                f"Checkpoint `{outcome.checkpoint}`, candidate `{outcome.candidate}`. "
                f"{history.nest_record_text(outcome.evidence, '  ')}"
            )
        elif receipt.outcome_schema == "completion-acceptance/v2":
            outcome = msgspec.json.decode(bytes(receipt.outcome_payload), type=history.CompletionAcceptanceOutcome)
            lines.append(
                f"- [{receipt.history_id}](../history/{receipt.history_id}.md) "
                f"Completed with candidate `{outcome.candidate}`. {history.nest_record_text(outcome.evidence, '  ')}"
            )
    return ("\n".join(lines) + "\n").encode()
