"""Select the recorded human decisions that qualify an exact landing review."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

import msgspec

from pinboard.application import decision_batches, pause_decisions_compatibility, stored_state
from pinboard.domain import work_models
from pinboard.domain.history import RecordText
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, WorkItemId


class LandingApproval(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: decision_batches.PositiveInt
    brief_artifact_ref_id: decision_batches.PositiveInt
    amendment_class: work_models.AmendmentClass
    change: RecordText
    human_decision: RecordText


class DecisionBatchView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen decision projection for sealed landing evidence.

    Keep the released schema name and fields. The linked pause receipt owns any v2 provenance.
    """

    pause_history_id: decision_batches.PositiveInt
    paused_at: datetime
    actor_task_id: str | None
    actor_host_id: str | None
    reason: RecordText
    decisions: tuple[pause_decisions_compatibility.PauseDecision, ...]
    resolution: decision_batches.ResolutionView | None


class LandingDecisionBasis(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    resolutions: tuple[DecisionBatchView, ...]
    approvals: tuple[LandingApproval, ...]


type BoundResolution = tuple[stored_state.StoredTransitionReceipt, decision_batches.ResolvedDecisionsReceipt]


def select_bound_resolutions(
    receipts: Iterable[stored_state.StoredTransitionReceipt], brief_ref_ids: Collection[ArtifactRefId]
) -> tuple[BoundResolution, ...]:
    selected: list[BoundResolution] = []
    for receipt in receipts:
        bound = decision_batches.read_bound_resume(receipt)
        if bound.brief_artifact_ref_id in brief_ref_ids and bound.pause_resolution is not None:
            selected.append((receipt, bound.pause_resolution))
    return tuple(selected)


def decision_basis(
    attempt_id: AttemptId,
    item_id: WorkItemId,
    resumes: tuple[BoundResolution, ...],
    pauses: Mapping[HistoryId, stored_state.StoredTransitionReceipt],
    approvals: Iterable[stored_state.StoredAttemptAmendment],
) -> LandingDecisionBasis:
    batches: list[DecisionBatchView] = []
    for resume, resolution in resumes:
        pause_id = HistoryId(resolution.pause_history_id)
        pause = pauses[pause_id]
        if pause.subject_id == attempt_id:
            batch = decision_batches.project_batch_with_resolution(
                stored_state.DecisionBatchReference(attempt_id, pause_id, resume.history_id),
                pause,
                resume,
                item_id,
                resolution,
            )
            batches.append(
                DecisionBatchView(
                    batch.pause_history_id,
                    batch.paused_at,
                    batch.actor_task_id,
                    batch.actor_host_id,
                    batch.reason,
                    tuple(
                        pause_decisions_compatibility.PauseDecision(
                            decision.decision_id,
                            decision.question,
                            decision.options,
                            decision.recommendation,
                            decision.unblocks,
                            decision.deferral_cost,
                        )
                        for decision in batch.decisions
                    ),
                    batch.resolution,
                )
            )
    return LandingDecisionBasis(
        tuple(batches),
        tuple(
            LandingApproval(
                int(approval.history_id),
                int(approval.amendment.brief_artifact_ref_id),
                approval.amendment.amendment_class,
                approval.amendment.change,
                approval.amendment.human_decision,
            )
            for approval in approvals
        ),
    )


@dataclass(frozen=True, slots=True)
class HistoricalLandingDecisions:
    receipts_by_id: Mapping[HistoryId, stored_state.StoredTransitionReceipt]
    resumes_by_item: Mapping[WorkItemId, list[stored_state.StoredTransitionReceipt]]
    approvals_by_attempt: Mapping[AttemptId, list[stored_state.StoredAttemptAmendment]]
    parent_by_brief: Mapping[ArtifactRefId, ArtifactRefId]
    brief_accepted_revisions: Mapping[ArtifactRefId, int]

    def _derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]:
        chain: list[ArtifactRefId] = []
        seen: set[ArtifactRefId] = set()
        current: ArtifactRefId | None = brief_artifact_ref_id
        while current is not None and current not in seen:
            seen.add(current)
            chain.append(current)
            current = self.parent_by_brief.get(current)
        return tuple(chain)

    def at_completion(
        self,
        attempt: stored_state.StoredAttempt,
        brief: stored_state.ArtifactReference,
        completion: stored_state.StoredTransitionReceipt,
        *,
        traverse_refresh_base_chain: bool,
    ) -> LandingDecisionBasis:
        if traverse_refresh_base_chain:
            chain = self._derivation_chain(brief.artifact_ref_id)
            root_accepted_revision = self.brief_accepted_revisions.get(chain[-1], brief.accepted_revision)
            brief_ref_ids = frozenset(chain)
        else:
            root_accepted_revision = brief.accepted_revision
            brief_ref_ids = frozenset((brief.artifact_ref_id,))
        return decision_basis(
            attempt.attempt_id,
            attempt.item_id,
            select_bound_resolutions(
                (
                    resume
                    for resume in self.resumes_by_item.get(attempt.item_id, [])
                    if root_accepted_revision < resume.project_revision < completion.project_revision
                ),
                brief_ref_ids,
            ),
            self.receipts_by_id,
            (
                approval
                for approval in self.approvals_by_attempt.get(attempt.attempt_id, [])
                if self.receipts_by_id[approval.history_id].project_revision < completion.project_revision
                and (
                    approval.end is None
                    or (
                        isinstance(approval.end, stored_state.SupersededAmendment)
                        and self.receipts_by_id[approval.end.history_id].project_revision >= completion.project_revision
                    )
                )
            ),
        )


def index_historical_decisions(
    receipts: tuple[stored_state.StoredTransitionReceipt, ...],
    amendments: tuple[stored_state.StoredAttemptAmendment, ...],
    brief_derivations: tuple[work_models.BriefDerivation, ...],
    artifact_references: tuple[stored_state.ArtifactReference, ...],
) -> HistoricalLandingDecisions:
    resumes_by_item: dict[WorkItemId, list[stored_state.StoredTransitionReceipt]] = {}
    for receipt in receipts:
        if receipt.input_schema in {decision_batches.SAME_BRIEF_RESUME_SCHEMA, decision_batches.REVISED_RESUME_SCHEMA}:
            resumes_by_item.setdefault(WorkItemId(receipt.subject_id), []).append(receipt)
    approvals_by_attempt: dict[AttemptId, list[stored_state.StoredAttemptAmendment]] = {}
    for approval in amendments:
        approvals_by_attempt.setdefault(approval.attempt_id, []).append(approval)
    return HistoricalLandingDecisions(
        {receipt.history_id: receipt for receipt in receipts},
        resumes_by_item,
        approvals_by_attempt,
        {value.brief_artifact_ref_id: value.parent_brief_artifact_ref_id for value in brief_derivations},
        {
            value.artifact_ref_id: value.accepted_revision
            for value in artifact_references
            if value.kind == work_models.ArtifactKind.BRIEF
        },
    )
