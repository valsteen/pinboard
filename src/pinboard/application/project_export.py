"""Strict portable project export models and pure projection from exact export facts."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.application import (
    action_models,
    artifact_identity,
    initiative_records,
    query_models,
    released_receipt_compatibility,
    stored_state,
    unblockers,
    work_brief_models,
)
from pinboard.application import (
    design_notes as note_models,
)
from pinboard.domain import decision_models, work_models
from pinboard.domain import initiatives as initiative_models
from pinboard.domain.identifiers import ProposalId


class ContentEncoding(Enum):
    UTF8 = "utf-8"
    BASE64 = "base64"


class ProjectExportProjectV13(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    application: Literal["pinboard"]
    schema_version: Literal[23]
    created_at: str
    updated_at: str


class ProjectExportProjectV12(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    application: Literal["pinboard"]
    schema_version: Literal[22]
    created_at: str
    updated_at: str


class ProjectExportProjectV11(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    application: Literal["pinboard"]
    schema_version: Literal[21]
    created_at: str
    updated_at: str


class ProjectExportProjectV20(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    application: Literal["pinboard"]
    schema_version: Literal[20]
    created_at: str
    updated_at: str


class ProjectExportWorkItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    state: stored_state.StoredWorkItemState
    timing: work_models.Timing | None
    source: str | None
    outcome_evidence: str | None
    next_action: str | None
    notes: str | None
    subject_revision: int
    recorded_at: str
    updated_at: str
    queue_position: int | None


class ProjectExportUnblocker(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """What one held item currently waits for."""

    item_id: str
    unblocker: unblockers.UnblockerPayload


class ProjectExportReleasedHold(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One unstarted items hold released automatically at the named transition receipt."""

    history_id: int
    item_id: str
    previous_state: stored_state.StoredWorkItemState
    previous_subject_revision: int
    unblocker: unblockers.ItemsToFinishPayload


