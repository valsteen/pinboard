"""Verify the SQLite brief and readiness evidence displayed by item status and board views."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pinboard.adapters.files.errors import ArtifactError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.ready_reviews import (
    ReadyRecordSubject,
    read_attempt_evidence_digests,
    read_ready_record,
    ready_record_subject,
    verify_ready_record,
)
from pinboard.application import ports, query_models, stored_state, work_brief_models, work_briefs
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId


def read_current_brief(
    attempt: work_briefs.AttemptBriefIdentity,
    reference: stored_state.ArtifactReference,
    artifacts: ArtifactReader,
) -> work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure:
    """Read, decode and identity-check one open attempt's current brief; an unreadable artifact is a failure."""

    try:
        return work_briefs.decode_attempt_brief(attempt, reference, artifacts)
    except ArtifactError as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.BRIEF_INVALID,
            f"Live attempt '{attempt.attempt_id}' accepted brief could not be read: {error}",
        )


@dataclass(frozen=True, slots=True)
class AttemptStatusArtifactReader:
    """Read item status's current brief and the ready record of the current candidate, brief and evidence."""

    durable: DurableRoots
    store: ports.EvidenceSelectionFacts
    artifacts: ArtifactReader

    def read_attempt_brief(
        self, attempt: query_models.ItemStatusAttemptFacts
    ) -> work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure:
        return read_current_brief(attempt, attempt.brief_reference, self.artifacts)

    def read_ready_candidate_review(
        self, attempt: query_models.ItemStatusAttemptFacts, brief: work_brief_models.AcceptedBrief
    ) -> query_models.ReadyCandidateReview | None:
        if (
            attempt.state not in {work_models.AttemptState.REVIEW, work_models.AttemptState.PAUSED}
            or attempt.candidate_revision is None
        ):
            return None
        artifacts = self.artifacts
        try:
            snapshot = self.store.read_candidate_snapshot_context(attempt.attempt_id)
            subject = ready_record_subject(
                brief,
                attempt.candidate_revision,
                None if snapshot is None else snapshot.reference,
                attempt.brief_reference,
                read_attempt_evidence_digests(self.durable.work_root, attempt.attempt_id),
            )
            current = None if subject is None else read_ready_record(self.store, artifacts, subject)
        except ArtifactError:
            return None
        if current is None:
            return None
        early = current.early_continuation
        return query_models.ReadyCandidateReview(
            attempt.candidate_revision, current.reference, None if early is None else early.landing.followup_preimage
        )


def _board_ready_record(
    subject: ReadyRecordSubject | None,
    references: Mapping[str, stored_state.ArtifactReference],
    artifacts: ArtifactReader,
) -> query_models.ReadyRecordAcceptance | None:
    if subject is None:
        return None
    try:
        current = verify_ready_record(subject, references.get(subject.key), artifacts)
    except ArtifactError:
        return None
    return None if current is None else query_models.ReadyRecordAcceptance(current.reference.created_at)


def read_board_history(
    durable: DurableRoots,
    references: ports.CandidateReviewReferenceReader,
    records: query_models.BoardRecords,
    read_artifacts: Callable[[tuple[stored_state.ArtifactReference, ...]], ArtifactReader],
) -> query_models.BoardHistoryFacts:
    """Decode selected briefs and exact reviews in one snapshot, preserving each card's independent failure."""

    artifacts = read_artifacts(tuple(attempt.brief_reference for attempt in records.attempts))
    briefs = {
        attempt.attempt_id: read_current_brief(attempt, attempt.brief_reference, artifacts)
        for attempt in records.attempts
    }
    subjects: dict[AttemptId, ReadyRecordSubject] = {}
    for attempt in records.attempts:
        brief = briefs[attempt.attempt_id]
        if attempt.state != work_models.AttemptState.REVIEW or isinstance(brief, work_brief_models.WorkBriefFailure):
            continue
        subject = ready_record_subject(
            brief,
            attempt.candidate_revision,
            attempt.candidate_snapshot,
            attempt.brief_reference,
            read_attempt_evidence_digests(durable.work_root, attempt.attempt_id),
        )
        if subject is not None:
            subjects[attempt.attempt_id] = subject
    keyed = references.read_candidate_review_references(tuple(subject.key for subject in subjects.values()))
    ready_artifacts = read_artifacts(tuple(keyed.values()))
    return query_models.BoardHistoryFacts(
        tuple(
            query_models.BoardAttemptFacts(
                attempt,
                briefs[attempt.attempt_id],
                _board_ready_record(subjects.get(attempt.attempt_id), keyed, ready_artifacts),
            )
            for attempt in records.attempts
        ),
        records.definition_histories,
    )
