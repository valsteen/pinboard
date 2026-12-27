"""Read the review evidence that selects an MCP attempt continuation."""

from datetime import datetime
from pathlib import Path

from pinboard.adapters import dispatch_operations, dispatch_recovery, review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import ArtifactError, RootError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.root import observe_checkout_identity, resolve_source_checkout_root
from pinboard.application import query_models, work_brief_models, work_briefs
from pinboard.application.ports import WorkStore
from pinboard.domain import authority_models, decision_models, work_models
from pinboard.domain.identifiers import AttemptId, HistoryId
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
    return worker, review_operations.applicable_continued_review(store, artifacts, context, continued) is not None


def dispatch_guidance(
    store: WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId, project_root: Path
) -> str:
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
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return "The small brief is delivered inline under attempt authority."
    event = dispatch_recovery.latest_review_event(store, attempt)
    cross_boundary = isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    if event is not None and event.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION:
        return_id = event.receipt.history_id
        if not event.rebound_since:
            guidance = _current_correction_guidance(store, artifacts, attempt_id, return_id, brief, project_root)
            return f"Return {return_id} is current. {guidance}"
        if cross_boundary:
            guidance = _replacement_guidance(project_root, brief.branch)
            return f"Return {return_id} is historical after rebind. {guidance}"
        return (
            f"Return {return_id} is historical after rebind. Read pinboard_return_context selection.kind "
            "'historical' for provenance, then use pinboard_dispatch dispatch.kind 'ordinary'."
        )
    route = attempt.work_item.route_facts
    if (
        cross_boundary
        and (route is None or route.size_class.requires_cross_boundary_brief_review)
        and attempt.brief_review_binding is None
    ):
        return "Use pinboard_brief_review operation 'status', then pinboard_dispatch dispatch.kind 'reviewed'."
    return "Use pinboard_dispatch dispatch.kind 'ordinary'."


def _replacement_guidance(project_root: Path, expected_branch: str) -> str:
    try:
        branch, _ = observe_checkout_identity(resolve_source_checkout_root(project_root))
    except (OSError, ValueError, RootError) as error:
        return f"Select a readable Git checkout on the bound branch '{expected_branch}'. {error}"
    mismatch = dispatch_recovery.replacement_checkout_mismatch(expected_branch, branch)
    if mismatch is not None:
        return dispatch_recovery.replacement_checkout_guidance(mismatch, dispatch_recovery.REPLACEMENT)
    return dispatch_recovery.REPLACEMENT


def _current_correction_guidance(
    store: WorkStore,
    artifacts: ArtifactRepository,
    attempt_id: AttemptId,
    history_id: HistoryId,
    brief: work_brief_models.WorkBrief,
    project_root: Path,
) -> str:
    returned = dispatch_operations.read_returned_evidence(store, artifacts, attempt_id, history_id)
    if isinstance(returned, dispatch_operations.CorrectionReadFailure):
        return returned.message
    try:
        branch, head = observe_checkout_identity(resolve_source_checkout_root(project_root))
    except (OSError, ValueError, RootError) as error:
        return f"Select a readable Git checkout for the attempted correction. {error}"
    mismatches = dispatch_recovery.lineage_mismatches(brief, returned.snapshot, branch, head, "checkout_head")
    facts = " ".join(
        f"{mismatch.field} expected '{mismatch.expected}', observed '{mismatch.observed}'." for mismatch in mismatches
    )
    return (facts + " " if facts else "") + dispatch_recovery.correction_guidance(mismatches)
