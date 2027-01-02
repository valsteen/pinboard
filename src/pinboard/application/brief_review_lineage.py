"""Verify initial brief-review scope against immutable, receipt-linked base-sync evidence."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, assert_never

import msgspec

from pinboard.application import (
    agreed_work,
    artifact_identity,
    base_advances,
    ports,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId

type _Pin = work_brief_models.ReviewArtifactPin
type _Failure = work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure
type _ReadBytes = Callable[[stored_state.ArtifactReference], bytes | None]
EVIDENCE_KEY_PREFIX = "base-sync-brief-review-"


class BaseSyncReviewMove(msgspec.Struct, tag="base-move", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    previous_base_revision: work_brief_models.NonEmptyLine
    previous_commit: work_models.GitCommitId
    accepted_commit: work_models.GitCommitId


class BaseSyncReviewCorrection(
    msgspec.Struct, tag="same-base-correction", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    prior_witness: _Pin
    corrected_brief: _Pin
    negative_review: _Pin
    base_commit: work_models.GitCommitId


class BaseSyncReviewEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-base-sync-brief-review-evidence/v1"]
    attempt_id: work_brief_models.KebabId
    replacement_brief: _Pin
    prior_brief: _Pin
    prior_review: _Pin
    reviewed_brief: _Pin
    binding_kind: work_models.BriefReviewBindingKind
    origin: BaseSyncReviewMove | BaseSyncReviewCorrection


@dataclass(frozen=True, slots=True)
class FullReviewScope:
    pass


@dataclass(frozen=True, slots=True)
class DeltaReviewScope:
    prior_brief: _Pin
    prior_review: _Pin
    carried_authority_ids: tuple[str, ...]
    changed_authorities: tuple[work_brief_models.ReviewedAuthority, ...]


type ReviewScope = FullReviewScope | DeltaReviewScope


@dataclass(frozen=True, slots=True)
class ReviewScopeMismatch:
    expected: ReviewScope


class LineageFacts(Protocol):
    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None: ...

    def read_artifact_reference_by_id(
        self, artifact_ref_id: ArtifactRefId
    ) -> stored_state.ArtifactReference | None: ...

    def read_rebind_evidence_receipt(
        self, reference: stored_state.ArtifactReference
    ) -> stored_state.StoredTransitionReceipt | None: ...

    def has_review_ancestor(self, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId) -> bool: ...


class LineageSnapshot(LineageFacts, Protocol):
    def read(self, reference: stored_state.ArtifactReference) -> bytes | None: ...


@dataclass(frozen=True, slots=True)
class LoadedLineage:
    """The same keyed reads over an already loaded validate/export snapshot."""

    references: Mapping[ArtifactRefId, stored_state.ArtifactReference]
    evidence_by_key: Mapping[str, stored_state.ArtifactReference]
    receipts: Mapping[ArtifactRefId, stored_state.StoredTransitionReceipt]
    derivations: Mapping[ArtifactRefId, work_models.BriefDerivation]
    read_bytes: _ReadBytes

    @classmethod
    def from_snapshot(
        cls,
        references: tuple[stored_state.ArtifactReference, ...],
        receipts: tuple[stored_state.StoredTransitionReceipt, ...],
        derivations: tuple[work_models.BriefDerivation, ...],
        artifact_bytes: Mapping[ArtifactRefId, bytes],
    ) -> LoadedLineage:
        return cls.from_selected(references, receipts, derivations, lambda ref: artifact_bytes.get(ref.artifact_ref_id))

    @classmethod
    def from_selected(
        cls,
        references: tuple[stored_state.ArtifactReference, ...],
        receipts: tuple[stored_state.StoredTransitionReceipt, ...],
        derivations: tuple[work_models.BriefDerivation, ...],
        read_bytes: _ReadBytes,
    ) -> LoadedLineage:
        return cls(
            {value.artifact_ref_id: value for value in references},
            {
                value.key: value
                for value in references
                if value.kind == work_models.ArtifactKind.EVIDENCE
                and value.revision == 1
                and value.key.startswith(EVIDENCE_KEY_PREFIX)
            },
            {
                value.artifact_ref_id: value
                for value in receipts
                if value.artifact_ref_id is not None and value.action_kind == decision_models.ActionKind.REBIND_ATTEMPT
            },
            {value.brief_artifact_ref_id: value for value in derivations},
            read_bytes,
        )

    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None:
        if kind == work_models.ArtifactKind.EVIDENCE and revision == 1:
            return self.evidence_by_key.get(key)
        return None

    def read_artifact_reference_by_id(self, artifact_ref_id: ArtifactRefId) -> stored_state.ArtifactReference | None:
        return self.references.get(artifact_ref_id)

    def read_rebind_evidence_receipt(
        self, reference: stored_state.ArtifactReference
    ) -> stored_state.StoredTransitionReceipt | None:
        return self.receipts.get(reference.artifact_ref_id)

    def has_review_ancestor(self, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId) -> bool:
        visited: set[ArtifactRefId] = set()
        current = brief_ref_id
        while current not in visited:
            if current == ancestor_ref_id:
                return True
            visited.add(current)
            derivation = self.derivations.get(current)
            reference = self.references.get(current)
            parent = None if derivation is None else self.references.get(derivation.parent_brief_artifact_ref_id)
            if (
                reference is None
                or parent is None
                or parent.accepted_revision >= reference.accepted_revision
                or parent.key != reference.key
            ):
                return False
            current = parent.artifact_ref_id
        return False

    def read(self, reference: stored_state.ArtifactReference) -> bytes | None:
        return self.read_bytes(reference)


@dataclass(frozen=True, slots=True)
class VerifiedBoundReview:
    reference: stored_state.ArtifactReference
    reviewed_brief_reference: stored_state.ArtifactReference
    reviewed_brief: work_brief_models.WorkBrief
    review: work_brief_models.ReadyWorkBriefReview


type VerifyBoundReview = Callable[
    [stored_state.ArtifactReference, work_brief_models.WorkBrief, work_models.BriefReviewBinding],
    VerifiedBoundReview | _Failure,
]


@dataclass(frozen=True, slots=True)
class _PriorReview:
    scope: DeltaReviewScope
    review: VerifiedBoundReview


def evidence_key(brief_ref_id: ArtifactRefId) -> str:
    return f"{EVIDENCE_KEY_PREFIX}{brief_ref_id}"


def pin(
    reference: stored_state.ArtifactReference
    | stored_state.BriefArtifactReference
    | stored_state.EvidenceArtifactReference,
) -> _Pin:
    return work_brief_models.ReviewArtifactPin(reference.artifact_ref_id, reference.content_sha256)


def encode_witness(witness: BaseSyncReviewEvidence) -> bytes:
    return msgspec.json.encode(witness, order="sorted") + b"\n"


def _invalid(message: str) -> work_brief_models.WorkBriefFailure:
    return work_brief_models.WorkBriefFailure(work_brief_models.WorkBriefErrorCode.REVIEW_INVALID, message)


def _own_source(reference: stored_state.ArtifactReference, attempt_id: AttemptId) -> bool:
    return artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE) in reference.owners


def _pinned_reference(
    facts: LineageFacts, selected: _Pin, kind: work_models.ArtifactKind, attempt_id: AttemptId
) -> stored_state.ArtifactReference | None:
    reference = facts.read_artifact_reference_by_id(selected.artifact_ref_id)
    if (
        reference is None
        or reference.kind != kind
        or pin(reference) != selected
        or not _own_source(reference, attempt_id)
    ):
        return None
    return reference


def _read_brief(read: _ReadBytes, reference: stored_state.ArtifactReference) -> work_brief_models.WorkBrief | None:
    payload = read(reference)
    if payload is None:
        return None
    brief = work_briefs.decode_canonical_accepted_brief(payload)
    if not isinstance(brief, work_brief_models.WorkBrief):
        return None
    if brief.artifact_revision != reference.revision or brief.attempt_id != reference.key:
        return None
    return brief


def _witness_receipt(
    facts: LineageFacts,
    read: _ReadBytes,
    reference: stored_state.ArtifactReference,
    brief_reference: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> BaseSyncReviewEvidence | None:
    receipt = facts.read_rebind_evidence_receipt(reference)
    if (
        reference.kind != work_models.ArtifactKind.EVIDENCE
        or reference.key != evidence_key(brief_reference.artifact_ref_id)
        or reference.revision != 1
        or not _own_source(reference, AttemptId(brief.attempt_id))
        or receipt is None
        or receipt.subject_id != brief.attempt_id
        or receipt.action_kind != decision_models.ActionKind.REBIND_ATTEMPT
        or receipt.input_schema != base_advances.REBIND_RECEIPT_SCHEMA
        or receipt.artifact_ref_id != reference.artifact_ref_id
        or receipt.project_revision != reference.accepted_revision
        or brief_reference.accepted_revision >= receipt.project_revision
    ):
        return None
    raw = read(reference)
    if raw is None:
        return None
    try:
        witness = msgspec.json.decode(raw, type=BaseSyncReviewEvidence)
        binding = base_advances.decode_rebind_receipt(receipt.input_payload)
        outcome = msgspec.json.decode(bytes(receipt.outcome_payload), type=history.TransitionReceiptOutcome)
    except msgspec.DecodeError:
        return None
    commits = binding.commit_ids
    if (
        raw != encode_witness(witness)
        or witness.attempt_id != brief.attempt_id
        or witness.replacement_brief != pin(brief_reference)
        or binding.brief_artifact_ref_id != brief_reference.artifact_ref_id
        or binding.accepted_base_revision != brief.base_revision
        or commits is None
    ):
        return None
    match witness.origin:
        case BaseSyncReviewMove(previous_base_revision=base, previous_commit=previous, accepted_commit=accepted):
            if (
                previous == accepted
                or binding.previous_base_revision != base
                or (commits.previous, commits.accepted) != (previous, accepted)
                or outcome.candidate is None
            ):
                return None
        case BaseSyncReviewCorrection(base_commit=base):
            if (
                (commits.previous, commits.accepted) != (base, base)
                or binding.previous_base_revision != binding.accepted_base_revision
                or outcome.candidate is not None
            ):
                return None
        case _ as unreachable:
            assert_never(unreachable)
    return witness


def _checkpoint_contracts(
    checkpoint: work_brief_models.CrossBoundaryCheckpoint,
) -> tuple[
    work_brief_models.ArchitectureImpact,
    tuple[work_brief_models.ContractRecord, ...],
    work_brief_models.LifecyclePartition,
    tuple[work_brief_models.VerificationRecord, ...],
]:
    return checkpoint.architecture_impact, checkpoint.contracts, checkpoint.lifecycle_partition, checkpoint.verification


def partition_review_scope(
    previous: work_brief_models.WorkBrief,
    replacement: work_brief_models.WorkBrief,
    prior_brief: _Pin,
    prior_review: _Pin,
) -> ReviewScope:
    """Compare exact contracts and coverage before reusing a verified prior review."""
    before, after = previous.checkpoint, replacement.checkpoint
    if (
        not isinstance(before, work_brief_models.CrossBoundaryCheckpoint)
        or not isinstance(after, work_brief_models.CrossBoundaryCheckpoint)
        or agreed_work.changed_agreed_work(previous, replacement)
        or _checkpoint_contracts(before) != _checkpoint_contracts(after)
    ):
        return FullReviewScope()
    original = {authority.authority_id: authority for authority in before.reviewed_authorities}
    updated = {authority.authority_id: authority for authority in after.reviewed_authorities}
    if not original.keys() <= updated.keys():
        return FullReviewScope()
    # Existing coverage is a contract, including its owner, counterexample and consumer.
    if before.coverage != tuple(record for record in after.coverage if record.authority_id in original):
        return FullReviewScope()
    carried = tuple(
        authority.authority_id
        for authority in after.reviewed_authorities
        if original.get(authority.authority_id) == authority
    )
    changed = tuple(authority for authority in after.reviewed_authorities if authority.authority_id not in carried)
    if not carried or not changed:
        return FullReviewScope()
    return DeltaReviewScope(prior_brief, prior_review, carried, changed)


def _origin_base_commit(origin: BaseSyncReviewMove | BaseSyncReviewCorrection) -> work_models.GitCommitId:
    match origin:
        case BaseSyncReviewMove(accepted_commit=commit) | BaseSyncReviewCorrection(base_commit=commit):
            return commit
        case _ as unreachable:
            assert_never(unreachable)


def _read_origin(
    facts: LineageFacts,
    read: _ReadBytes,
    reference: stored_state.ArtifactReference,
    brief_reference: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> BaseSyncReviewEvidence | None:
    """Trace corrected witnesses back to a strictly earlier move without consulting mutable review bindings."""
    witness = _witness_receipt(facts, read, reference, brief_reference, brief)
    if witness is None:
        return None
    original = witness
    current_ref = reference
    current_brief = brief
    while True:
        origin = witness.origin
        match origin:
            case BaseSyncReviewMove():
                return original
            case BaseSyncReviewCorrection():
                pass
            case _ as unreachable:
                assert_never(unreachable)
        prior_ref = _pinned_reference(
            facts, origin.prior_witness, work_models.ArtifactKind.EVIDENCE, AttemptId(brief.attempt_id)
        )
        negative = _pinned_reference(
            facts, origin.negative_review, work_models.ArtifactKind.EVIDENCE, AttemptId(brief.attempt_id)
        )
        if (
            prior_ref is None
            or negative is None
            or not prior_ref.accepted_revision < negative.accepted_revision < current_ref.accepted_revision
        ):
            return None
        previous_ref = _pinned_reference(
            facts, origin.corrected_brief, work_models.ArtifactKind.BRIEF, AttemptId(brief.attempt_id)
        )
        if previous_ref is None:
            return None
        previous = _read_brief(read, previous_ref)
        if previous is None or not isinstance(previous.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
            return None
        prior_witness = _witness_receipt(facts, read, prior_ref, previous_ref, previous)
        if (
            prior_witness is None
            or prior_witness.attempt_id != brief.attempt_id
            or (
                prior_witness.prior_brief,
                prior_witness.prior_review,
                prior_witness.reviewed_brief,
                prior_witness.binding_kind,
            )
            != (witness.prior_brief, witness.prior_review, witness.reviewed_brief, witness.binding_kind)
            or (previous.base_revision, previous.accepted_scope)
            != (current_brief.base_revision, current_brief.accepted_scope)
        ):
            return None
        if _origin_base_commit(prior_witness.origin) != origin.base_commit:
            return None
        encoded = read(negative)
        if encoded is None or negative.key != work_briefs.needs_correction_review_key(previous, previous.checkpoint):
            return None
        review = work_briefs.decode_canonical_work_brief_review_needs_correction(encoded)
        if isinstance(review, work_brief_models.WorkBriefFailure) or (
            work_briefs.validate_work_brief_review_needs_correction(review, previous, previous.checkpoint) is not None
        ):
            return None
        witness, current_ref, current_brief = prior_witness, prior_ref, previous


def _binding_subject_matches(kind: work_models.BriefReviewBindingKind, same_subject: bool) -> bool:
    match kind:
        case work_models.BriefReviewBindingKind.DIRECT:
            return same_subject
        case work_models.BriefReviewBindingKind.CARRIED:
            return not same_subject
        case work_models.BriefReviewBindingKind.MIGRATED_CORRECTION:
            return True  # A migrated review may target this brief or its refresh ancestor.
        case _ as unreachable:
            assert_never(unreachable)


def _read_bound(
    facts: LineageFacts,
    read: _ReadBytes,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    reviewed_ref: stored_state.ArtifactReference,
    review_ref: stored_state.ArtifactReference,
    kind: work_models.BriefReviewBindingKind,
) -> VerifiedBoundReview | _Failure:
    same_subject = reviewed_ref.artifact_ref_id == brief_ref.artifact_ref_id
    if not _binding_subject_matches(kind, same_subject):
        return _invalid("The brief-review binding kind disagrees with its reviewed subject.")
    if same_subject:
        reviewed = brief
    else:
        if reviewed_ref.accepted_revision >= brief_ref.accepted_revision or not facts.has_review_ancestor(
            brief_ref.artifact_ref_id, reviewed_ref.artifact_ref_id
        ):
            return _invalid("The carried brief-review binding lacks refresh-base ancestry.")
        reviewed = _read_brief(read, reviewed_ref)
        if reviewed is None:
            return _invalid("The reviewed ancestor brief for this carried review is invalid.")
        if (reviewed.attempt_id, reviewed.item_id, reviewed.accepted_scope) != (
            brief.attempt_id,
            brief.item_id,
            brief.accepted_scope,
        ):
            return _invalid("The carried brief-review ancestor belongs to different accepted work.")
    if (failure := work_briefs.validate_carried_brief_review_subject(brief, reviewed)) is not None:
        return failure
    raw = read(review_ref)
    if raw is None:
        return _invalid("The bound ready brief review bytes are absent.")
    review = work_briefs.decode_bound_work_brief_review(raw, kind)
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return review
    attempt = AttemptId(brief.attempt_id)
    match review:
        case work_brief_models.WorkBriefDeltaReview() if not all(
            _own_source(reference, attempt) for reference in (brief_ref, reviewed_ref, review_ref)
        ):
            return _invalid("The delta brief review and its subjects must belong to the same attempt.")
        case work_brief_models.WorkBriefReview() | work_brief_models.WorkBriefDeltaReview():
            return VerifiedBoundReview(review_ref, reviewed_ref, reviewed, review)
        case _ as unreachable:
            assert_never(unreachable)


def _prior_review(
    facts: LineageFacts,
    read: _ReadBytes,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> _PriorReview | None:
    selected = read_witness(facts, read, brief_ref, brief)
    if selected is None:
        return None
    reference, witness = selected
    attempt = AttemptId(brief.attempt_id)
    prior_ref = _pinned_reference(facts, witness.prior_brief, work_models.ArtifactKind.BRIEF, attempt)
    reviewed_ref = _pinned_reference(facts, witness.reviewed_brief, work_models.ArtifactKind.BRIEF, attempt)
    review_ref = _pinned_reference(facts, witness.prior_review, work_models.ArtifactKind.EVIDENCE, attempt)
    if (
        prior_ref is None
        or reviewed_ref is None
        or review_ref is None
        or max(prior_ref.accepted_revision, reviewed_ref.accepted_revision, review_ref.accepted_revision)
        >= reference.accepted_revision
        or prior_ref.artifact_ref_id == brief_ref.artifact_ref_id
        or reviewed_ref.artifact_ref_id == brief_ref.artifact_ref_id
    ):
        return None
    previous = _read_brief(read, prior_ref)
    if previous is None:
        return None
    match witness.origin:
        case BaseSyncReviewMove(previous_base_revision=base):
            if base != previous.base_revision:
                return None
        case BaseSyncReviewCorrection():
            pass
        case _ as unreachable:
            assert_never(unreachable)
    match partition_review_scope(previous, brief, witness.prior_brief, witness.prior_review):
        case FullReviewScope():
            return None
        case DeltaReviewScope() as scope:
            bound = _read_bound(facts, read, prior_ref, previous, reviewed_ref, review_ref, witness.binding_kind)
            return _PriorReview(scope, bound) if isinstance(bound, VerifiedBoundReview) else None
        case _ as unreachable:
            assert_never(unreachable)


def read_witness(
    facts: LineageFacts,
    read: _ReadBytes,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> tuple[stored_state.ArtifactReference, BaseSyncReviewEvidence] | None:
    reference = facts.read_artifact_reference(
        work_models.ArtifactKind.EVIDENCE, evidence_key(brief_ref.artifact_ref_id), 1
    )
    if reference is None:
        return None
    witness = _read_origin(facts, read, reference, brief_ref, brief)
    return None if witness is None else (reference, witness)


def validate_ready_review(
    facts: LineageFacts,
    read: _ReadBytes,
    review: work_brief_models.ReadyWorkBriefReview,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> _Failure | None:
    """Validate every changed partition back to the independently reviewed full root."""
    seen: set[ArtifactRefId] = set()
    while True:
        match review:
            case work_brief_models.WorkBriefReview():
                return work_briefs.validate_work_brief_review(review, brief)
            case work_brief_models.WorkBriefDeltaReview():
                if brief_ref.artifact_ref_id in seen:
                    return _invalid("Brief-review ancestry is cyclic.")
                seen.add(brief_ref.artifact_ref_id)
                if (failure := work_briefs.validate_ready_review_identity(review, brief)) is not None:
                    return failure
                prior = _prior_review(facts, read, brief_ref, brief)
                if prior is None or (
                    review.prior_brief,
                    review.prior_review,
                    frozenset(review.carried_authority_ids),
                ) != (prior.scope.prior_brief, prior.scope.prior_review, frozenset(prior.scope.carried_authority_ids)):
                    return _invalid(
                        "Delta review does not name its exact verified base-sync predecessor and carried scope."
                    )
                assert isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
                changed = {authority.authority_id for authority in prior.scope.changed_authorities}
                required = tuple(coverage for coverage in brief.checkpoint.coverage if coverage.authority_id in changed)
                if (failure := work_briefs.validate_ready_review_coverage(review.coverage, required)) is not None:
                    return failure
                # The independently reviewed subject may predate the effective, refreshed predecessor.
                predecessor = prior.review.reviewed_brief_reference
                if predecessor.accepted_revision >= brief_ref.accepted_revision:
                    return _invalid("The verified brief-review ancestor is not earlier than the reviewed brief.")
                brief_ref, review, brief = predecessor, prior.review.review, prior.review.reviewed_brief
            case _ as unreachable:
                assert_never(unreachable)


def validate_supplied_review(
    snapshot: ports.EvidenceSelectionSnapshot,
    reference: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.ReadyWorkBriefReview,
    scope: ReviewScope,
) -> _Failure | ReviewScopeMismatch | None:
    match scope, review:
        case FullReviewScope(), work_brief_models.WorkBriefReview():
            return work_briefs.validate_work_brief_review(review, brief)
        case DeltaReviewScope(), work_brief_models.WorkBriefDeltaReview():
            lineage = snapshot.read_review_lineage(AttemptId(brief.attempt_id), reference.artifact_ref_id, bound=None)
            return validate_ready_review(lineage, lineage.read, review, reference, brief)
        case (FullReviewScope(), work_brief_models.WorkBriefDeltaReview()) | (
            DeltaReviewScope(),
            work_brief_models.WorkBriefReview(),
        ):
            return ReviewScopeMismatch(scope)
        case _ as unreachable:
            assert_never(unreachable)


def validate_review_readback(
    review: work_brief_models.ReadyWorkBriefReview,
    brief: work_brief_models.WorkBrief,
    reviewed_brief: work_brief_models.WorkBrief,
) -> _Failure | None:
    """Recheck the read-back review subject after dispatch verified its selected evidence."""
    match review:
        case work_brief_models.WorkBriefReview():
            return work_briefs.validate_work_brief_review(
                review, reviewed_brief
            ) or work_briefs.validate_carried_brief_review_subject(brief, reviewed_brief)
        case work_brief_models.WorkBriefDeltaReview():
            return work_briefs.validate_carried_brief_review_subject(brief, reviewed_brief)
        case _ as unreachable:
            assert_never(unreachable)


def review_scope(
    facts: LineageFacts,
    read: _ReadBytes,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> ReviewScope:
    prior = _prior_review(facts, read, brief_ref, brief)
    if prior is None:
        return FullReviewScope()
    if (
        validate_ready_review(
            facts, read, prior.review.review, prior.review.reviewed_brief_reference, prior.review.reviewed_brief
        )
        is not None
    ):
        return FullReviewScope()
    return prior.scope


def current_review_lineage(
    snapshot: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief_ref: stored_state.ArtifactReference,
) -> LineageSnapshot | None:
    """Select lineage only when the effective rebind names this accepted brief's witness."""
    route = attempt.work_item.route_facts
    if (
        brief_ref.artifact_ref_id != attempt.brief_artifact_ref_id
        or route is None
        or not route.size_class.requires_cross_boundary_brief_review
        or (attempt.work_item.current_definition_revision, attempt.work_item.current_definition_digest)
        != (attempt.accepted_scope_revision, attempt.accepted_scope_digest)
    ):
        return None
    current = snapshot.read_current_rebind_evidence(attempt.attempt_id, int(attempt.subject_revision))
    if current is None:
        return None
    witness_ref = snapshot.read_artifact_reference_by_id(current)
    if witness_ref is None or witness_ref.key != evidence_key(brief_ref.artifact_ref_id):
        return None
    return snapshot.read_review_lineage(attempt.attempt_id, brief_ref.artifact_ref_id, bound=None)


