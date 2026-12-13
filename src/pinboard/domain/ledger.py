from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, LeaseId, ProposalId, WorkItemId


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    revision: str
    items: tuple[work_models.WorkItem, ...]
    dropped_item_ids: frozenset[WorkItemId] = field(kw_only=True)
    dependency_facts: tuple[work_models.DefinitionDependencies, ...] = field(kw_only=True)
    accepted_checkpoints: frozenset[work_models.CheckpointDependency] = field(kw_only=True)
    attempts: tuple[work_models.AttemptRecord, ...] = ()
    artifacts: tuple[work_models.ArtifactRecord, ...] = ()
    proposals: tuple[work_models.ProposalRecord, ...] = ()
    subject_revisions: tuple[work_models.SubjectRevision, ...] = ()
    attempt_authorities: tuple[work_models.AttemptAuthority, ...] = ()
    command_attempt_authorities: tuple[work_models.CommandAttemptAuthority, ...] = ()
    preparation_authorities: tuple[work_models.PreparationAuthority, ...] = ()
    command_preparation_authorities: tuple[work_models.PreparationCommandAuthority, ...] = ()
    history_items: tuple[WorkItemId, ...] = ()
    definitions: tuple[work_models.DefinitionAnchor, ...] = ()
    host_epoch: int = 0
    checkpoint_history_ids: tuple[HistoryId, ...] = ()
    planned_replacements: tuple[work_models.PlannedReplacement, ...] = ()
    replacement_dispositions: tuple[work_models.ReplacementDisposition, ...] = ()
    brief_derivations: tuple[work_models.BriefDerivation, ...] = ()
    brief_review_bindings: tuple[work_models.BriefReviewBinding, ...] = ()

    @property
    def unsatisfied_dependency_ids(self) -> frozenset[WorkItemId]:
        return self.dropped_item_ids | frozenset(item.work_item_id for item in self.items)

    def unsatisfied_dependencies(
        self, dependencies: tuple[work_models.Dependency, ...]
    ) -> tuple[work_models.Dependency, ...]:
        unsatisfied_items = self.unsatisfied_dependency_ids
        return tuple(
            dependency
            for dependency in dependencies
            if not work_models.dependency_satisfied(
                dependency, work_models.dependency_item(dependency) not in unsatisfied_items, self.accepted_checkpoints
            )
        )

    def dependency_fate(self, dependency: work_models.Dependency) -> work_models.DependencyFate:
        """Classify one dependency from this snapshot: live items are unfinished, dropped items were cancelled."""

        prerequisite = work_models.dependency_item(dependency)
        if prerequisite in self.dropped_item_ids:
            outcome = work_models.PrerequisiteOutcome.CANCELLED
        elif any(item.work_item_id == prerequisite for item in self.items):
            outcome = work_models.PrerequisiteOutcome.LIVE
        else:
            outcome = work_models.PrerequisiteOutcome.FINISHED
        return work_models.dependency_fate(dependency, outcome, self.accepted_checkpoints)

    def work_items_by_id(self) -> Mapping[WorkItemId, work_models.WorkItem]:
        return MappingProxyType({item.work_item_id: item for item in self.items})

    def work_item(self, work_item_id: WorkItemId) -> work_models.WorkItem | None:
        return next((item for item in self.items if item.work_item_id == work_item_id), None)

    def work_item_for_attempt(self, attempt_id: AttemptId) -> work_models.WorkItem | None:
        return next((item for item in self.items if item.attempt == attempt_id), None)

    def definition(self, work_item_id: WorkItemId) -> work_models.DefinitionAnchor | None:
        return next((definition for definition in self.definitions if definition.work_item_id == work_item_id), None)

    def recorded_dependencies(self, work_item_id: WorkItemId) -> tuple[work_models.Dependency, ...] | None:
        return next((value.dependencies for value in self.dependency_facts if value.work_item_id == work_item_id), None)

    def attempts_by_id(self) -> Mapping[AttemptId, work_models.AttemptRecord]:
        return MappingProxyType({attempt.attempt: attempt for attempt in self.attempts})

    def attempt(self, attempt_id: AttemptId) -> work_models.AttemptRecord | None:
        return next((attempt for attempt in self.attempts if attempt.attempt == attempt_id), None)

    def proposal(self, proposal_id: ProposalId) -> work_models.ProposalRecord | None:
        return next((proposal for proposal in self.proposals if proposal.proposal == proposal_id), None)

    def subject_revision(self, subject: WorkItemId | AttemptId | ProposalId) -> str | None:
        return next((value.revision for value in self.subject_revisions if value.subject == subject), None)

    def authority_for(
        self, attempt: AttemptId, lease_id: LeaseId | None, generation: int
    ) -> work_models.AttemptAuthority | None:
        return next(
            (
                authority
                for authority in self.attempt_authorities
                if authority.attempt == attempt
                and authority.lease_id == lease_id
                and authority.generation == generation
            ),
            None,
        )

    def command_attempt_authority(self, attempt_id: AttemptId) -> work_models.CommandAttemptAuthority | None:
        return next((value for value in self.command_attempt_authorities if value.attempt == attempt_id), None)

    def command_preparation_authority(self, work_item_id: WorkItemId) -> work_models.PreparationCommandAuthority | None:
        return next(
            (value for value in self.command_preparation_authorities if value.work_item_id == work_item_id), None
        )

    def preparation_for(
        self, work_item_id: WorkItemId, lease_id: LeaseId | None, generation: int
    ) -> work_models.PreparationAuthority | None:
        return next(
            (
                authority
                for authority in self.preparation_authorities
                if authority.work_item_id == work_item_id
                and authority.lease_id == lease_id
                and authority.generation == generation
            ),
            None,
        )

    def current_replacement(self, work_item_id: WorkItemId) -> work_models.PlannedReplacement | None:
        matching_relations: tuple[work_models.PlannedReplacement, ...] = tuple(
            relation for relation in self.planned_replacements if relation.affected_item == work_item_id
        )
        latest = max(matching_relations, key=work_models.planned_replacement_revision, default=None)
        if latest is None or latest.status != work_models.PlannedReplacementStatus.CURRENT:
            return None
        return latest

    def replacement_disposition(
        self, work_item_id: WorkItemId, relation_revision: int
    ) -> work_models.ReplacementDisposition | None:
        return next(
            (
                disposition
                for disposition in self.replacement_dispositions
                if disposition.affected_item == work_item_id and disposition.relation_revision == relation_revision
            ),
            None,
        )

    def unresolved_replacement(self, work_item_id: WorkItemId) -> work_models.PlannedReplacement | None:
        relation = self.current_replacement(work_item_id)
        if relation is None:
            return None
        disposition = self.replacement_disposition(work_item_id, relation.relation_revision)
        if not work_models.replacement_withholds_resume(
            relation.status, relation.replacement_cost, None if disposition is None else disposition.accepted_cost
        ):
            return None
        return relation

    def resume_available(self, item: work_models.WorkItem) -> bool:
        """Whether resume of this held item would be offered, by the one shared predicate."""

        return work_models.resume_available(
            self.unsatisfied_dependencies(item.depends_on), self.unresolved_replacement(item.work_item_id) is None
        )

    def releasable_unstarted_hold(self, item: work_models.WorkItem) -> work_models.WaitingForItemsToFinish | None:
        """Return the unstarted items hold that has nothing left to wait for, or None."""

        if (
            item.state in {work_models.WorkState.PAUSED, work_models.WorkState.BLOCKED}
            and item.attempt is None
            and isinstance(item.unblocker, work_models.WaitingForItemsToFinish)
            and self.resume_available(item)
        ):
            return item.unblocker
        return None

    def brief_derivation(self, brief_artifact_ref_id: ArtifactRefId) -> work_models.BriefDerivation | None:
        return next(
            (value for value in self.brief_derivations if value.brief_artifact_ref_id == brief_artifact_ref_id),
            None,
        )

    def brief_derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]:
        """Return brief_artifact_ref_id followed by its refresh-base ancestors, newest first."""
        parents = {value.brief_artifact_ref_id: value.parent_brief_artifact_ref_id for value in self.brief_derivations}
        chain: list[ArtifactRefId] = []
        seen: set[ArtifactRefId] = set()
        current: ArtifactRefId | None = brief_artifact_ref_id
        while current is not None and current not in seen:
            seen.add(current)
            chain.append(current)
            current = parents.get(current)
        return tuple(chain)

    def brief_review_binding(self, brief_artifact_ref_id: ArtifactRefId) -> work_models.BriefReviewBinding | None:
        return next(
            (value for value in self.brief_review_bindings if value.brief_artifact_ref_id == brief_artifact_ref_id),
            None,
        )

    def attempt_brief_review_ready(self, attempt: work_models.AttemptRecord) -> bool:
        """Whether this attempt satisfies its current brief's cross-boundary brief-review requirement."""
        if not attempt.requires_brief_review:
            return True
        if attempt.brief_artifact_ref_id is None:
            return False
        return self.brief_review_binding(attempt.brief_artifact_ref_id) is not None