class ProjectExportReviewBase(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The earlier reviewed submission an amendment-only delta review may compare against."""

    candidate: str
    snapshot_artifact_ref_id: int
    ready_review_artifact_ref_id: int


class ProjectExportMigratedAmendmentEnd(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="historical-at-v15-migration", tag_field="kind"
):
    pass


class ProjectExportSupersededAmendment(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="superseded", tag_field="kind"
):
    history_id: int
    human_decision: str


class ProjectExportAmendment(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One recorded attempt amendment, keyed by the receipt that recorded it."""

    history_id: int
    attempt_id: str
    prior_attempt_revision: int
    recorded_at: str
    amendment_class: work_models.AmendmentClass
    change: str
    reason: str
    human_decision: str
    brief_artifact_ref_id: int
    cleared_candidate: str | None
    cleared_snapshot_artifact_ref_id: int | None
    review_base: ProjectExportReviewBase | None
    end: ProjectExportMigratedAmendmentEnd | ProjectExportSupersededAmendment | None


class ProjectExportDefinitionRevision(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    revision: int
    digest: str
    definition: query_models.DefinitionView
    reason: str
    source_task_id: str
    before_digest: str | None
    after_digest: str
    accepted_project_revision: int
    accepted_at: str


class ProjectExportDependency(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    dependency_id: str
    position: int
    checkpoint_id: str | None


class ProjectExportAttempt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: str
    item_id: str
    state: work_models.AttemptState
    branch: str
    base_revision: str
    provenance: str
    brief_artifact_ref_id: int
    result_artifact_ref_id: int | None
    candidate_revision: str | None
    candidate_recorded_at: str | None
    accepted_scope_revision: int
    accepted_scope_digest: str
    subject_revision: int
    recorded_at: str
    updated_at: str


class ProjectExportProposal(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    proposal_id: str
    created_at: str
    recorded_at: str
    source_task_id: str
    user_label: str
    trigger: str
    why_it_matters: str
    effect: str
    unlock: str
    urgency_evidence: str
    subject_revision: int
    evidence: tuple[str, ...]
    freshness: tuple[str, ...]


class IndependentProposalRelation(
    msgspec.Struct,
    tag="independent",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str


class PrerequisiteProposalRelation(
    msgspec.Struct,
    tag="prerequisite",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str
    target_item_id: str


class FollowUpProposalRelation(
    msgspec.Struct,
    tag="follow-up",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str
    target_item_id: str
    checkpoint_id: str | None


class DuplicateProposalRelation(
    msgspec.Struct,
    tag="duplicate",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str
    target_item_id: str


class ContradictionProposalRelation(
    msgspec.Struct,
    tag="contradiction",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str
    target_item_id: str


class ClarificationProposalRelation(
    msgspec.Struct,
    tag="clarification",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str


class PlannedReplacementProposalRelation(
    msgspec.Struct,
    tag="planned-replacement",
    tag_field="kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    proposal_id: str
    affected_item_id: str
    replacement_cost: str


type ProjectExportProposalRelation = (
    IndependentProposalRelation
    | PrerequisiteProposalRelation
    | FollowUpProposalRelation
    | DuplicateProposalRelation
    | ContradictionProposalRelation
    | ClarificationProposalRelation
    | PlannedReplacementProposalRelation
)


class ProjectExportPlannedReplacement(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    affected_item_id: str
    relation_revision: int
    replacement_item_id: str
    replacement_cost: str
    status: work_models.PlannedReplacementStatus
    recorded_by: str
    recorded_at: str
    accepted_project_revision: int


class ProjectExportReplacementDisposition(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    affected_item_id: str
    relation_revision: int
    rationale: str
    accepted_cost: str
    recorded_by: str
    recorded_at: str
    accepted_project_revision: int


class ProjectExportTransition(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: int
    project_revision: int
    action_id: str
    action_kind: str
    subject_id: str
    artifact_ref_id: int | None
    authorization: decision_models.AuthorizationKind
    actor_task_id: str | None
    actor_host_id: str | None
    input_schema: str
    input: msgspec.Raw
    outcome_schema: str
    outcome: msgspec.Raw
    committed_at: str

    def __post_init__(self) -> None:
        released_receipt_compatibility.decode_released_action_kind(self.action_kind)


class ProjectExportItemArtifactLinkV11(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    artifact_ref_id: int
    role: work_models.ArtifactKind
    position: int


class ProjectExportArtifactReferenceV11(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: int
    logical_name: str
    revision: int
    kind: work_models.ArtifactKind
    selector: str
    filename: str
    media_type: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int
    created_at: str
    owners: tuple[artifact_identity.Ownership, ...]


class ArtifactAvailability(Enum):
    AVAILABLE = "available"
    PURGED = "purged"


class ProjectExportArtifactReferenceV13(ProjectExportArtifactReferenceV11, frozen=True):
    availability: ArtifactAvailability


class ProjectExportArtifactContent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: int
    encoding: ContentEncoding
    content: str


class ProjectExportAcceptedScope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: int
    digest: str


class ProjectExportCheckpointIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    id: str
    sha256: str


class ProjectExportPortableArtifactIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    role: Literal["accepted-brief", "candidate", "result", "implementation-review", "brief-review"]
    kind: Literal["brief", "result", "evidence"]
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int


class ProjectExportLocalReviewBasis(
    msgspec.Struct,
    tag="local",
    tag_field="boundary",
    frozen=True,
    forbid_unknown_fields=True,
):
    pass


class ProjectExportCrossBoundaryReviewBasis(
    msgspec.Struct,
    tag="cross-boundary",
    tag_field="boundary",
    frozen=True,
    forbid_unknown_fields=True,
):
    brief_review: ProjectExportPortableArtifactIdentity
    checkpoint_sha256: str
    reviewed_authority_set_sha256: str


type ProjectExportReviewBasis = (
    ProjectExportLocalReviewBasis | ProjectExportCrossBoundaryReviewBasis | work_brief_models.SmallWorkReviewBasis
)


class ProjectExportCheckpointPackageV3(
    msgspec.Struct,
    tag="pinboard-checkpoint-review-package/v3",
    tag_field="schema",
    frozen=True,
    forbid_unknown_fields=True,
):
    history_id: int
    package_artifact_ref_id: int
    attempt_id: str
    item_id: str
    candidate: str
    acceptance_evidence: str
    accepted_scope: ProjectExportAcceptedScope
    checkpoint: ProjectExportCheckpointIdentity
    candidate_snapshot: ProjectExportPortableArtifactIdentity
    accepted_brief: ProjectExportPortableArtifactIdentity
    result: ProjectExportPortableArtifactIdentity
    implementation_review: ProjectExportPortableArtifactIdentity
    verdict: Literal["ready"]
    review_basis: ProjectExportReviewBasis


class ProjectExportAcceptedBriefCompletionIdentity(
    msgspec.Struct, tag="accepted-brief", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["brief"]
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int


class ProjectExportTerminalResultCompletionIdentity(
    msgspec.Struct, tag="terminal-result", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["result"]
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int


class ProjectExportFinalReviewCompletionIdentity(
    msgspec.Struct, tag="final-review", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["evidence"]
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int


class ProjectExportCheckpointPackageCompletionIdentity(
    msgspec.Struct, tag="checkpoint-review-package", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    kind: Literal["evidence"]
    key: str
    revision: int
    selector: str
    content_sha256: str
    size_bytes: int


class ProjectExportCompletionCheckpointCoverage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: int
    checkpoint: ProjectExportCheckpointIdentity
    candidate: str
    package: ProjectExportCheckpointPackageCompletionIdentity
    disposition: Literal["reused", "revalidated"]
    evidence: str


class _ProjectExportCompletionReviewPackage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: int
    package_artifact_ref_id: int
    attempt_id: str
    item_id: str
    candidate: str
    outcome_evidence: str
    reviewer_task_id: str
    accepted_scope: ProjectExportAcceptedScope
    accepted_brief: ProjectExportAcceptedBriefCompletionIdentity
    checkpoint_coverage: tuple[ProjectExportCompletionCheckpointCoverage, ...]


class _ProjectExportCompletionReports(_ProjectExportCompletionReviewPackage, frozen=True):
    terminal_result: ProjectExportTerminalResultCompletionIdentity
    final_review: ProjectExportFinalReviewCompletionIdentity


class ProjectExportCompletionReviewPackageV1(
    _ProjectExportCompletionReports, tag="pinboard-completion-review-package/v1", tag_field="schema", frozen=True
):
    pass


class ProjectExportCompletionReviewPackageV2(
    _ProjectExportCompletionReports, tag="pinboard-completion-review-package/v2", tag_field="schema", frozen=True
):
    pass


class _ProjectExportVerifiedCompletionReviewPackage(_ProjectExportCompletionReviewPackage, frozen=True):
    snapshot: work_brief_models.AcceptedCompletionEvidence
    ready_review: work_brief_models.AcceptedCompletionEvidence
    continued_acceptance_history_id: int | None
    accounting: action_models.CompletionAccountingPayload | None
    landing: work_brief_models.CompletionLandingEvidence | None


class ProjectExportCompletionReviewPackageV3(
    _ProjectExportVerifiedCompletionReviewPackage,
    tag="pinboard-completion-review-package/v3",
    tag_field="schema",
    frozen=True,
):
    pass


class ProjectExportCompletionReviewPackageV4(
    _ProjectExportVerifiedCompletionReviewPackage,
    tag="pinboard-completion-review-package/v4",
    tag_field="schema",
    frozen=True,
):
    pass


type ProjectExportCompletionReviewPackage = (
    ProjectExportCompletionReviewPackageV1
    | ProjectExportCompletionReviewPackageV2
    | ProjectExportCompletionReviewPackageV3
    | ProjectExportCompletionReviewPackageV4
)


class ProjectExportBriefDerivation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    brief_artifact_ref_id: int
    parent_brief_artifact_ref_id: int
    attempt_id: str
    history_id: int


class ProjectExportBriefReviewBinding(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    brief_artifact_ref_id: int
    attempt_id: str
    review_artifact_ref_id: int
    reviewed_brief_artifact_ref_id: int
    binding_kind: work_models.BriefReviewBindingKind


class _ProjectExport[
    Schema: str,
    Authority: str,
    Project: msgspec.Struct,
    ItemArtifactLink: msgspec.Struct,
    ArtifactReference: msgspec.Struct,
](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Schema
    authority: Authority
    revision: int
    project: Project
    work_items: tuple[ProjectExportWorkItem, ...]
    unblockers: tuple[ProjectExportUnblocker, ...]
    released_holds: tuple[ProjectExportReleasedHold, ...]
    definition_revisions: tuple[ProjectExportDefinitionRevision, ...]
    dependencies: tuple[ProjectExportDependency, ...]
    attempts: tuple[ProjectExportAttempt, ...]
    amendments: tuple[ProjectExportAmendment, ...]
    brief_derivations: tuple[ProjectExportBriefDerivation, ...]
    brief_review_bindings: tuple[ProjectExportBriefReviewBinding, ...]
    proposals: tuple[ProjectExportProposal, ...]
    proposal_relations: tuple[ProjectExportProposalRelation, ...]
    planned_replacements: tuple[ProjectExportPlannedReplacement, ...]
    replacement_dispositions: tuple[ProjectExportReplacementDisposition, ...]
    transitions: tuple[ProjectExportTransition, ...]
    item_artifact_links: tuple[ItemArtifactLink, ...]
    artifact_references: tuple[ArtifactReference, ...]
    artifact_contents: tuple[ProjectExportArtifactContent, ...]
    checkpoint_packages: tuple[ProjectExportCheckpointPackageV3, ...]
    completion_packages: tuple[ProjectExportCompletionReviewPackage, ...]
    initiatives: tuple[initiative_records.InitiativeRecord, ...]
    off_roadmap_episodes: tuple[initiative_records.OffRoadmapEpisodeRecord, ...]


class ProjectExportV13(
    _ProjectExport[
        Literal["pinboard-project-export/v13"],
        Literal["sqlite-v23"],
        ProjectExportProjectV13,
        ProjectExportItemArtifactLinkV11,
        ProjectExportArtifactReferenceV13,
    ],
    frozen=True,
):
    schema: Literal["pinboard-project-export/v13"]
    queue_revision: Annotated[int, msgspec.Meta(ge=0)]
    design_notes: tuple[note_models.DesignNoteLink, ...]


class ProjectExportV12(
    _ProjectExport[
        Literal["pinboard-project-export/v12"],
        Literal["sqlite-v22"],
        ProjectExportProjectV12,
        ProjectExportItemArtifactLinkV11,
        ProjectExportArtifactReferenceV11,
    ],
    frozen=True,
):
    schema: Literal["pinboard-project-export/v12"]
    queue_revision: Annotated[int, msgspec.Meta(ge=0)]
    design_notes: tuple[note_models.DesignNoteLink, ...]


class ProjectExportV11(
    _ProjectExport[
        Literal["pinboard-project-export/v11"],
        Literal["sqlite-v21"],
        ProjectExportProjectV11,
        ProjectExportItemArtifactLinkV11,
        ProjectExportArtifactReferenceV11,
    ],
    frozen=True,
):
    schema: Literal["pinboard-project-export/v11"]
    queue_revision: Annotated[int, msgspec.Meta(ge=0)]
    design_notes: tuple[note_models.DesignNoteLink, ...]


@dataclass(frozen=True, slots=True)
class ProjectExportState:
    """One batch of exported relations without local-only authority state."""

    lifecycle: stored_state.LifecycleRecords
    queue_revision: int
    proposals: stored_state.ProposalRecords
    replacements: stored_state.ReplacementRecords
    artifact_references: tuple[stored_state.ArtifactReference, ...]
    transition_receipts: tuple[stored_state.StoredTransitionReceipt, ...]
    initiatives: tuple[initiative_models.Initiative, ...]
    off_roadmap_episodes: tuple[initiative_models.OffRoadmapEpisode, ...]
    design_notes: tuple[note_models.DesignNoteLink, ...]


def merge_project_export_batches(  # noqa: PLR0915 - collect every relation from each shared-revision batch
    batches: Iterable[ProjectExportState],
) -> ProjectExportState:
    """Materialize the current canonical result from a batch-capable source."""

    iterator = iter(batches)
    try:
        first = next(iterator)
    except StopIteration:
        raise ValueError("Project export requires one project batch.") from None
    lifecycle, proposals, replacements = first.lifecycle, first.proposals, first.replacements
    artifact_references = list(first.artifact_references)
    transition_receipts = list(first.transition_receipts)
    initiatives = list(first.initiatives)
    off_roadmap_episodes = list(first.off_roadmap_episodes)
    notes = list(first.design_notes)
    work_items = list(lifecycle.work_items)
    dependencies = list(lifecycle.dependencies)
    attempts = list(lifecycle.attempts)
    definition_revisions = list(lifecycle.definition_revisions)
    checkpoint_acceptances = list(lifecycle.checkpoint_acceptances)
    batch_references = list(lifecycle.decision_batch_references)
    held = list(lifecycle.unblockers)
    recorded_amendments = list(lifecycle.amendments)
    released_holds = list(lifecycle.released_holds)
    brief_derivations = list(lifecycle.brief_derivations)
    brief_review_bindings = list(lifecycle.brief_review_bindings)
    proposal_values = list(proposals.proposals)
    evidence = list(proposals.evidence)
    freshness = list(proposals.freshness)
    planned_replacements = list(replacements.planned_replacements)
    replacement_dispositions = list(replacements.dispositions)
    for batch in iterator:
        if batch.lifecycle.project != lifecycle.project or batch.queue_revision != first.queue_revision:
            raise ValueError("Project export batches do not share one project revision.")
        work_items.extend(batch.lifecycle.work_items)
        dependencies.extend(batch.lifecycle.dependencies)
        attempts.extend(batch.lifecycle.attempts)
        definition_revisions.extend(batch.lifecycle.definition_revisions)
        checkpoint_acceptances.extend(batch.lifecycle.checkpoint_acceptances)
        batch_references.extend(batch.lifecycle.decision_batch_references)
        held.extend(batch.lifecycle.unblockers)
        recorded_amendments.extend(batch.lifecycle.amendments)
        released_holds.extend(batch.lifecycle.released_holds)
        brief_derivations.extend(batch.lifecycle.brief_derivations)
        brief_review_bindings.extend(batch.lifecycle.brief_review_bindings)
        proposal_values.extend(batch.proposals.proposals)
        evidence.extend(batch.proposals.evidence)
        freshness.extend(batch.proposals.freshness)
        planned_replacements.extend(batch.replacements.planned_replacements)
        replacement_dispositions.extend(batch.replacements.dispositions)
        artifact_references.extend(batch.artifact_references)
        transition_receipts.extend(batch.transition_receipts)
        initiatives.extend(batch.initiatives)
        off_roadmap_episodes.extend(batch.off_roadmap_episodes)
        notes.extend(batch.design_notes)
    return ProjectExportState(
        stored_state.LifecycleRecords(
            lifecycle.project,
            tuple(work_items),
            tuple(dependencies),
            tuple(attempts),
            tuple(definition_revisions),
            checkpoint_acceptances=tuple(checkpoint_acceptances),
            decision_batch_references=tuple(batch_references),
            unblockers=tuple(held),
            amendments=tuple(recorded_amendments),
            released_holds=tuple(released_holds),
            brief_derivations=tuple(brief_derivations),
            brief_review_bindings=tuple(brief_review_bindings),
        ),
        first.queue_revision,
        stored_state.ProposalRecords(tuple(proposal_values), tuple(evidence), tuple(freshness)),
        stored_state.ReplacementRecords(tuple(planned_replacements), tuple(replacement_dispositions)),
        tuple(artifact_references),
        tuple(transition_receipts),
        tuple(initiatives),
        tuple(off_roadmap_episodes),
        tuple(notes),
    )


def project_artifact_reference(
    reference: stored_state.ArtifactReference,
    *,
    media_type: str,
    availability: ArtifactAvailability,
) -> ProjectExportArtifactReferenceV13:
    return ProjectExportArtifactReferenceV13(
        int(reference.artifact_ref_id),
        reference.key,
        reference.revision,
        reference.kind,
        reference.selector,
        PurePosixPath(reference.selector).name,
        media_type,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
        reference.created_at.isoformat(),
        reference.owners,
        availability,
    )


def _project_proposal_relation(value: stored_state.StoredProposal) -> ProjectExportProposalRelation:
    proposal_id = str(value.proposal_id)
    match value.relation:
        case work_models.IndependentProposalRelation():
            return IndependentProposalRelation(proposal_id)
        case work_models.PrerequisiteProposalRelation(work_item_id=item):
            return PrerequisiteProposalRelation(proposal_id, str(item))
        case work_models.FollowUpProposalRelation(work_item_id=item, dependency=dependency):
            return FollowUpProposalRelation(
                proposal_id, str(item), None if isinstance(dependency, str) else dependency.checkpoint_id
            )
        case work_models.DuplicateProposalRelation(work_item_id=item):
            return DuplicateProposalRelation(proposal_id, str(item))
        case work_models.ContradictionProposalRelation(work_item_id=item):
            return ContradictionProposalRelation(proposal_id, str(item))
        case work_models.ClarificationProposalRelation():
            return ClarificationProposalRelation(proposal_id)
        case work_models.PlannedReplacementProposalRelation(work_item_id=item, replacement_cost=cost):
            return PlannedReplacementProposalRelation(proposal_id, str(item), cost)
        case _ as unreachable:
            assert_never(unreachable)


def _project_item_artifact_links(state: ProjectExportState) -> tuple[ProjectExportItemArtifactLinkV11, ...]:
    attempts = {str(value.attempt_id): value for value in state.lifecycle.attempts}
    item_ids = {str(value.item_id) for value in state.lifecycle.work_items}
    references = {value.artifact_ref_id: value for value in state.artifact_references}
    links: list[tuple[str, int, work_models.ArtifactKind]] = []
    for attempt in state.lifecycle.attempts:
        links.append((str(attempt.item_id), int(attempt.brief_artifact_ref_id), work_models.ArtifactKind.BRIEF))
        if attempt.result_artifact_ref_id is not None:
            links.append((str(attempt.item_id), int(attempt.result_artifact_ref_id), work_models.ArtifactKind.RESULT))
    for transition in state.transition_receipts:
        if transition.artifact_ref_id is None:
            continue
        subject = str(transition.subject_id)
        item_id = str(attempts[subject].item_id) if subject in attempts else subject if subject in item_ids else None
        if item_id is not None:
            links.append((item_id, int(transition.artifact_ref_id), references[transition.artifact_ref_id].kind))

    positions: dict[tuple[str, work_models.ArtifactKind], int] = {}
    unique: list[ProjectExportItemArtifactLinkV11] = []
    for item_id, artifact_ref_id, role in dict.fromkeys(links):
        key = item_id, role
        position = positions.get(key, 0)
        unique.append(ProjectExportItemArtifactLinkV11(item_id, artifact_ref_id, role, position))
        positions[key] = position + 1
    return tuple(unique)


def _project_amendment(value: stored_state.StoredAttemptAmendment) -> ProjectExportAmendment:
    amendment = value.amendment
    base = amendment.review_base
    match value.end:
        case None:
            end = None
        case stored_state.MigratedAmendmentEnd():
            end = ProjectExportMigratedAmendmentEnd()
        case stored_state.SupersededAmendment(history_id=history_id, human_decision=words):
            end = ProjectExportSupersededAmendment(int(history_id), words)
    return ProjectExportAmendment(
        int(value.history_id),
        str(value.attempt_id),
        value.prior_attempt_revision,
        value.recorded_at.isoformat(),
        amendment.amendment_class,
        amendment.change,
        amendment.reason,
        amendment.human_decision,
        int(amendment.brief_artifact_ref_id),
        None if amendment.cleared_candidate is None else str(amendment.cleared_candidate),
        None if amendment.cleared_snapshot_artifact_ref_id is None else int(amendment.cleared_snapshot_artifact_ref_id),
        None
        if base is None
        else ProjectExportReviewBase(
            str(base.candidate), int(base.snapshot_artifact_ref_id), int(base.ready_review_artifact_ref_id)
        ),
        end,
    )


def project_export_from_state(
    state: ProjectExportState,
    artifact_references: tuple[ProjectExportArtifactReferenceV13, ...],
    artifact_contents: tuple[ProjectExportArtifactContent, ...],
    checkpoint_packages: tuple[ProjectExportCheckpointPackageV3, ...],
    completion_packages: tuple[ProjectExportCompletionReviewPackage, ...],
) -> ProjectExportV13:
    """Project one already-loaded export selection without outer effects."""

    pending_proposals = tuple(value for value in state.proposals.proposals if value.disposition is None)
    proposal_ids = frozenset(value.proposal_id for value in pending_proposals)
    proposal_evidence_groups: dict[ProposalId, list[str]] = {proposal_id: [] for proposal_id in proposal_ids}
    for evidence in state.proposals.evidence:
        if evidence.proposal_id in proposal_evidence_groups:
            proposal_evidence_groups[evidence.proposal_id].append(evidence.selector)
    proposal_evidence = {proposal_id: tuple(evidence) for proposal_id, evidence in proposal_evidence_groups.items()}
    proposal_freshness_groups: dict[ProposalId, list[str]] = {proposal_id: [] for proposal_id in proposal_ids}
    for freshness in state.proposals.freshness:
        if freshness.proposal_id in proposal_freshness_groups:
            proposal_freshness_groups[freshness.proposal_id].append(freshness.assumption)
    proposal_freshness = {
        proposal_id: tuple(assumptions) for proposal_id, assumptions in proposal_freshness_groups.items()
    }
    return ProjectExportV13(
        "pinboard-project-export/v13",
        "sqlite-v23",
        state.lifecycle.project.revision,
        ProjectExportProjectV13(
            state.lifecycle.project.application,
            23,
            state.lifecycle.project.created_at.isoformat(),
            state.lifecycle.project.updated_at.isoformat(),
        ),
        tuple(
            ProjectExportWorkItem(
                str(value.item_id),
                value.state,
                value.timing,
                value.source,
                value.outcome_evidence,
                value.next_action,
                value.notes,
                value.subject_revision,
                value.recorded_at.isoformat(),
                value.updated_at.isoformat(),
                value.queue_position,
            )
            for value in state.lifecycle.work_items
        ),
        tuple(
            ProjectExportUnblocker(str(value.item_id), unblockers.unblocker_payload(value.unblocker))
            for value in state.lifecycle.unblockers
        ),
        tuple(
            ProjectExportReleasedHold(
                int(value.history_id),
                str(value.item_id),
                value.previous_state,
                value.previous_subject_revision,
                unblockers.ItemsToFinishPayload(value.unblocker.items),
            )
            for value in state.lifecycle.released_holds
        ),
        tuple(
            ProjectExportDefinitionRevision(
                str(value.item_id),
                value.revision,
                value.digest,
                query_models.project_definition(value.definition),
                value.reason,
                str(value.source_task_id),
                value.before_digest,
                value.after_digest,
                value.accepted_project_revision,
                value.accepted_at.isoformat(),
            )
            for value in state.lifecycle.definition_revisions
        ),
        tuple(
            ProjectExportDependency(str(value.item_id), str(value.dependency_id), value.position, value.checkpoint_id)
            for value in state.lifecycle.dependencies
        ),
        tuple(
            ProjectExportAttempt(
                str(value.attempt_id),
                str(value.item_id),
                value.state,
                value.branch,
                value.base_revision,
                value.provenance,
                int(value.brief_artifact_ref_id),
                None if value.result_artifact_ref_id is None else int(value.result_artifact_ref_id),
                value.candidate_revision,
                None if value.candidate_recorded_at is None else value.candidate_recorded_at.isoformat(),
                value.accepted_scope_revision,
                value.accepted_scope_digest,
                value.subject_revision,
                value.recorded_at.isoformat(),
                value.updated_at.isoformat(),
            )
            for value in state.lifecycle.attempts
        ),
        tuple(_project_amendment(value) for value in state.lifecycle.amendments),
        tuple(
            ProjectExportBriefDerivation(
                int(value.brief_artifact_ref_id),
                int(value.parent_brief_artifact_ref_id),
                str(value.attempt_id),
                int(value.history_id),
            )
            for value in state.lifecycle.brief_derivations
        ),
        tuple(
            ProjectExportBriefReviewBinding(
                int(value.brief_artifact_ref_id),
                str(value.attempt_id),
                int(value.review_artifact_ref_id),
                int(value.reviewed_brief_artifact_ref_id),
                value.binding_kind,
            )
            for value in state.lifecycle.brief_review_bindings
        ),
        tuple(
            ProjectExportProposal(
                str(value.proposal_id),
                value.created_at.isoformat(),
                value.recorded_at.isoformat(),
                str(value.source_task_id),
                value.user_label,
                value.trigger,
                value.why_it_matters,
                value.effect,
                value.unlock,
                value.urgency_evidence,
                value.subject_revision,
                proposal_evidence[value.proposal_id],
                proposal_freshness[value.proposal_id],
            )
            for value in pending_proposals
        ),
        tuple(_project_proposal_relation(value) for value in pending_proposals),
        tuple(
            ProjectExportPlannedReplacement(
                str(value.affected_item_id),
                value.relation_revision,
                str(value.replacement_item_id),
                value.replacement_cost,
                value.status,
                str(value.recorded_by),
                value.recorded_at.isoformat(),
                value.accepted_project_revision,
            )
            for value in state.replacements.planned_replacements
        ),
        tuple(
            ProjectExportReplacementDisposition(
                str(value.affected_item_id),
                value.relation_revision,
                value.rationale,
                value.accepted_cost,
                str(value.recorded_by),
                value.recorded_at.isoformat(),
                value.accepted_project_revision,
            )
            for value in state.replacements.dispositions
        ),
        tuple(
            ProjectExportTransition(
                int(value.history_id),
                value.project_revision,
                str(value.action_id),
                value.action_kind.value,
                str(value.subject_id),
                None if value.artifact_ref_id is None else int(value.artifact_ref_id),
                value.authorization,
                None if value.actor_task_id is None else str(value.actor_task_id),
                None if value.actor_host_id is None else str(value.actor_host_id),
                value.input_schema,
                msgspec.Raw(bytes(value.input_payload)),
                value.outcome_schema,
                msgspec.Raw(bytes(value.outcome_payload)),
                value.committed_at.isoformat(),
            )
            for value in state.transition_receipts
        ),
        _project_item_artifact_links(state),
        artifact_references,
        artifact_contents,
        checkpoint_packages,
        completion_packages,
        tuple(initiative_records.initiative_record(value) for value in state.initiatives),
        tuple(initiative_records.off_roadmap_episode_record(value) for value in state.off_roadmap_episodes),
        state.queue_revision,
        state.design_notes,
    )


# The frozen v9 and v10 manifests bind these model names and their component schemas.
class ArtifactKind(Enum):
    REQUIREMENTS = "requirements"
    BRIEF = "brief"
    RESULT = "result"
    EVIDENCE = "evidence"


class ProjectExportProject(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    application: Literal["pinboard"]
    schema_version: Literal[19]
    created_at: str
    updated_at: str


class ProjectExportItemArtifactLink(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    artifact_ref_id: int
    role: ArtifactKind
    position: int


class ProjectExportArtifactReference(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: int
    logical_name: str
    revision: int
    kind: ArtifactKind
    selector: str
    filename: str
    media_type: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int
    created_at: str
    owners: tuple[artifact_identity.Ownership, ...]


class ProjectExport(
    _ProjectExport[
        Literal["pinboard-project-export/v9"],
        Literal["sqlite-v19"],
        ProjectExportProject,
        ProjectExportItemArtifactLink,
        ProjectExportArtifactReference,
    ],
    frozen=True,
):
    schema: Literal["pinboard-project-export/v9"]


class ProjectExportV10(
    _ProjectExport[
        Literal["pinboard-project-export/v10"],
        Literal["sqlite-v20"],
        ProjectExportProjectV20,
        ProjectExportItemArtifactLink,
        ProjectExportArtifactReference,
    ],
    frozen=True,
):
    queue_revision: Annotated[int, msgspec.Meta(ge=0)]