def current_review_scope(
    snapshot: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
) -> ReviewScope:
    lineage = current_review_lineage(snapshot, attempt, brief_ref)
    return FullReviewScope() if lineage is None else review_scope(lineage, lineage.read, brief_ref, brief)


def read_bound_review(
    snapshot: ports.EvidenceSelectionSnapshot,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    binding: work_models.BriefReviewBinding,
) -> VerifiedBoundReview | _Failure:
    lineage = snapshot.read_review_lineage(AttemptId(brief.attempt_id), brief_ref.artifact_ref_id, bound=binding)
    return verify_bound_review(lineage, lineage.read, brief_ref, brief, binding)


def verify_bound_review(
    facts: LineageFacts,
    read: _ReadBytes,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    binding: work_models.BriefReviewBinding,
) -> VerifiedBoundReview | _Failure:
    """Check the selected binding, including a refresh ancestor or immutable delta lineage."""
    attempt = AttemptId(brief.attempt_id)
    if (
        brief_ref.kind != work_models.ArtifactKind.BRIEF
        or binding.attempt_id != attempt
        or binding.brief_artifact_ref_id != brief_ref.artifact_ref_id
    ):
        return _invalid("The review binding names a different brief or attempt.")
    reviewed_ref = facts.read_artifact_reference_by_id(binding.reviewed_brief_artifact_ref_id)
    review_ref = facts.read_artifact_reference_by_id(binding.review_artifact_ref_id)
    if (
        reviewed_ref is None
        or reviewed_ref.kind != work_models.ArtifactKind.BRIEF
        or review_ref is None
        or review_ref.kind != work_models.ArtifactKind.EVIDENCE
    ):
        return _invalid("The bound review or its reviewed brief is absent.")
    bound = _read_bound(facts, read, brief_ref, brief, reviewed_ref, review_ref, binding.binding_kind)
    if not isinstance(bound, VerifiedBoundReview):
        return bound
    return validate_ready_review(facts, read, bound.review, reviewed_ref, bound.reviewed_brief) or bound


