"""Compose the public SQLite store's read operations and write entry points.

Read methods own only their read connection. Write methods delegate to the
SQLite persistence owner, which owns transaction lifetime and effects. This
module never obtains time or invokes callbacks.
"""

import sqlite3
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import assert_never, override

import msgspec

from pinboard.adapters.artifact_repository import SnapshotArtifactReader
from pinboard.adapters.files.errors import ArtifactError
from pinboard.adapters.sqlite import cancellation, continued_completion, design_notes, overview, pr_review, review_base
from pinboard.adapters.sqlite import consolidation as consolidation_storage
from pinboard.adapters.sqlite import diff_shape as diff_shape_storage
from pinboard.adapters.sqlite import hotspot_map as hotspot_map_storage
from pinboard.adapters.sqlite import initiatives as initiative_storage
from pinboard.adapters.sqlite import obligation_coverage as obligation_storage
from pinboard.adapters.sqlite import planning as planning_storage
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import (
    read_amendment_facts,
    read_attempt_amendments,
)
from pinboard.adapters.sqlite.artifact_blobs import (
    ArtifactIdentity,
    read_available_digests,
    read_available_sibling_digests,
    read_blob,
    read_selected_blob_results,
    read_verified_contents,
)
from pinboard.adapters.sqlite.artifacts import (
    decode_reference_rows,
    read_artifact_reference,
    read_artifact_reference_by_id,
    read_artifact_references_by_ids,
    read_brief_artifact_reference,
    read_evidence_reference,
    read_latest_artifact_reference,
    read_latest_evidence_reference,
    read_owned_reference,
)
from pinboard.adapters.sqlite.authority import (
    read_attempt_authority_status,
    read_attempt_authority_statuses,
    read_preparation_authority_status,
    read_preparation_authority_statuses,
)
from pinboard.adapters.sqlite.brief_lineage import (
    has_review_ancestor,
    read_brief_derivation_chain,
    read_brief_derivations_for_attempts,
    read_brief_review_binding,
    read_brief_review_bindings_for_attempts,
    upsert_brief_review_binding,
)
from pinboard.adapters.sqlite.database import (
    decode_row,
    open_database,
    read_operation,
    select_by_ids,
)
from pinboard.adapters.sqlite.decision_batches import read_decision_batches, read_landing_decisions
from pinboard.adapters.sqlite.decision_reads import (
    SelectedBriefReader,
    pending_checkpoint_rebinds,
    read_current_snapshot,
    read_selected_decision_facts,
)
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.generated_view_facts import read_all_generated_view_facts, read_generated_view_facts
from pinboard.adapters.sqlite.lifecycle import (
    NonterminalAttemptContextSelection,
    OpenAttemptRow,
    TerminalAttemptContextSelection,
    read_attempt_context,
    read_branch_owners,
    read_brief_definitions,
    read_definition_histories,
    read_item_status,
    read_item_unblockers,
    read_latest_checkpoint_acceptance,
    read_parallel_preview_lifecycle,
    read_receipts_at_revisions,
    reject_damaged_pause_receipt,
)
from pinboard.adapters.sqlite.lifecycle import (
    read_item_definition as select_item_definition,
)
from pinboard.adapters.sqlite.lifecycle import (
    read_item_definition_history as select_item_definition_history,
)
from pinboard.adapters.sqlite.models import (
    AttemptIdRow,
    CandidateSnapshotAttemptRow,
    HistoryIdRow,
    ItemIdRow,
    ItemStateRevisionRow,
    OpenMode,
    ProjectRevisionRow,
    StateCountRow,
)
from pinboard.adapters.sqlite.persistence import SQLiteWorkTransaction
from pinboard.adapters.sqlite.persistence import accept_artifact_reference as persist_artifact_reference
from pinboard.adapters.sqlite.proposals import (
    read_proposals_by_ids,
)
from pinboard.adapters.sqlite.replacements import read_current_replacements
from pinboard.adapters.sqlite.view_artifacts import BoardEvidenceReader
from pinboard.adapters.sqlite.view_artifacts import read_generated_view_snapshot as select_generated_view_snapshot
from pinboard.application import (
    amendments,
    artifact_identity,
    base_advances,
    cancellation_models,
    candidate_snapshots,
    consolidation_models,
    hotspot_map,
    initiative_records,
    landing_decisions,
    obligation_coverage,
    planning,
    ports,
    queries,
    query_models,
    roadmap,
    stored_state,
    work_briefs,
)
from pinboard.application.artifacts import (
    ArtifactPayloadFailure,
    ArtifactRef,
    VerifiedArtifactContents,
)
from pinboard.application.candidate_identity import WORKING_TREE_CANDIDATE_PREFIX
from pinboard.application.ports import ArtifactReferenceAcceptance, StaleWriteCode
from pinboard.application.project_export import ProjectExportState
from pinboard.domain import consolidation, decision_models, history, work_models
from pinboard.domain import initiatives as initiative_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    CheckpointId,
    HistoryId,
    LeaseId,
    ProposalId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot


class _ItemUpdatedAtRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    updated_at: datetime


class _IntegrationAttemptRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: AttemptId
    candidate_revision: str | None


def _read_overview_proposals(
    connection: sqlite3.Connection, snapshot: LedgerSnapshot
) -> tuple[stored_state.StoredProposal, ...]:
    proposal_ids = tuple(
        dict.fromkeys(
            ProposalId(item_id)
            for item in snapshot.items
            for item_id in (item.work_item_id, *(work_models.dependency_item(value) for value in item.depends_on))
        )
    )
    selected = read_proposals_by_ids(connection, proposal_ids)
    return tuple(proposal for proposal_id in proposal_ids if (proposal := selected.get(proposal_id)) is not None)


def _read_live_portfolio_facts(
    connection: sqlite3.Connection, snapshot: LedgerSnapshot
) -> query_models.LivePortfolioFacts:
    """Add live items' stored change times and preparation authority statuses to one live snapshot."""

    item_times = tuple(
        decode_row(row, _ItemUpdatedAtRow)
        for row in connection.execute(
            "SELECT item_id, updated_at FROM work_items WHERE queue_position IS NOT NULL ORDER BY queue_position"
        ).fetchall()
    )
    preparations = read_preparation_authority_statuses(connection, tuple(item.work_item_id for item in snapshot.items))
    return query_models.LivePortfolioFacts(
        snapshot,
        _read_overview_proposals(connection, snapshot),
        tuple(
            preparation for item in snapshot.items if (preparation := preparations.get(item.work_item_id)) is not None
        ),
        tuple((row.item_id, row.updated_at) for row in item_times),
    )


