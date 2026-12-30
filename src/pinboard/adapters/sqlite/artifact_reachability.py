"""Select payloads that can be proven to serve only terminal state."""

import sqlite3
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import override

import msgspec

from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite.database import decode_row
from pinboard.application import (
    candidate_snapshots,
    checkpoint_packages,
    history_archives,
    lifecycle_packages,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.released_receipt_compatibility import HistoricalActionKind, historical_action_subject
from pinboard.domain import decision_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId


class _ArtifactId(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId


def _directly_closed_artifacts(connection: sqlite3.Connection) -> frozenset[ArtifactRefId]:
    """Classify the direct bindings of accepted references.

    An unbound preparation reference, an unknown owner or a live relation keeps
    bytes available. A receipt can bind extra accepted identities in its typed
    input or outcome alongside its primary foreign-key reference.
    """

    action_subject_kinds = msgspec.json.encode(
        {
            **{
                kind.value: decision_models.action_semantics(kind).subject_kind.value
                for kind in decision_models.ActionKind
            },
            **{kind.value: historical_action_subject(kind).value for kind in HistoricalActionKind},
        }
    ).decode()
    rows = connection.execute(
        """
        WITH
        subjects(subject_kind, subject_id, is_live) AS (
            SELECT 'item', item_id, state NOT IN ('done', 'dropped', 'superseded') FROM work_items
            UNION ALL
            SELECT 'attempt', a.attempt_id, a.state != 'done' OR w.state NOT IN ('done', 'dropped', 'superseded')
            FROM attempts a JOIN work_items w USING (item_id)
            UNION ALL
            SELECT 'proposal', p.proposal_id,
                   CASE
                       WHEN w.item_id IS NULL THEN 1
                       ELSE w.state NOT IN ('done', 'dropped', 'superseded')
                   END
            FROM proposals p
            LEFT JOIN work_items w ON w.item_id = COALESCE(p.disposition_target_item_id, p.proposal_id)
        ),
        receipt_subjects(subject_kind, subject_id, artifact_ref_id, input_json, outcome_json) AS (
            SELECT CASE
                       WHEN h.action_kind = 'continue' AND h.input_schema = 'preparation-authority/v1' THEN 'item'
                       WHEN h.action_kind = 'inspect' AND h.input_schema = 'proposal-intake/v1' THEN 'proposal'
                       ELSE actions.value
                   END,
                   h.subject_id, h.artifact_ref_id, h.input_json, h.outcome_json
            FROM transition_history h LEFT JOIN json_each(?) actions ON actions.key = h.action_kind
        ),
        receipt_payloads(subject_kind, subject_id, body) AS (
            SELECT subject_kind, subject_id, input_json FROM receipt_subjects
            UNION ALL
            SELECT subject_kind, subject_id, outcome_json FROM receipt_subjects
        ),
        bindings(artifact_ref_id, subject_kind, subject_id) AS (
            SELECT artifact_ref_id, 'attempt', attempt_id FROM artifact_ownership
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM attempts
            UNION ALL SELECT result_artifact_ref_id, 'attempt', attempt_id FROM attempts
            UNION ALL SELECT artifact_ref_id, 'item', item_id FROM item_design_notes
            UNION ALL SELECT artifact_ref_id, subject_kind, subject_id FROM receipt_subjects
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM brief_derivations
            UNION ALL SELECT parent_brief_artifact_ref_id, 'attempt', attempt_id FROM brief_derivations
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT review_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT reviewed_brief_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT cleared_snapshot_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT base_snapshot_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT base_review_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL
            SELECT r.artifact_ref_id, 'proposal', p.proposal_id
            FROM proposal_evidence p JOIN artifact_refs r ON r.relative_path = p.selector
            UNION ALL
            SELECT field.atom, payload.subject_kind, payload.subject_id
            FROM receipt_payloads payload, json_tree(payload.body) field
            WHERE field.type = 'integer'
              AND (field.key = 'artifact_ref_id' OR field.key GLOB '*_artifact_ref_id'
                OR field.key GLOB '*snapshot_ref_id' OR field.key GLOB '*review_ref_id')
        )
        SELECT artifact_ref_id
        FROM bindings JOIN artifact_refs USING (artifact_ref_id)
        LEFT JOIN subjects USING (subject_kind, subject_id)
        GROUP BY artifact_ref_id
        HAVING MAX(COALESCE(is_live, 1)) = 0
        """,
        (action_subject_kinds,),
    )
    return frozenset(decode_row(row, _ArtifactId).artifact_ref_id for row in rows)


@dataclass(frozen=True, slots=True)
class _ReachableBytes(Mapping[ArtifactRefId, bytes]):
    """Follow a verifier's keyed byte accesses without assembling terminal payloads."""

    references: Mapping[ArtifactRefId, stored_state.ArtifactReference]
    read: Callable[[stored_state.ArtifactReference], bytes]
    pending: deque[ArtifactRefId]
    reached: set[ArtifactRefId]

    def include(self, identity: ArtifactRefId) -> None:
        if identity not in self.reached:
            self.reached.add(identity)
            self.pending.append(identity)

    @override
    def __getitem__(self, identity: ArtifactRefId) -> bytes:
        reference = self.references[identity]
        self.include(identity)
        return self.read(reference)

    @override
    def __iter__(self) -> Iterator[ArtifactRefId]:
        return iter(self.references)

    @override
    def __len__(self) -> int:
        return len(self.references)


def _require_archive(
    payloads: _ReachableBytes, archives: Mapping[AttemptId, ArtifactRefId], attempt_id: AttemptId
) -> None:
    if (identity := archives.get(attempt_id)) is None:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Shared retired evidence for attempt '{attempt_id}' requires its exact historical archive.",
        )
    payloads.include(identity)


def _follow_package(
    receipt: stored_state.StoredTransitionReceipt,
    reference: stored_state.ArtifactReference,
    lifecycle: stored_state.LifecycleRecords,
    references: tuple[stored_state.ArtifactReference, ...],
    by_key: Mapping[tuple[str, str, int], stored_state.ArtifactReference],
    archives: Mapping[AttemptId, ArtifactRefId],
    base_bindings: Mapping[str, list[stored_state.StoredTransitionReceipt]],
    payloads: _ReachableBytes,
) -> work_brief_models.ReviewEvidenceFailure | None:
    data = payloads[reference.artifact_ref_id]
    if receipt.outcome_schema == "checkpoint-acceptance/v2":
        if history_archives.retired_checkpoint_package(data):
            _require_archive(payloads, archives, AttemptId(str(receipt.subject_id)))
            return None
        package = work_briefs.decode_canonical_checkpoint_review_package(data)
        if isinstance(package, work_brief_models.ReviewEvidenceFailure):
            return package
        return checkpoint_packages.validate_checkpoint_package_closure(
            package,
            references,
            payloads,
            brief_derivations=lifecycle.brief_derivations,
            brief_review_bindings=lifecycle.brief_review_bindings,
        )
    completion = work_briefs.decode_completion_history_package(data)
    if isinstance(completion, work_brief_models.ReviewEvidenceFailure):
        return completion
    return lifecycle_packages.select_completion_payloads(
        completion,
        receipt,
        payloads.references,
        by_key,
        payloads,
        tuple(base_bindings.get(completion.attempt_id, ())),
    )


def _follow_retired_snapshot(
    receipt: stored_state.StoredTransitionReceipt,
    reference: stored_state.ArtifactReference,
    payloads: _ReachableBytes,
    archives: Mapping[AttemptId, ArtifactRefId],
) -> None:
    try:
        snapshot = candidate_snapshots.read_retired_candidate_snapshot(payloads[reference.artifact_ref_id])
    except (msgspec.DecodeError, ValueError) as error:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Reachable retired snapshot '{reference.selector}' is invalid: {error}",
        ) from error
    if snapshot is not None:
        _require_archive(payloads, archives, AttemptId(str(receipt.subject_id)))


