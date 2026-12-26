"""Read the review evidence that selects an MCP attempt continuation."""

from datetime import datetime

from pinboard.adapters import dispatch_recovery, review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import ArtifactError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.application import query_models, work_brief_models, work_briefs
from pinboard.application.ports import WorkStore
from pinboard.domain import authority_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import contracts


def current_candidate_review(
    durable: DurableRoots,
    store: WorkStore,
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
    result: contracts.EvidenceReference,
    review: contracts.EvidenceReference,
) -> tuple[review_operations.CurrentCandidateReview | None, contracts.CandidateReviewReference]:
    if not (
        context.state == work_models.AttemptState.REVIEW
        and context.candidate_revision is not None
        and isinstance(result, contracts.EvidencePresent)
        and isinstance(review, contracts.EvidencePresent)
    ):
        return None, contracts.CandidateReviewAbsent()
    snapshot = store.read_candidate_snapshot_context(AttemptId(context.attempt_id))
    subject = review_operations.ready_record_subject(
        brief,
        context.candidate_revision,
        None if snapshot is None else snapshot.reference,
        context.brief_reference,
        review_operations.AttemptEvidenceDigests(result.sha256, review.sha256),
    )
    current = (
        None if subject is None else review_operations.read_ready_record(store, ArtifactRepository(durable), subject)
    )
    if current is None:
        return None, contracts.CandidateReviewAbsent()
    reference = current.reference
    return current, contracts.CandidateReviewPresent(
        int(reference.artifact_ref_id),
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
    )


def active_routing(
    store: WorkStore, artifacts: ArtifactRepository, context: query_models.NonterminalAttemptContextFacts, now: datetime
) -> tuple[bool, bool]:
    """Report live worker authority and applicable continued review for this active attempt."""
    if context.state != work_models.AttemptState.ACTIVE or context.checkpoint_requires_rebind:
        return False, False
    authority, continued = store.read_active_routing(context)
    worker = (
        authority is not None
        and authority.status == authority_models.AttemptLeaseStatus.ACTIVE
        and authority.expires_at > now
    )
    if continued is None or continued.ready_review is None:
        return worker, False
    verified = review_operations.verify_commissioned_ready_review_by_id(
        store, artifacts, attempt_id=context.attempt_id, review_ref_id=continued.ready_review.artifact_ref_id
    )
    return worker, (
        not isinstance(verified, DecisionFailure)
        and verified.brief_reference.artifact_ref_id == context.brief_artifact_ref_id
        and verified.snapshot_reference == continued.snapshot.reference
        and review_operations.continued_candidate_matches(continued, verified.review.candidate)
    )


def dispatch_guidance(store: WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId) -> str:
    attempt = store.read_attempt_context(attempt_id)
    if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
        return "Reinspect the attempt with pinboard_attempt_inspect before dispatch."
    try:
        brief = work_briefs.decode_canonical_accepted_brief(artifacts.read(attempt.brief_reference))
    except ArtifactError as error:
        return f"Verify the accepted brief before dispatch. {error}"
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief.message
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return "Rebind a current brief before dispatch."
    return dispatch_recovery.discovery_guidance(dispatch_recovery.latest_review_event(store, attempt), attempt, brief)
