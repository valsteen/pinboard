"""Canonical immutable evidence for one protected review candidate."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, assert_never

import msgspec

from pinboard.application import action_models, base_advances, query_models, stored_state
from pinboard.application.candidate_identity import working_tree_identity
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId

if TYPE_CHECKING:
    from pinboard.application.history_archives import HistoryArchive

type NonEmptyLine = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\r\n]+\z")]
type Sha256 = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
SNAPSHOT_SUBMISSION_KINDS: Final = (decision_models.ActionKind.SUBMIT_REVIEW, decision_models.ActionKind.REFRESH_BASE)
_SNAPSHOT_SCHEMAS = frozenset(
    {"pinboard-candidate-snapshot/v1", "pinboard-candidate-snapshot/v2", "pinboard-candidate-snapshot/v3"}
)


class HistoricalWorkingTreeCandidateSnapshotV1(
    msgspec.Struct,
    tag="working-tree",
    tag_field="candidate_kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    """Read-only retired patch-only working-tree snapshot; never authorizes live review, restore, or dispatch."""

    schema: Literal["pinboard-candidate-snapshot/v1"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-sha256:[0-9a-f]{64}\z")]
    branch: NonEmptyLine
    preimage_revision: NonEmptyLine
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes

    def __post_init__(self) -> None:
        if self.candidate != f"working-tree-sha256:{hashlib.sha256(self.diff).hexdigest()}":
            raise ValueError("historical working-tree candidate identity must match its binary diff digest")


class WorkingTreeCandidateSnapshot(
    msgspec.Struct,
    tag="working-tree",
    tag_field="candidate_kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    schema: Literal["pinboard-candidate-snapshot/v2"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z")]
    branch: NonEmptyLine
    preimage_revision: Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes

    def __post_init__(self) -> None:
        if self.candidate != working_tree_identity(self.preimage_revision, self.diff):
            raise ValueError("working-tree candidate identity must match its actual preimage and binary diff")


class CommitCandidateSnapshot(
    msgspec.Struct,
    tag="commit",
    tag_field="candidate_kind",
    frozen=True,
    forbid_unknown_fields=True,
):
    schema: Literal["pinboard-candidate-snapshot/v1"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
    branch: NonEmptyLine
    preimage_revision: NonEmptyLine
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes


class DeclaredWorkingTreeCandidateSnapshot(
    msgspec.Struct, tag="working-tree", tag_field="candidate_kind", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-candidate-snapshot/v3"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z")]
    branch: NonEmptyLine
    preimage_revision: Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes
    excluded_untracked_paths: tuple[action_models.CanonicalRepoRelativeFile, ...]

    def __post_init__(self) -> None:
        action_models.require_canonical_excluded_paths(self.excluded_untracked_paths)
        if self.candidate != working_tree_identity(self.preimage_revision, self.diff):
            raise ValueError("working-tree candidate identity must match its actual preimage and binary diff")


class DeclaredCommitCandidateSnapshot(
    msgspec.Struct, tag="commit", tag_field="candidate_kind", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-candidate-snapshot/v3"]
    attempt_id: NonEmptyLine
    item_id: NonEmptyLine
    candidate: Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
    branch: NonEmptyLine
    preimage_revision: NonEmptyLine
    accepted_base_revision: NonEmptyLine
    recorded_at: NonEmptyLine
    diff: bytes
    excluded_untracked_paths: tuple[action_models.CanonicalRepoRelativeFile, ...]

    def __post_init__(self) -> None:
        action_models.require_canonical_excluded_paths(self.excluded_untracked_paths)


type CandidateSnapshot = (
    WorkingTreeCandidateSnapshot
    | CommitCandidateSnapshot
    | DeclaredWorkingTreeCandidateSnapshot
    | DeclaredCommitCandidateSnapshot
)


def excluded_untracked_paths(snapshot: CandidateSnapshot) -> tuple[str, ...]:
    """Convert the persisted declaration to the exact Git qualification allowance."""

    match snapshot:
        case DeclaredWorkingTreeCandidateSnapshot() | DeclaredCommitCandidateSnapshot():
            return snapshot.excluded_untracked_paths
        case WorkingTreeCandidateSnapshot() | CommitCandidateSnapshot():
            return ()
        case _ as unreachable:
            assert_never(unreachable)


class CandidateSnapshotReceiptInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    candidate: NonEmptyLine
    snapshot_artifact_ref_id: int


@dataclass(frozen=True, slots=True)
class CandidateSnapshotEvidence:
    snapshot: CandidateSnapshot
    reference: stored_state.EvidenceArtifactReference
    receipt: stored_state.StoredTransitionReceipt
    base_context: base_advances.ReviewBaseContext | None
    content: bytes


class CandidateSnapshotState(Protocol):
    @property
    def lifecycle(self) -> stored_state.LifecycleRecords: ...

    @property
    def artifact_references(self) -> tuple[stored_state.ArtifactReference, ...]: ...

    @property
    def transition_receipts(self) -> tuple[stored_state.StoredTransitionReceipt, ...]: ...


def canonical_candidate_snapshot_bytes(snapshot: CandidateSnapshot) -> bytes:
    return msgspec.json.encode(snapshot, order="sorted")


def candidate_kind(snapshot: CandidateSnapshot) -> Literal["working-tree", "commit"]:
    match snapshot:
        case WorkingTreeCandidateSnapshot() | DeclaredWorkingTreeCandidateSnapshot():
            return "working-tree"
        case CommitCandidateSnapshot() | DeclaredCommitCandidateSnapshot():
            return "commit"
        case _ as unreachable:
            assert_never(unreachable)


def compared_from_revision(snapshot: CandidateSnapshot) -> str:
    """Name the comparison stored at observation, which can resolve a literal brief base."""
    return snapshot.preimage_revision


def live_comparison_preimage(snapshot: CandidateSnapshot) -> str | None:
    """Return the immutable comparison for a live Git claim, if recorded."""
    match snapshot:
        case WorkingTreeCandidateSnapshot() | DeclaredWorkingTreeCandidateSnapshot():
            return snapshot.preimage_revision
        case CommitCandidateSnapshot() | DeclaredCommitCandidateSnapshot():
            return (
                base_advances.full_base_commit(snapshot.preimage_revision)
                if len(snapshot.preimage_revision) == len(snapshot.candidate)
                else None
            )
        case _ as unreachable:
            assert_never(unreachable)


def decode_historical_working_tree_candidate_snapshot(value: bytes) -> HistoricalWorkingTreeCandidateSnapshotV1:
    """Decode a dormant v1 working-tree snapshot read-only; never authorizes live review, restore, or dispatch."""
    decoded = msgspec.json.decode(value, type=HistoricalWorkingTreeCandidateSnapshotV1, strict=True)
    if msgspec.json.encode(decoded, order="sorted") != value:
        raise ValueError("historical working-tree candidate snapshot is not canonical")
    return decoded


def read_retired_candidate_snapshot(value: bytes) -> HistoricalWorkingTreeCandidateSnapshotV1 | None:
    if b'"candidate_kind":"working-tree"' in value and b'"schema":"pinboard-candidate-snapshot/v1"' in value:
        return decode_historical_working_tree_candidate_snapshot(value)
    return None


def decode_candidate_snapshot(value: bytes) -> CandidateSnapshot:
    try:
        decoded = msgspec.json.decode(
            value, type=DeclaredWorkingTreeCandidateSnapshot | DeclaredCommitCandidateSnapshot, strict=True
        )
    except msgspec.DecodeError:
        decoded = msgspec.json.decode(value, type=WorkingTreeCandidateSnapshot | CommitCandidateSnapshot, strict=True)
    if not isinstance(
        decoded,
        (
            DeclaredWorkingTreeCandidateSnapshot,
            DeclaredCommitCandidateSnapshot,
            WorkingTreeCandidateSnapshot,
            CommitCandidateSnapshot,
        ),
    ):
        raise msgspec.ValidationError("candidate snapshot has an unsupported shape")
    if canonical_candidate_snapshot_bytes(decoded) != value:
        raise ValueError("candidate snapshot is not canonical")
    return decoded


def candidate_snapshot_key(snapshot: CandidateSnapshot) -> str:
    return candidate_snapshot_artifact_key(snapshot.attempt_id, snapshot.candidate, snapshot.recorded_at)


def candidate_snapshot_artifact_key(attempt_id: str, candidate: str, recorded_at: str) -> str:
    identity = b"\0".join(
        (
            attempt_id.encode(),
            candidate.encode(),
            recorded_at.encode(),
        )
    )
    return f"{attempt_id}-candidate-snapshot-{hashlib.sha256(identity).hexdigest()}"


def _read_snapshot_receipt(
    receipt: stored_state.StoredTransitionReceipt,
) -> tuple[CandidateSnapshotReceiptInput | base_advances.RefreshBaseReceipt, str]:
    """Decode one snapshot receipt without conflating the refresh and snapshot schema versions."""
    if receipt.input_schema == base_advances.REFRESH_RECEIPT_SCHEMA:
        if receipt.action_kind != decision_models.ActionKind.REFRESH_BASE:
            raise ValueError("A base refresh receipt must record a refresh-base action.")
        refresh = base_advances.decode_refresh_receipt(receipt.input_payload)
        return refresh, refresh.snapshot_schema
    snapshot = msgspec.json.decode(bytes(receipt.input_payload), type=CandidateSnapshotReceiptInput)
    if msgspec.json.encode(snapshot, order="sorted") != bytes(receipt.input_payload):
        raise ValueError("The candidate snapshot receipt input is not canonical.")
    return snapshot, receipt.input_schema


def _snapshot_base_context(
    receipt_input: CandidateSnapshotReceiptInput | base_advances.RefreshBaseReceipt,
    snapshot: CandidateSnapshot,
    history_id: HistoryId,
) -> base_advances.ReviewBaseContext | None:
    """Validate and project the exact typed receipt after generic snapshot checks."""
    match receipt_input:
        case CandidateSnapshotReceiptInput():
            return None
        case base_advances.RefreshBaseReceipt() as refresh:
            if refresh.accepted_base_revision != snapshot.accepted_base_revision:
                raise ValueError("The candidate snapshot receipt accepted base does not match its accepted bytes.")
            return base_advances.refresh_base_advance(refresh) or base_advances.HistoricalBaseReconciliation(
                "refresh-base", history_id
            )
        case _ as unreachable:
            assert_never(unreachable)


def _has_live_protected_candidate(state: work_models.AttemptState, candidate_revision: str | None) -> bool:
    return state == work_models.AttemptState.REVIEW or (
        state == work_models.AttemptState.PAUSED and candidate_revision is not None
    )


def verify_candidate_snapshot_context(
    context: query_models.CandidateSnapshotContextFacts | query_models.HistoricalCandidateSnapshotFacts,
    candidate: str | None,
    artifact_bytes: bytes,
) -> CandidateSnapshotEvidence:
    """Verify focused persisted facts and immutable bytes for one attempt."""

    receipt = context.receipt
    reference = context.reference
    if receipt.artifact_ref_id is None or receipt.artifact_ref_id != reference.artifact_ref_id:
        raise ValueError("The candidate snapshot receipt has no matching accepted artifact reference.")
    receipt_input, snapshot_schema = _read_snapshot_receipt(receipt)
    if snapshot_schema not in _SNAPSHOT_SCHEMAS or receipt_input.snapshot_artifact_ref_id != reference.artifact_ref_id:
        raise ValueError("The candidate snapshot receipt input is not canonical or correlated.")
    if candidate is not None and receipt_input.candidate != candidate:
        raise ValueError("The latest candidate snapshot does not match the protected candidate.")
    if reference.kind != work_models.ArtifactKind.EVIDENCE:
        raise ValueError("The candidate snapshot reference is not accepted evidence.")
    if (
        len(artifact_bytes) != reference.size_bytes
        or hashlib.sha256(artifact_bytes).hexdigest() != reference.content_sha256
    ):
        raise ValueError("The candidate snapshot bytes differ from the accepted artifact reference.")
    snapshot = decode_candidate_snapshot(artifact_bytes)
    if snapshot_schema != snapshot.schema:
        raise ValueError("The candidate snapshot receipt schema does not match its accepted bytes.")
    outcome = msgspec.json.Decoder(history.TransitionReceiptOutcome, strict=True).decode(bytes(receipt.outcome_payload))
    if (
        receipt.action_kind not in SNAPSHOT_SUBMISSION_KINDS
        or receipt.outcome_schema != "transition-receipt/v1"
        or msgspec.json.encode(outcome, order="sorted") != bytes(receipt.outcome_payload)
        or outcome.outcome != receipt.action_kind.value
        or outcome.candidate != receipt_input.candidate
    ):
        raise ValueError("The candidate snapshot receipt outcome is not canonical or correlated.")
    if (
        snapshot.attempt_id != str(context.attempt_id)
        or snapshot.item_id != str(context.work_item_id)
        or snapshot.candidate != receipt_input.candidate
        or snapshot.recorded_at != receipt.committed_at.isoformat()
    ):
        raise ValueError("The candidate snapshot does not match its attempt and receipt.")
    if (
        isinstance(context, query_models.CandidateSnapshotContextFacts)
        and _has_live_protected_candidate(context.state, context.candidate_revision)
        and (
            context.candidate_revision != snapshot.candidate
            or context.candidate_recorded_at != receipt.committed_at
            or context.branch != snapshot.branch
            or context.base_revision != snapshot.accepted_base_revision
        )
    ):
        raise ValueError("The live review attempt does not match its immutable candidate snapshot.")
    return CandidateSnapshotEvidence(
        snapshot,
        stored_state.evidence_reference(reference, reference.kind),
        receipt,
        _snapshot_base_context(receipt_input, snapshot, receipt.history_id),
        artifact_bytes,
    )


def validate_candidate_snapshot_history(
    state: CandidateSnapshotState,
    artifact_bytes: Mapping[ArtifactRefId, bytes],
    archived: Mapping[AttemptId, HistoryArchive],
    purged: frozenset[ArtifactRefId],
) -> tuple[CandidateSnapshotEvidence, ...]:
    """Verify current snapshots and independent terminal archive closure for retired bytes."""

    attempts = {value.attempt_id: value for value in state.lifecycle.attempts}
    references = {value.artifact_ref_id: value for value in state.artifact_references}
    verified: list[CandidateSnapshotEvidence] = []
    linked: set[ArtifactRefId] = set()
    for receipt in state.transition_receipts:
        if receipt.action_kind not in SNAPSHOT_SUBMISSION_KINDS or receipt.input_schema == "decision/v1":
            continue
        if (
            receipt.input_schema not in _SNAPSHOT_SCHEMAS
            and receipt.input_schema != base_advances.REFRESH_RECEIPT_SCHEMA
        ) or receipt.artifact_ref_id is None:
            raise ValueError("Every review submission must retain one accepted candidate snapshot.")
        attempt_id = AttemptId(str(receipt.subject_id))
        attempt = attempts.get(attempt_id)
        reference = references.get(receipt.artifact_ref_id)
        encoded = artifact_bytes.get(receipt.artifact_ref_id)
        if attempt is not None and reference is not None and receipt.artifact_ref_id in purged:
            linked.add(reference.artifact_ref_id)
            continue
        if attempt is None or reference is None or encoded is None:
            raise ValueError("Candidate snapshot history is missing its attempt, reference, or verified bytes.")
        try:
            historical_snapshot = read_retired_candidate_snapshot(encoded)
        except (msgspec.DecodeError, ValueError) as error:
            raise ValueError(f"Retired patch-only snapshot is invalid: {error}") from error
        if historical_snapshot is not None:
            archive = archived.get(attempt_id)
            if (
                receipt.input_schema != "pinboard-candidate-snapshot/v1"
                or historical_snapshot.attempt_id != str(attempt_id)
                or historical_snapshot.item_id != str(attempt.item_id)
                or historical_snapshot.recorded_at != receipt.committed_at.isoformat()
                or attempt.state != work_models.AttemptState.DONE
                or archive is None
                or archive.attempt_id != str(attempt_id)
                or archive.item_id != str(attempt.item_id)
                or not any(value.artifact_ref_id == int(reference.artifact_ref_id) for value in archive.sources)
                or not any(value.history_id == int(receipt.history_id) for value in archive.receipts)
            ):
                raise ValueError("Retired patch-only snapshot lacks its exact verified terminal archive closure.")
            linked.add(reference.artifact_ref_id)
            continue
        current = (
            attempt.candidate_recorded_at == receipt.committed_at
            and attempt.candidate_revision is not None
            and reference.key
            == candidate_snapshot_artifact_key(
                str(attempt.attempt_id), attempt.candidate_revision, receipt.committed_at.isoformat()
            )
        )
        context = query_models.CandidateSnapshotContextFacts(
            attempt.attempt_id,
            attempt.item_id,
            attempt.state if current else work_models.AttemptState.ACTIVE,
            attempt.branch,
            attempt.base_revision,
            attempt.candidate_revision if current else None,
            attempt.candidate_recorded_at if current else None,
            receipt,
            reference,
        )
        verified.append(verify_candidate_snapshot_context(context, None, encoded))
    for attempt in state.lifecycle.attempts:
        if _has_live_protected_candidate(attempt.state, attempt.candidate_revision) and not any(
            evidence.snapshot.attempt_id == str(attempt.attempt_id)
            and evidence.receipt.committed_at == attempt.candidate_recorded_at
            and evidence.snapshot.candidate == attempt.candidate_revision
            for evidence in verified
        ):
            raise ValueError("A live review attempt lacks its exact accepted candidate snapshot.")
    linked.update(evidence.reference.artifact_ref_id for evidence in verified)
    if any(
        reference.kind == work_models.ArtifactKind.EVIDENCE
        and "-candidate-snapshot-" in reference.key
        and reference.artifact_ref_id not in linked
        for reference in state.artifact_references
    ):
        raise ValueError("An accepted candidate snapshot is not linked from review history.")
    return tuple(verified)