def _archive_sources(
    owner: AttemptId,
    attempts: Mapping[AttemptId, stored_state.StoredAttempt],
    references: tuple[stored_state.ArtifactReference, ...],
    receipts: tuple[stored_state.StoredTransitionReceipt, ...],
    definitions: tuple[stored_state.ItemDefinitionRevision, ...],
) -> tuple[stored_state.ArtifactReference, ...]:
    attempt = attempts.get(owner)
    if attempt is None:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Reachable historical archive refers to an unknown attempt '{owner}'.",
        )
    return history_archives.select_archive_facts(attempt, references, receipts, definitions).artifact_references


def closed_only_artifacts(
    connection: sqlite3.Connection,
    lifecycle: stored_state.LifecycleRecords,
    references: tuple[stored_state.ArtifactReference, ...],
    receipts: tuple[stored_state.StoredTransitionReceipt, ...],
    read: Callable[[stored_state.ArtifactReference], bytes],
) -> frozenset[ArtifactRefId]:
    """Find the least closure of live ownership and the byte sources of reachable evidence.

    An unresolved verification dependency or invalid selected source raises ArtifactError.
    """

    candidates = _directly_closed_artifacts(connection)
    if not candidates:
        return candidates

    by_id = {reference.artifact_ref_id: reference for reference in references}
    by_key = {(reference.kind.value, reference.key, reference.revision): reference for reference in references}
    attempts = {attempt.attempt_id: attempt for attempt in lifecycle.attempts}
    archive_owners = {
        reference.artifact_ref_id: history_archives.archive_memberships(reference) for reference in references
    }
    archives = {owner.attempt_id: identity for identity, owners in archive_owners.items() for owner in owners}
    linked: dict[ArtifactRefId, list[stored_state.StoredTransitionReceipt]] = defaultdict(list)
    for receipt in receipts:
        if receipt.artifact_ref_id is not None:
            linked[receipt.artifact_ref_id].append(receipt)
    base_bindings = lifecycle_packages.index_completion_base_bindings(receipts)
    roots = tuple(identity for identity in by_id if identity not in candidates)
    payloads = _ReachableBytes(by_id, read, deque(roots), set(roots))
    while payloads.pending:
        identity = payloads.pending.popleft()
        for owner in archive_owners[identity]:
            for source in _archive_sources(
                owner.attempt_id, attempts, references, receipts, lifecycle.definition_revisions
            ):
                payloads.include(source.artifact_ref_id)
        for receipt in linked.get(identity, ()):
            if receipt.outcome_schema in ("checkpoint-acceptance/v2", "completion-acceptance/v2"):
                failure = _follow_package(
                    receipt, by_id[identity], lifecycle, references, by_key, archives, base_bindings, payloads
                )
                if failure is not None:
                    raise ArtifactError(
                        ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                        f"Reachable artifact '{by_id[identity].selector}': {failure.message}",
                    )
            elif (
                receipt.action_kind in candidate_snapshots.SNAPSHOT_SUBMISSION_KINDS
                and receipt.input_schema == "pinboard-candidate-snapshot/v1"
            ):
                _follow_retired_snapshot(receipt, by_id[identity], payloads, archives)
    return candidates - payloads.reached