def _read_live_board_records(
    connection: sqlite3.Connection, now: datetime, read_brief_payloads: SelectedBriefReader
) -> query_models.LiveBoardRecords:
    snapshot = read_current_snapshot(
        connection,
        now,
        read_brief_payloads,
        include_proposals=False,
        include_action_authorities=False,
        include_pause_reasons=False,
    )
    return query_models.LiveBoardRecords(
        _read_live_portfolio_facts(connection, snapshot),
        _read_board_records(connection, snapshot),
        roadmap.project(initiative_storage.read_roadmap(connection, now)),
    )


def _read_board_records(connection: sqlite3.Connection, snapshot: LedgerSnapshot) -> query_models.BoardRecords:
    """Select the open attempts' and live items' board records with set queries over existing keys and indexes.

    Open attempts come from the live-attempt partial index; their current brief references, latest receipts,
    checkpoint acceptances and review-state snapshot references are each one batched keyed read. Definition
    histories are read by primary key for the live items only.
    """

    attempts: list[tuple[OpenAttemptRow, query_models.NonterminalAttemptState]] = []
    for row in connection.execute(
        """
        SELECT attempt_id, item_id, state, branch, base_revision, accepted_scope_revision,
               accepted_scope_digest, candidate_revision, candidate_recorded_at, brief_artifact_ref_id,
               subject_revision
        FROM attempts INDEXED BY one_live_attempt_per_item
        WHERE state != 'done'
        ORDER BY item_id
        """
    ).fetchall():
        attempt = decode_row(row, OpenAttemptRow)
        open_state = queries.open_attempt_state(attempt.state)
        if open_state is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "The live-attempt index selected a finished attempt.")
        attempts.append((attempt, open_state))
    attempt_ids = tuple(attempt.attempt_id for attempt, _state in attempts)
    batches = read_decision_batches(connection, attempt_ids)
    briefs = read_artifact_references_by_ids(
        connection, tuple(attempt.brief_artifact_ref_id for attempt, _ in attempts)
    )
    attempt_amendments = read_attempt_amendments(connection, attempt_ids, current_only=False)
    recorded_amendments = {value.history_id: value for values in attempt_amendments.values() for value in values}
    receipts = read_receipts_at_revisions(
        connection,
        (
            *(attempt.subject_revision for attempt, _state in attempts),
            *(value.prior_attempt_revision for value in recorded_amendments.values()),
        ),
    )
    acceptances = sqlite_state.read_checkpoint_receipts(connection, attempt_ids)
    snapshot_keys = {
        attempt.attempt_id: candidate_snapshots.candidate_snapshot_artifact_key(
            str(attempt.attempt_id), attempt.candidate_revision, attempt.candidate_recorded_at.isoformat()
        )
        for attempt, open_state in attempts
        if open_state == work_models.AttemptState.REVIEW
        and attempt.candidate_revision is not None
        and attempt.candidate_recorded_at is not None
    }
    snapshots: dict[str, stored_state.ArtifactReference] = {}
    for reference in decode_reference_rows(
        connection,
        select_by_ids(
            connection,
            """SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                      relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
               FROM artifact_refs WHERE kind = 'evidence' AND artifact_key IN ({ids})""",
            snapshot_keys.values(),
        ),
    ):
        if (current := snapshots.get(reference.key)) is None or current.revision < reference.revision:
            snapshots[reference.key] = reference
    records: list[query_models.BoardAttemptRecords] = []
    for attempt, open_state in attempts:
        brief = briefs.get(attempt.brief_artifact_ref_id)
        if brief is None or brief.kind != work_models.ArtifactKind.BRIEF:
            raise StorageError(StorageErrorCode.INVALID_STATE, "An open attempt has no accepted brief reference.")
        snapshot_key = snapshot_keys.get(attempt.attempt_id)
        records.append(
            query_models.BoardAttemptRecords(
                attempt.attempt_id,
                attempt.item_id,
                open_state,
                attempt.branch,
                attempt.base_revision,
                attempt.accepted_scope_revision,
                attempt.accepted_scope_digest,
                attempt.candidate_revision,
                brief,
                amendments.condition_receipt(attempt.subject_revision, receipts, recorded_amendments),
                tuple(reversed(acceptances.get(attempt.attempt_id, ()))),
                None if snapshot_key is None else snapshots.get(snapshot_key),
                batches.get(attempt.attempt_id),
                attempt_amendments.get(attempt.attempt_id, ()),
            )
        )
    histories = read_definition_histories(connection, tuple(item.work_item_id for item in snapshot.items))
    return query_models.BoardRecords(
        tuple(records),
        tuple(query_models.BoardDefinitionHistory(item_id, revisions) for item_id, revisions in histories.items()),
    )


def _read_attempt_inspection_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None:
    selected = read_attempt_context(connection, attempt_id)
    if selected is None:
        return None
    match selected:
        case TerminalAttemptContextSelection():
            return query_models.TerminalAttemptContextFacts(
                selected.project_revision,
                selected.attempt_id,
                selected.item_id,
                selected.item_state,
            )
        case NonterminalAttemptContextSelection():
            if isinstance(selected.pause_reason, query_models.DamagedTransitionReceipt):
                return selected.pause_reason
            reference = read_brief_artifact_reference(connection, selected.brief_artifact_ref_id)
            if reference is None:
                raise StorageError(
                    StorageErrorCode.INVALID_STATE,
                    "The selected nonterminal attempt has no accepted brief reference.",
                )
            replacements, dispositions = read_current_replacements(connection, (selected.item_id,))
            replacement = next(
                (value for value in replacements if value.status == work_models.PlannedReplacementStatus.CURRENT),
                None,
            )
            return query_models.NonterminalAttemptContextFacts(
                selected.project_revision,
                selected.attempt_id,
                selected.subject_revision,
                selected.item_id,
                selected.state,
                selected.branch,
                selected.base_revision,
                selected.accepted_scope_revision,
                selected.accepted_scope_digest,
                selected.candidate_revision,
                selected.brief_artifact_ref_id,
                replace(
                    selected.work_item,
                    current_replacement_revision=None if replacement is None else replacement.relation_revision,
                    replacement_resolved=replacement is None or bool(dispositions),
                ),
                reference,
                selected.pause_reason,
                read_decision_batches(connection, (selected.attempt_id,)).get(selected.attempt_id),
                read_amendment_facts(connection, selected.attempt_id, selected.work_item.work_item_id),
                selected.attempt_id in pending_checkpoint_rebinds(connection, (selected.attempt_id,)),
                brief_review_binding=read_brief_review_binding(connection, selected.brief_artifact_ref_id),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _read_attempt_context_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
) -> query_models.AttemptContextFacts | None:
    """Read one attempt context for decision reads, which reject a damaged pause receipt as invalid state."""

    selected = _read_attempt_inspection_facts(connection, attempt_id)
    if isinstance(selected, query_models.DamagedTransitionReceipt):
        reject_damaged_pause_receipt(selected)
    return selected