def validate_stored_reviews(
    lineage: LoadedLineage,
    bindings: tuple[work_models.BriefReviewBinding, ...],
    purged: frozenset[ArtifactRefId],
) -> work_brief_models.ReviewEvidenceFailure | None:
    """Verify live standalone bindings and witnesses before packages, validation and portable export."""
    for binding in bindings:
        if binding.brief_artifact_ref_id in purged or binding.review_artifact_ref_id in purged:
            continue
        reference = lineage.read_artifact_reference_by_id(binding.brief_artifact_ref_id)
        brief = None if reference is None else _read_brief(lineage.read, reference)
        if reference is None or brief is None:
            return _stored_failure(f"Brief review binding {binding.brief_artifact_ref_id} has no verified brief.")
        bound = verify_bound_review(lineage, lineage.read, reference, brief, binding)
        if not isinstance(bound, VerifiedBoundReview):
            return _stored_failure(f"Brief review binding {reference.artifact_ref_id}: {bound.message}")
    for witness in lineage.evidence_by_key.values():
        if witness.artifact_ref_id in purged:
            continue
        raw = lineage.read(witness)
        try:
            evidence = None if raw is None else msgspec.json.decode(raw, type=BaseSyncReviewEvidence)
        except msgspec.DecodeError:
            evidence = None
        brief_ref = (
            None
            if evidence is None
            else lineage.read_artifact_reference_by_id(evidence.replacement_brief.artifact_ref_id)
        )
        brief = None if brief_ref is None else _read_brief(lineage.read, brief_ref)
        if brief_ref is not None and brief is not None:
            match review_scope(lineage, lineage.read, brief_ref, brief):
                case DeltaReviewScope():
                    continue
                case FullReviewScope():
                    pass
                case _ as unreachable:
                    assert_never(unreachable)
        return _stored_failure(
            f"Base-sync brief review evidence {witness.artifact_ref_id} lacks verified predecessor coverage."
        )
    return None


def _stored_failure(message: str) -> work_brief_models.ReviewEvidenceFailure:
    return work_brief_models.ReviewEvidenceFailure(
        work_brief_models.ReviewEvidenceErrorCode.PACKAGE_PROVENANCE_INVALID, message
    )
