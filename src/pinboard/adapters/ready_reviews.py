"""Select the exact ready record and verify an early-continuation review commission."""

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from pinboard.adapters import early_continuations
from pinboard.application import dispatch_models, ports, stored_state, work_brief_models, work_briefs
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.application.artifacts import BriefArtifactRef
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId


@dataclass(frozen=True, slots=True)
class CurrentCandidateReview:
    reference: stored_state.ArtifactReference
    review: work_brief_models.CandidateReview
    early_continuation: work_models.ObservedEarlyContinuation | None


def _commissioned_prompt_reference(
    store: ports.EvidenceSelectionFacts, subject: dispatch_models.ReviewerPromptSubject, reviewer_prompt_sha256: str
) -> stored_state.ArtifactReference | None:
    reference = store.read_artifact_reference(
        work_models.ArtifactKind.EVIDENCE, dispatch_models.agent_prompt_key(subject, reviewer_prompt_sha256), 1
    )
    return None if reference is None or reference.content_sha256 != reviewer_prompt_sha256 else reference


@dataclass(frozen=True, slots=True)
class AttemptEvidenceDigests:
    """SHA-256 digests of an attempt's current result.md and review.md; None for an absent or unreadable file."""

    result_sha256: str | None
    review_sha256: str | None


def _evidence_digest(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def read_attempt_evidence_digests(work_root: Path, attempt_id: AttemptId) -> AttemptEvidenceDigests:
    attempt_root = work_root / "attempts" / str(attempt_id)
    return AttemptEvidenceDigests(
        _evidence_digest(attempt_root / "result.md"), _evidence_digest(attempt_root / "review.md")
    )


@dataclass(frozen=True, slots=True)
class ReadyRecordSubject:
    """The exact current candidate, snapshot, accepted brief, result.md and review.md a ready record must bind."""

    brief: work_brief_models.AcceptedBrief
    candidate_revision: str
    candidate_snapshot: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference
    accepted_brief: stored_state.ArtifactReference | BriefArtifactRef
    result_sha256: str
    review_sha256: str

    @property
    def key(self) -> str:
        return work_briefs.candidate_review_key(
            self.brief.attempt_id,
            self.candidate_revision,
            self.candidate_snapshot.content_sha256,
            self.accepted_brief.content_sha256,
            self.result_sha256,
            self.review_sha256,
        )


def ready_record_subject(
    brief: work_brief_models.AcceptedBrief,
    candidate_revision: str | None,
    candidate_snapshot: stored_state.ArtifactReference | None,
    accepted_brief: stored_state.ArtifactReference | BriefArtifactRef,
    evidence: AttemptEvidenceDigests,
) -> ReadyRecordSubject | None:
    """Name the ready record a review-state attempt can have, or None when its candidate or evidence is absent."""

    if (
        candidate_revision is None
        or candidate_snapshot is None
        or evidence.result_sha256 is None
        or evidence.review_sha256 is None
    ):
        return None
    return ReadyRecordSubject(
        brief, candidate_revision, candidate_snapshot, accepted_brief, evidence.result_sha256, evidence.review_sha256
    )


def verify_ready_record(
    subject: ReadyRecordSubject,
    reference: stored_state.ArtifactReference | None,
    artifacts: ArtifactReader,
) -> CurrentCandidateReview | None:
    """Decide whether the keyed reference is a valid ready record for the subject; reading its bytes may raise."""

    if reference is None:
        return None
    review = work_briefs.decode_canonical_candidate_review(artifacts.read(reference))
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return None
    failure = work_briefs.validate_candidate_review(
        review,
        brief=subject.brief,
        candidate=subject.candidate_revision,
        candidate_snapshot=subject.candidate_snapshot,
        accepted_brief=subject.accepted_brief,
        result_sha256=subject.result_sha256,
        review_sha256=subject.review_sha256,
    )
    return None if failure is not None else CurrentCandidateReview(reference, review, None)


def read_ready_record(
    store: ports.EvidenceSelectionFacts, artifacts: ArtifactReader, subject: ReadyRecordSubject
) -> CurrentCandidateReview | None:
    ready = verify_ready_record(
        subject, store.read_artifact_reference(work_models.ArtifactKind.EVIDENCE, subject.key, 1), artifacts
    )
    if ready is None:
        return None
    brief_ref = subject.accepted_brief
    if isinstance(brief_ref, BriefArtifactRef):
        brief_ref = store.read_artifact_reference(work_models.ArtifactKind.BRIEF, brief_ref.key, brief_ref.revision)
    if brief_ref is None:
        return None
    early = store.read_early_continuation(
        AttemptId(subject.brief.attempt_id),
        brief_ref.artifact_ref_id,
        subject.brief.base_revision,
        snapshot_ref_id=subject.candidate_snapshot.artifact_ref_id,
    )
    if early is not None:
        identity = dispatch_models.ReviewerPromptSubject(
            ready.review.attempt_id,
            ready.review.candidate,
            ready.review.candidate_snapshot.content_sha256,
            ready.review.accepted_brief.content_sha256,
            ready.review.result_sha256,
        )
        prompt = _commissioned_prompt_reference(store, identity, ready.review.reviewer_prompt_sha256)
        if prompt is None or not early_continuations.commission_covers(artifacts.read(prompt), early):
            return None
    return replace(ready, early_continuation=early)