def _read_candidate_snapshot_context_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    closing_candidate_revision: str | None,
) -> query_models.CandidateSnapshotContextFacts | None:
    attempt_row = connection.execute(
        """
        SELECT attempt_id, item_id, state, branch, base_revision,
               candidate_revision, candidate_recorded_at
        FROM attempts WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if attempt_row is None:
        return None
    attempt = decode_row(attempt_row, CandidateSnapshotAttemptRow)
    if attempt.candidate_revision is None or attempt.candidate_recorded_at is None:
        return None
    artifact_key = candidate_snapshots.candidate_snapshot_artifact_key(
        str(attempt.attempt_id),
        attempt.candidate_revision if closing_candidate_revision is None else closing_candidate_revision,
        attempt.candidate_recorded_at.isoformat(),
    )
    reference = read_latest_artifact_reference(
        connection,
        work_models.ArtifactKind.EVIDENCE,
        artifact_key,
    )
    if reference is None:
        if closing_candidate_revision is not None or attempt.state is work_models.AttemptState.DONE:
            return None
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            "The protected candidate has no accepted snapshot artifact.",
        )
    history_row = connection.execute(
        """
        SELECT history_id FROM transition_history
        WHERE project_revision = ?
        """,
        (reference.accepted_revision,),
    ).fetchone()
    if history_row is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Candidate snapshot receipt is missing.")
    history_id = decode_row(history_row, HistoryIdRow).history_id
    receipt = sqlite_state.read_history_receipt(connection, history_id)
    if receipt is None or receipt.artifact_ref_id is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Candidate snapshot receipt is incomplete.")
    if receipt.artifact_ref_id != reference.artifact_ref_id:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            "Candidate snapshot receipt names a different artifact reference.",
        )
    return query_models.CandidateSnapshotContextFacts(
        attempt.attempt_id,
        attempt.item_id,
        attempt.state,
        attempt.branch,
        attempt.base_revision,
        attempt.candidate_revision,
        attempt.candidate_recorded_at,
        receipt,
        reference,
    )


def _read_integration_facts(
    connection: sqlite3.Connection,
    item_id: WorkItemId,
) -> query_models.IntegrationFacts | None:
    """Read the keyed and indexed facts an integration check selects its reviewed candidate from.

    Terminal items supply only identity and state. Live items supply current protected or checkpoint evidence.
    """

    project_row = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
    if project_row is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
    item_row = connection.execute(
        "SELECT item_id, state, subject_revision FROM work_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    if item_row is None:
        return None
    item = decode_row(item_row, ItemStateRevisionRow)
    current_attempt = None
    if stored_state.live_work_state(item.state) is not None:
        attempt_row = connection.execute(
            """
            SELECT attempt_id, candidate_revision
            FROM attempts INDEXED BY one_live_attempt_per_item
            WHERE item_id = ? AND state != 'done'
            """,
            (item.item_id,),
        ).fetchone()
        if attempt_row is not None:
            attempt = decode_row(attempt_row, _IntegrationAttemptRow)
            checkpoint = read_latest_checkpoint_acceptance(connection, attempt.attempt_id)
            current_attempt = query_models.IntegrationLiveAttemptFacts(
                attempt.attempt_id,
                attempt.candidate_revision,
                None
                if attempt.candidate_revision is None
                else _read_candidate_snapshot_context_facts(connection, attempt.attempt_id, None),
                None
                if checkpoint is None
                else query_models.IntegrationCheckpointFacts(
                    checkpoint,
                    None
                    if checkpoint.artifact_ref_id is None
                    else read_artifact_reference_by_id(connection, checkpoint.artifact_ref_id),
                ),
            )
    return query_models.IntegrationFacts(
        decode_row(project_row, ProjectRevisionRow).revision,
        item.item_id,
        item.state,
        current_attempt,
    )


class _ProposalContinuationRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: AttemptId
    item_id: WorkItemId
    state: work_models.AttemptState
    branch: str
    brief_artifact_ref_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class SQLiteEvidenceSnapshot:
    """Select exact facts and verified artifact bytes on the caller's one read transaction."""

    connection: sqlite3.Connection
    verified: dict[ArtifactIdentity, bytes]

    def read(self, reference: ArtifactIdentity) -> bytes:
        if (content := self.verified.get(reference)) is not None:
            return content
        content = read_blob(self.connection, reference)
        self.verified[reference] = content
        return content

    def read_artifacts(self, references: tuple[stored_state.ArtifactReference, ...]) -> SnapshotArtifactReader:
        return SnapshotArtifactReader.from_references(
            references, read_selected_blob_results(self.connection, references)
        )

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts:
        return read_selected_decision_facts(self.connection, scope, now)

    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None:
        connection = self.connection
        return read_artifact_reference(connection, kind, key, revision)

    def read_latest_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str
    ) -> stored_state.ArtifactReference | None:
        connection = self.connection
        return read_latest_artifact_reference(connection, kind, key)

    def read_evidence_reference(self, key: str, revision: int) -> stored_state.EvidenceArtifactReference | None:
        connection = self.connection
        return read_evidence_reference(connection, key, revision)

    def read_latest_evidence_reference(self, key: str) -> stored_state.EvidenceArtifactReference | None:
        connection = self.connection
        return read_latest_evidence_reference(connection, key)

    def read_artifact_reference_by_id(self, artifact_ref_id: ArtifactRefId) -> stored_state.ArtifactReference | None:
        connection = self.connection
        return read_artifact_reference_by_id(connection, artifact_ref_id)

    def read_artifact_references_by_ids(
        self, artifact_ref_ids: tuple[ArtifactRefId, ...]
    ) -> Mapping[ArtifactRefId, stored_state.ArtifactReference]:
        connection = self.connection
        return read_artifact_references_by_ids(connection, artifact_ref_ids)

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None:
        connection = self.connection
        return read_attempt_authority_status(connection, attempt_id)

    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> dict[WorkItemId, stored_state.ItemDefinitionRevision]:
        connection = self.connection
        return read_brief_definitions(connection, item_ids)

    def read_item_definition(self, work_item_id: WorkItemId) -> query_models.ItemDefinitionFacts:
        connection = self.connection
        return select_item_definition(connection, work_item_id)

    def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None:
        connection = self.connection
        lifecycle = read_item_status(connection, work_item_id)
        if lifecycle is None:
            return None
        if lifecycle.work_item.state == stored_state.StoredWorkItemState.REVIEW and not lifecycle.attempts:
            pr_review.validate_review_history(connection, (work_item_id,))
        preparation = read_preparation_authority_status(connection, work_item_id)
        proposal_ids = (
            ProposalId(work_item_id),
            *(
                ProposalId(work_models.dependency_item(history.dependency_from_payload(value.target)))
                for value in lifecycle.dependencies
            ),
        )
        selected_proposals = read_proposals_by_ids(connection, proposal_ids)
        replacements, dispositions = read_current_replacements(connection, (work_item_id,))
        return query_models.ItemStatusFacts(
            lifecycle.project_revision,
            lifecycle.work_item,
            lifecycle.definition,
            lifecycle.attempts,
            lifecycle.closure,
            preparation,
            lifecycle.dependencies,
            lifecycle.dependency_outcomes,
            read_decision_batches(connection, (attempt.attempt_id for attempt in lifecycle.attempts)),
            tuple(selected_proposals.values()),
            None if not replacements else replacements[0],
            None if not dispositions else dispositions[0],
            read_item_unblockers(connection, (work_item_id,)).get(work_item_id),
            design_notes.read_latest_metadata(connection, (work_item_id,)).get(work_item_id),
        )

    def read_integration_facts(self, work_item_id: WorkItemId) -> query_models.IntegrationFacts | None:
        connection = self.connection
        return _read_integration_facts(connection, work_item_id)

    def read_branch_owners(self, branch: str) -> query_models.BranchOwnersFacts:
        connection = self.connection
        return read_branch_owners(connection, branch)

    def read_attempt_context(self, attempt_id: AttemptId) -> query_models.AttemptContextFacts | None:
        connection = self.connection
        return _read_attempt_context_facts(connection, attempt_id)

    def read_proposal_continuation_attempts(self) -> tuple[query_models.ProposalContinuationAttempt, ...]:
        rows = tuple(
            decode_row(row, _ProposalContinuationRow)
            for row in self.connection.execute(
                """SELECT attempt_id, item_id, state, branch, brief_artifact_ref_id
                   FROM attempts INDEXED BY one_live_attempt_per_item
                   WHERE state != 'done' AND state IN ('active', 'review') ORDER BY item_id"""
            )
        )
        references = self.read_artifact_references_by_ids(tuple(row.brief_artifact_ref_id for row in rows))
        attempts: list[query_models.ProposalContinuationAttempt] = []
        for row in rows:
            brief = references.get(row.brief_artifact_ref_id)
            if brief is None or brief.kind != work_models.ArtifactKind.BRIEF:
                raise StorageError(StorageErrorCode.INVALID_STATE, "An open attempt has no accepted brief reference.")
            attempts.append(
                query_models.ProposalContinuationAttempt(row.attempt_id, row.item_id, row.state, row.branch, brief)
            )
        return tuple(attempts)

    def read_attempt_inspection_context(
        self, attempt_id: AttemptId
    ) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None:
        connection = self.connection
        return _read_attempt_inspection_facts(connection, attempt_id)

    def read_active_routing(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> tuple[query_models.AttemptAuthorityStatus | None, query_models.ContinuedCompletionSubmission | None]:
        connection = self.connection
        return (
            read_attempt_authority_status(connection, attempt.attempt_id),
            continued_completion.read_continued_completion_submission(connection, attempt),
        )

    def read_candidate_snapshot_context(
        self, attempt_id: AttemptId
    ) -> query_models.CandidateSnapshotContextFacts | None:
        connection = self.connection
        return _read_candidate_snapshot_context_facts(connection, attempt_id, None)

    def read_historical_candidate_submission(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.HistoricalCandidateSnapshotFacts | None:
        connection = self.connection
        item_id = diff_shape_storage.read_attempt_item_id(connection, attempt_id)
        if item_id is None:
            return None
        submission = diff_shape_storage.read_historical_submission(connection, attempt_id, item_id, history_id)
        if submission is None or str(submission.receipt.subject_id) != str(attempt_id):
            return None
        return submission

    def read_bound_base_commit(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.GitCommitId | None:
        connection = self.connection
        return review_base.read_bound_base_commit(connection, attempt_id, brief_ref_id, base_revision, snapshot_ref_id)

    def read_early_continuation(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.ObservedEarlyContinuation | None:
        connection = self.connection
        return review_base.read_early_continuation(connection, attempt_id, brief_ref_id, base_revision, snapshot_ref_id)

    def read_returned_candidate_context(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.ReturnedCandidateContextFacts | None:
        """Read only the named attempt identity, exact return and its selected original submission."""
        connection = self.connection
        item_id = diff_shape_storage.read_attempt_item_id(connection, attempt_id)
        if item_id is None:
            return None
        receipt = sqlite_state.read_history_receipt(connection, history_id)
        if receipt is None:
            return None
        snapshot = diff_shape_storage.read_returned_candidate_snapshot(connection, attempt_id, item_id, receipt)
        return query_models.ReturnedCandidateContextFacts(receipt, snapshot)

    def read_correction_return_count(self, attempt_id: AttemptId) -> int:
        connection = self.connection
        return diff_shape_storage.count_correction_returns(connection, attempt_id)

    def read_diff_shape_context(
        self, attempt_id: AttemptId, correction_history_id: HistoryId
    ) -> ports.DiffShapeContextFacts | None:
        connection = self.connection
        return diff_shape_storage.read_diff_shape_context_facts(connection, attempt_id, correction_history_id)

    def read_proposed_correction_return(self, attempt_id: AttemptId) -> ports.ProposedCorrectionReturnFacts | None:
        connection = self.connection
        return diff_shape_storage.read_proposed_correction_return(
            connection,
            attempt_id,
            lambda conn, aid: _read_candidate_snapshot_context_facts(conn, aid, None),
        )

    def read_completion_context(self, attempt_id: AttemptId) -> query_models.CompletionContextFacts | None:
        connection = self.connection
        attempt = _read_attempt_context_facts(connection, attempt_id)
        if attempt is None:
            return None
        receipts = sqlite_state.read_checkpoint_receipts(connection, (attempt_id,)).get(attempt_id, ())
        references = read_artifact_references_by_ids(
            connection,
            tuple(receipt.artifact_ref_id for receipt in receipts if receipt.artifact_ref_id is not None),
        )
        return query_models.CompletionContextFacts(
            attempt,
            tuple(
                query_models.CompletionCheckpointFacts(
                    receipt,
                    None if receipt.artifact_ref_id is None else references.get(receipt.artifact_ref_id),
                )
                for receipt in receipts
            ),
            continued_completion.read_continued_completion_submission(connection, attempt)
            if isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            else None,
        )

    def read_landing_decisions(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> landing_decisions.LandingDecisionBasis | None:
        connection = self.connection
        return read_landing_decisions(connection, attempt)

    def read_brief_review_binding(self, brief_artifact_ref_id: ArtifactRefId) -> work_models.BriefReviewBinding | None:
        connection = self.connection
        return read_brief_review_binding(connection, brief_artifact_ref_id)

    def read_brief_derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]:
        connection = self.connection
        return read_brief_derivation_chain(connection, brief_artifact_ref_id)

    def has_review_ancestor(self, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId) -> bool:
        return has_review_ancestor(self.connection, brief_ref_id, ancestor_ref_id)

    def read_rebind_evidence_receipt(
        self, reference: stored_state.ArtifactReference
    ) -> stored_state.StoredTransitionReceipt | None:
        return sqlite_state.read_rebind_evidence_receipt(self.connection, reference)

    def read_current_rebind_evidence(self, attempt_id: AttemptId, subject_revision: int) -> ArtifactRefId | None:
        return review_base.read_current_rebind_evidence(self.connection, attempt_id, subject_revision)

    def read_brief_lineage_for_attempt(
        self, attempt_id: AttemptId
    ) -> tuple[tuple[work_models.BriefDerivation, ...], tuple[work_models.BriefReviewBinding, ...]]:
        connection = self.connection
        return (
            read_brief_derivations_for_attempts(connection, (attempt_id,)),
            read_brief_review_bindings_for_attempts(connection, (attempt_id,)),
        )

    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None:
        return SQLiteReviewJobSnapshot(self.connection, self.verified, False).read_review_job_context(
            attempt_id, checkpoint_history_id, correction_history_id, result_sha256, review_sha256
        )


@dataclass(frozen=True, slots=True)
class SQLiteReviewJobSnapshot(SQLiteEvidenceSnapshot):
    collect_diff_shape_evidence: bool

    @override
    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None:
        connection = self.connection
        attempt = _read_attempt_context_facts(connection, attempt_id)
        if attempt is None:
            return None
        candidate_snapshot = _read_candidate_snapshot_context_facts(connection, attempt_id, None)
        candidate_review_reference = None
        if (
            isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            and attempt.candidate_revision is not None
            and candidate_snapshot is not None
            and result_sha256 is not None
            and review_sha256 is not None
        ):
            candidate_review_reference = read_artifact_reference(
                connection,
                work_models.ArtifactKind.EVIDENCE,
                work_briefs.candidate_review_key(
                    str(attempt.attempt_id),
                    attempt.candidate_revision,
                    candidate_snapshot.reference.content_sha256,
                    attempt.brief_reference.content_sha256,
                    result_sha256,
                    review_sha256,
                ),
                1,
            )
        checkpoint_receipt = (
            None
            if checkpoint_history_id is None
            else sqlite_state.read_history_receipt(connection, checkpoint_history_id)
        )
        checkpoint_package_reference = (
            None
            if checkpoint_receipt is None or checkpoint_receipt.artifact_ref_id is None
            else read_artifact_reference_by_id(connection, checkpoint_receipt.artifact_ref_id)
        )
        checkpoint_candidate_reference = None
        if checkpoint_receipt is not None and checkpoint_receipt.outcome_schema == "checkpoint-acceptance/v2":
            try:
                checkpoint_outcome = msgspec.json.decode(
                    bytes(checkpoint_receipt.outcome_payload),
                    type=history.CheckpointAcceptanceOutcome,
                    strict=True,
                )
            except msgspec.DecodeError:
                pass
            else:
                checkpoint_candidate_reference = read_owned_reference(
                    connection,
                    artifact_identity.CheckpointAddress(
                        attempt_id,
                        CheckpointId(checkpoint_outcome.checkpoint),
                        artifact_identity.CheckpointRole.CANDIDATE,
                        1,
                    ),
                )
        correction_receipt = (
            None
            if correction_history_id is None
            else sqlite_state.read_history_receipt(connection, correction_history_id)
        )
        returned_candidate_snapshot = (
            diff_shape_storage.read_returned_candidate_snapshot(
                connection, attempt.attempt_id, attempt.work_item_id, correction_receipt
            )
            if correction_receipt is not None
            and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            and attempt.state == work_models.AttemptState.ACTIVE
            else None
        )
        prior_submission_snapshots = None
        if (
            self.collect_diff_shape_evidence
            and candidate_snapshot is not None
            and candidate_snapshot.state == work_models.AttemptState.REVIEW
        ):
            if candidate_snapshot.candidate_revision is not None and candidate_snapshot.candidate_revision.startswith(
                WORKING_TREE_CANDIDATE_PREFIX
            ):
                prior_submission_snapshots = diff_shape_storage.read_review_submission_window(
                    connection,
                    attempt_id,
                    attempt.work_item_id,
                    candidate_snapshot.receipt,
                    diff_shape_storage.PRIOR_SUBMISSION_LIMIT,
                )
            if (
                correction_receipt is not None
                and str(correction_receipt.subject_id) == str(attempt_id)
                and correction_receipt.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION
                and correction_receipt.project_revision < candidate_snapshot.receipt.project_revision
            ):
                predecessors = diff_shape_storage.read_review_submission_window(
                    connection, attempt_id, attempt.work_item_id, correction_receipt, 1
                )
                if predecessors is not None:
                    (returned_candidate_snapshot,) = predecessors
        return query_models.ReviewJobContextFacts(
            attempt,
            candidate_snapshot,
            candidate_review_reference,
            checkpoint_receipt,
            checkpoint_package_reference,
            checkpoint_candidate_reference,
            correction_receipt,
            returned_candidate_snapshot,
            prior_submission_snapshots,
            diff_shape_storage.count_correction_returns(connection, attempt_id),
            None
            if (
                candidate_snapshot is None
                or candidate_snapshot.state != work_models.AttemptState.REVIEW
                or candidate_snapshot.receipt.input_schema == base_advances.REFRESH_RECEIPT_SCHEMA
            )
            else review_base.read_review_base_context(
                connection, attempt_id, candidate_snapshot.receipt.history_id, candidate_snapshot.base_revision
            ),
            review_base.read_early_continuation(
                connection,
                attempt_id,
                attempt.brief_artifact_ref_id,
                attempt.base_revision,
                candidate_snapshot.reference.artifact_ref_id,
            )
            if isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            and attempt.state == work_models.AttemptState.REVIEW
            and candidate_snapshot is not None
            else None,
        )

    def select_for_review(
        self, item_id: WorkItemId, revision: int | None, brief_ref_id: ArtifactRefId
    ) -> design_notes.SelectedReviewNote | None:
        return design_notes.select_for_review(self.connection, item_id, revision, brief_ref_id)


class SQLiteWorkStore:
    def read_consolidation_facts(self, plan: consolidation.Plan, now: datetime) -> consolidation_models.Facts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return consolidation_storage.read_facts(connection, plan, now)
        finally:
            connection.close()

    def read_obligation_origins(
        self, origins: tuple[work_models.ObligationOrigin, ...]
    ) -> frozenset[work_models.ObligationOrigin]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return obligation_storage.read_origins(connection, origins)
        finally:
            connection.close()

    def read_obligation_coverage(
        self, source_item: WorkItemId, replacement_item: WorkItemId | None
    ) -> obligation_coverage.CoverageFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return obligation_storage.read_facts(connection, source_item, replacement_item)
        finally:
            connection.close()

    def read_roadmap(self, now: datetime) -> roadmap.Projection:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return roadmap.project(initiative_storage.read_roadmap(connection, now))
        finally:
            connection.close()

    def read_live_roadmap(self) -> initiative_records.LiveRoadmap:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return initiative_storage.read_live_roadmap(connection)
        finally:
            connection.close()

    def read_initiative(self, initiative_id: initiative_models.InitiativeId) -> initiative_models.Initiative | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                selected = initiative_storage.read_selected(connection, (initiative_id,))
                return selected[0] if selected else None
        finally:
            connection.close()

    def read_cancellation_preview(self, item_id: WorkItemId) -> cancellation_models.CancellationPreview | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return cancellation.read_preview(connection, item_id)
        finally:
            connection.close()

    def __init__(self, path: Path) -> None:
        self._path = path

    def read_validation_snapshot(
        self,
    ) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            state = sqlite_state.read_state(connection)
            try:
                payloads = read_verified_contents(connection, state.artifact_references)
            except ArtifactError as error:
                return state, ArtifactPayloadFailure(error.code.value, str(error))
            return state, payloads

    def read_project_export_snapshot(self) -> tuple[ProjectExportState, VerifiedArtifactContents]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            state = sqlite_state.read_project_export_state(connection)
            return state, read_verified_contents(connection, state.artifact_references)

    def read_project_status(self) -> query_models.ProjectStatusFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                project_row = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
                if project_row is None:
                    raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
                active_attempts = tuple(
                    sorted(
                        (
                            decode_row(row, AttemptIdRow).attempt_id
                            for row in connection.execute(
                                """
                                SELECT attempt_id FROM attempts INDEXED BY one_live_attempt_per_item
                                WHERE state != 'done' AND state = 'active'
                                """
                            ).fetchall()
                        ),
                        key=str,
                    )
                )
                count_rows = tuple(
                    decode_row(row, StateCountRow)
                    for row in connection.execute(
                        """
                        SELECT state, item_count
                        FROM work_item_state_counts
                        WHERE state IN (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ORDER BY state
                        """,
                        tuple(state.value for state in stored_state.StoredWorkItemState),
                    ).fetchall()
                )
                if len(count_rows) != len(stored_state.StoredWorkItemState):
                    raise StorageError(StorageErrorCode.INVALID_STATE, "Work-item state counts are incomplete.")
                visible_counts = {
                    selected.state: selected.item_count for selected in count_rows if selected.item_count > 0
                }
                released_intake = visible_counts.pop(stored_state.StoredWorkItemState.INTAKE.value, 0)
                if released_intake:
                    ready = stored_state.StoredWorkItemState.READY.value
                    visible_counts[ready] = visible_counts.get(ready, 0) + released_intake
                counts = tuple(sorted(visible_counts.items()))
                revision = decode_row(project_row, ProjectRevisionRow).revision
                return query_models.ProjectStatusFacts(revision, active_attempts, counts)
        finally:
            connection.close()

    def read_recent_receipts(self, *, through_revision: int) -> tuple[query_models.RecentReceiptFacts, ...]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return tuple(
                    decode_row(row, query_models.RecentReceiptFacts)
                    for row in connection.execute(
                        """SELECT history_id, project_revision, action_kind, subject_id, committed_at
                           FROM transition_history WHERE project_revision <= ?
                           ORDER BY history_id DESC LIMIT 10""",
                        (through_revision,),
                    ).fetchall()
                )
        finally:
            connection.close()

    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_artifact_reference(kind, key, revision)

    def read_latest_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str
    ) -> stored_state.ArtifactReference | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_latest_artifact_reference(kind, key)

    def read_evidence_reference(self, key: str, revision: int) -> stored_state.EvidenceArtifactReference | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_evidence_reference(key, revision)

    def read_latest_evidence_reference(self, key: str) -> stored_state.EvidenceArtifactReference | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_latest_evidence_reference(key)

    def read_artifact_reference_by_id(self, artifact_ref_id: ArtifactRefId) -> stored_state.ArtifactReference | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_artifact_reference_by_id(artifact_ref_id)

    def read_artifact_references_by_ids(
        self, artifact_ref_ids: tuple[ArtifactRefId, ...]
    ) -> Mapping[ArtifactRefId, stored_state.ArtifactReference]:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_artifact_references_by_ids(artifact_ref_ids)

    def _read_current_project_snapshot(self, now: datetime, *, include_proposals: bool) -> LedgerSnapshot:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_current_snapshot(
                    connection,
                    now,
                    lambda refs: read_selected_blob_results(connection, refs),
                    include_proposals=include_proposals,
                    include_action_authorities=True,
                    include_pause_reasons=True,
                )
        finally:
            connection.close()

    def read_current_action_snapshot(self, now: datetime) -> LedgerSnapshot:
        return self._read_current_project_snapshot(now, include_proposals=True)

    def read_leased_action_snapshot(
        self,
        role: decision_models.LeasedRole,
        lease_id: LeaseId,
        generation: int,
        now: datetime,
    ) -> LedgerSnapshot:
        """Read only current subjects reached by one supplied lease identity."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                match role:
                    case decision_models.Role.WORKER:
                        attempt_ids = tuple(
                            decode_row(row, AttemptIdRow).attempt_id
                            for row in connection.execute(
                                """
                                SELECT anchor.attempt_id
                                FROM attempt_lease_generations AS anchor
                                JOIN attempt_leases AS lease
                                  ON lease.attempt_id = anchor.attempt_id
                                 AND lease.generation = anchor.generation
                                WHERE anchor.lease_id = ? AND anchor.generation = ?
                                ORDER BY anchor.attempt_id
                                """,
                                (lease_id, generation),
                            ).fetchall()
                        )
                        scope = query_models.DecisionScope(
                            (), (), (), (), (), attempt_ids, (), (), (), read_current_amendments=False
                        )
                    case decision_models.Role.PREPARER:
                        item_ids = tuple(
                            decode_row(row, ItemIdRow).item_id
                            for row in connection.execute(
                                """
                                SELECT anchor.item_id
                                FROM preparation_lease_generations AS anchor
                                JOIN preparation_leases AS lease
                                  ON lease.item_id = anchor.item_id
                                 AND lease.generation = anchor.generation
                                WHERE anchor.lease_id = ? AND anchor.generation = ?
                                ORDER BY anchor.item_id
                                """,
                                (lease_id, generation),
                            ).fetchall()
                        )
                        scope = query_models.DecisionScope(
                            item_ids, (), (), (), (), (), (), (), (), read_current_amendments=False
                        )
                    case _ as unreachable:
                        assert_never(unreachable)
                return read_selected_decision_facts(connection, scope, now).snapshot
        finally:
            connection.close()

    def read_current_parallel_snapshot(self, now: datetime) -> LedgerSnapshot:
        return self._read_current_project_snapshot(now, include_proposals=False)

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_decision_facts(scope, now)

    def read_overview_page(self, after_position: int, max_items: int) -> query_models.DiscoveryFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return overview.read_overview_page(connection, after_position, max_items)
        finally:
            connection.close()

    def read_planning_page(
        self,
        filters: planning.Filters,
        after: planning.Key | None,
        expected_revision: int | None,
        max_items: int,
    ) -> planning.Page | planning.StaleRevision:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return planning_storage.read_page(connection, filters, after, expected_revision, max_items)
        finally:
            connection.close()

    def read_board_records(self, now: datetime) -> query_models.LiveBoardRecords:
        """Read the board's live portfolio and selected records without the map metadata."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_live_board_records(
                    connection, now, lambda refs: read_selected_blob_results(connection, refs)
                )
        finally:
            connection.close()

    @contextmanager
    def board_projection(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> Generator[tuple[query_models.LiveBoardRecords | query_models.AggregateViewRecords, ports.BoardEvidenceReader]]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            evidence = BoardEvidenceReader(connection, {})
            live = _read_live_board_records(connection, now, evidence.read_blob_results)
            match scope:
                case hotspot_map.AggregateViewScope.BOARD_ONLY:
                    yield live, evidence
                case hotspot_map.AggregateViewScope.BOARD_AND_MAP:
                    yield (
                        query_models.AggregateViewRecords(live, hotspot_map_storage.read(connection)),
                        evidence,
                    )
                case _ as unreachable:
                    assert_never(unreachable)

    def read_available_artifact_digests(self) -> frozenset[str]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            return read_available_digests(connection)

    def read_available_sibling_digests(self, digests: frozenset[str]) -> frozenset[str]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            return read_available_sibling_digests(connection, digests)

    def read_generated_view_snapshot(
        self,
        work_item_ids: tuple[WorkItemId, ...],
        attempt_ids: tuple[AttemptId, ...],
        history_ids: tuple[HistoryId, ...],
        now: datetime,
    ) -> query_models.GeneratedViewSnapshot:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            facts = read_generated_view_facts(connection, work_item_ids, attempt_ids, history_ids, now)
            return select_generated_view_snapshot(connection, facts)

    def read_all_generated_view_snapshot(self, now: datetime) -> query_models.GeneratedViewSnapshot:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            return select_generated_view_snapshot(connection, read_all_generated_view_facts(connection, now))

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_attempt_authority_status(attempt_id)

    def read_preparation_authority_status(
        self, work_item_id: WorkItemId
    ) -> query_models.PreparationAuthorityStatus | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_preparation_authority_status(connection, work_item_id)
        finally:
            connection.close()

    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> dict[WorkItemId, stored_state.ItemDefinitionRevision]:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_brief_definitions(item_ids)

    def read_item_definition(self, work_item_id: WorkItemId) -> query_models.ItemDefinitionFacts:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_item_definition(work_item_id)

    def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_item_status(work_item_id)

    def read_integration_facts(self, work_item_id: WorkItemId) -> query_models.IntegrationFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_integration_facts(work_item_id)

    def read_branch_owners(self, branch: str) -> query_models.BranchOwnersFacts:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_branch_owners(branch)

    def read_attempt_context(self, attempt_id: AttemptId) -> query_models.AttemptContextFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_attempt_context(attempt_id)

    def read_attempt_inspection_context(
        self, attempt_id: AttemptId
    ) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_attempt_inspection_context(attempt_id)

    def read_active_routing(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> tuple[query_models.AttemptAuthorityStatus | None, query_models.ContinuedCompletionSubmission | None]:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_active_routing(attempt)

    def read_candidate_snapshot_context(
        self, attempt_id: AttemptId
    ) -> query_models.CandidateSnapshotContextFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_candidate_snapshot_context(attempt_id)

    def read_historical_candidate_submission(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.HistoricalCandidateSnapshotFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_historical_candidate_submission(attempt_id, history_id)

    def read_bound_base_commit(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.GitCommitId | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_bound_base_commit(
                attempt_id, brief_ref_id, base_revision, snapshot_ref_id=snapshot_ref_id
            )

    def read_early_continuation(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.ObservedEarlyContinuation | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_early_continuation(
                attempt_id, brief_ref_id, base_revision, snapshot_ref_id=snapshot_ref_id
            )

    @contextmanager
    def evidence_snapshot(self) -> Generator[SQLiteEvidenceSnapshot]:
        with closing(open_database(self._path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
            yield SQLiteEvidenceSnapshot(connection, {})

    @contextmanager
    def review_job_snapshot(self, *, collect_diff_shape_evidence: bool) -> Generator[SQLiteReviewJobSnapshot]:
        """Keep selected review facts and the advisory lookup on one read transaction."""
        with (
            closing(open_database(self._path, OpenMode.READ_ONLY)) as connection,
            read_operation(connection),
        ):
            yield SQLiteReviewJobSnapshot(connection, {}, collect_diff_shape_evidence)

    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None:
        with self.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot:
            return snapshot.read_review_job_context(
                attempt_id, checkpoint_history_id, correction_history_id, result_sha256, review_sha256
            )

    def read_returned_candidate_context(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.ReturnedCandidateContextFacts | None:
        """Read only the named attempt identity, exact return and its selected original submission."""
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_returned_candidate_context(attempt_id, history_id)

    def read_correction_return_count(self, attempt_id: AttemptId) -> int:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_correction_return_count(attempt_id)

    def read_diff_shape_context(
        self, attempt_id: AttemptId, correction_history_id: HistoryId
    ) -> ports.DiffShapeContextFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_diff_shape_context(attempt_id, correction_history_id)

    def read_proposed_correction_return(self, attempt_id: AttemptId) -> ports.ProposedCorrectionReturnFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_proposed_correction_return(attempt_id)

    def read_completion_context(self, attempt_id: AttemptId) -> query_models.CompletionContextFacts | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_completion_context(attempt_id)

    def read_landing_decisions(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> landing_decisions.LandingDecisionBasis | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_landing_decisions(attempt)

    def read_brief_review_binding(self, brief_artifact_ref_id: ArtifactRefId) -> work_models.BriefReviewBinding | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_brief_review_binding(brief_artifact_ref_id)

    def read_brief_derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_brief_derivation_chain(brief_artifact_ref_id)

    def has_review_ancestor(self, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId) -> bool:
        with self.evidence_snapshot() as snapshot:
            return snapshot.has_review_ancestor(brief_ref_id, ancestor_ref_id)

    def read_rebind_evidence_receipt(
        self, reference: stored_state.ArtifactReference
    ) -> stored_state.StoredTransitionReceipt | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_rebind_evidence_receipt(reference)

    def read_current_rebind_evidence(self, attempt_id: AttemptId, subject_revision: int) -> ArtifactRefId | None:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_current_rebind_evidence(attempt_id, subject_revision)

    def read_brief_lineage_for_attempt(
        self, attempt_id: AttemptId
    ) -> tuple[tuple[work_models.BriefDerivation, ...], tuple[work_models.BriefReviewBinding, ...]]:
        with self.evidence_snapshot() as snapshot:
            return snapshot.read_brief_lineage_for_attempt(attempt_id)

    def record_dispatch_review_binding(
        self, binding: work_models.BriefReviewBinding, action: decision_models.DispatchAction
    ) -> DecisionResult[bool, StaleWriteCode]:
        """Bind the selected active brief under the write lock, or reuse its exact binding."""
        selected = action.capability
        with SQLiteWorkTransaction(self._path) as transaction:
            connection = transaction.connection
            attempt = read_attempt_context(connection, selected.subject)
            if (
                not isinstance(attempt, NonterminalAttemptContextSelection)
                or attempt.state != work_models.AttemptState.ACTIVE
                or attempt.subject_revision != selected.subject_revision
                or attempt.brief_artifact_ref_id != binding.brief_artifact_ref_id
                or binding.attempt_id != selected.subject
                or attempt.work_item.current_definition_revision != attempt.accepted_scope_revision
                or attempt.work_item.current_definition_digest != attempt.accepted_scope_digest
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "The selected dispatch action or accepted brief changed before binding.",
                    FailureDetails(
                        observed=(
                            FailureFact("attempt_id", str(selected.subject)),
                            FailureFact("selected_subject_revision", selected.subject_revision),
                            FailureFact("selected_brief_artifact_ref_id", binding.brief_artifact_ref_id),
                        ),
                        mismatches=(),
                        retry=RetryDisposition.REFRESH_ACTION,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            current = read_brief_review_binding(connection, binding.brief_artifact_ref_id)
            if current == binding:
                return False
            if current is not None and (
                current.binding_kind == work_models.BriefReviewBindingKind.DIRECT
                or current.reviewed_brief_artifact_ref_id == binding.brief_artifact_ref_id
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "A different review binding is current for this brief. Inspect the attempt and its "
                    "current correction, then select a fresh legal dispatch path.",
                    FailureDetails(
                        observed=(FailureFact("attempt_id", str(selected.subject)),),
                        mismatches=(
                            FailureMismatch(
                                "binding_review_artifact_ref_id",
                                binding.review_artifact_ref_id,
                                current.review_artifact_ref_id,
                            ),
                        ),
                        retry=RetryDisposition.REFRESH_ACTION,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            upsert_brief_review_binding(connection, binding)
            return True

    def read_parallel_preview(self, work_item_ids: tuple[WorkItemId, ...]) -> query_models.ParallelPreviewFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                lifecycle = read_parallel_preview_lifecycle(connection, work_item_ids)
                if lifecycle is None:
                    return None
                preparations = read_preparation_authority_statuses(
                    connection, tuple(item.item_id for item in lifecycle.items)
                )
                authorities = read_attempt_authority_statuses(
                    connection,
                    tuple(
                        item.attempt.attempt_id
                        for item in lifecycle.items
                        if item.attempt is not None and item.attempt.state == work_models.AttemptState.ACTIVE
                    ),
                )
                items: list[query_models.ParallelPreviewItemFacts] = []
                for item in lifecycle.items:
                    preparation_status = preparations.get(item.item_id)
                    preparation = (
                        None
                        if preparation_status is None
                        else query_models.ParallelPreparationFacts(
                            preparation_status.status,
                            preparation_status.expires_at,
                        )
                    )
                    attempt = None
                    if item.attempt is not None:
                        authority = authorities.get(item.attempt.attempt_id)
                        attempt = query_models.ParallelAttemptFacts(
                            item.attempt.attempt_id,
                            item.attempt.state,
                            None if authority is None else authority.status,
                            None if authority is None else authority.expires_at,
                        )
                    items.append(
                        query_models.ParallelPreviewItemFacts(
                            item.item_id,
                            item.label,
                            item.state,
                            item.unsatisfied_dependencies,
                            preparation,
                            attempt,
                            item.dependency_conditions,
                        )
                    )
                return query_models.ParallelPreviewFacts(lifecycle.project_revision, tuple(items))
        finally:
            connection.close()

    def read_item_definition_history(
        self, work_item_id: WorkItemId, *, limit: int, before_revision: int | None
    ) -> query_models.ItemDefinitionHistoryFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return select_item_definition_history(
                    connection, work_item_id, limit=limit, before_revision=before_revision
                )
        finally:
            connection.close()

    def write(self) -> SQLiteWorkTransaction:
        return SQLiteWorkTransaction(self._path)

    def accept_artifact_reference(
        self,
        published: ArtifactRef,
        accepted_at: datetime,
        ownership: artifact_identity.ItemArtifactOwner | None,
    ) -> DecisionResult[ArtifactReferenceAcceptance, StaleWriteCode]:
        return persist_artifact_reference(self._path, published, accepted_at, ownership)
