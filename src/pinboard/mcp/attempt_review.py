"""Read the review evidence that selects an MCP attempt continuation."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import assert_never

from pinboard.adapters import dispatch_operations, dispatch_recovery, review_operations
from pinboard.adapters.files.errors import ArtifactError, RootError
from pinboard.application import queries, query_models, work_brief_models, work_briefs
from pinboard.application.ports import EvidenceSelectionSnapshot, WorkStore
from pinboard.domain import authority_models, decision_models, work_models
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import contracts


def current_candidate_review(
    store: EvidenceSelectionSnapshot,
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
    current = None if subject is None else review_operations.read_ready_record(store, store, subject)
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
    store: EvidenceSelectionSnapshot, context: query_models.NonterminalAttemptContextFacts, now: datetime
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
    return worker, review_operations.applicable_continued_review(store, store, context, continued) is not None


def dispatch_guidance(store: WorkStore, attempt_id: AttemptId, source_checkout: Path) -> str:
    with store.evidence_snapshot() as snapshot:
        attempt = snapshot.read_attempt_context(attempt_id)
        if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
            return "Reinspect the attempt with pinboard_attempt_inspect before dispatch."
        try:
            brief = work_briefs.decode_canonical_accepted_brief(snapshot.read(attempt.brief_reference))
        except ArtifactError as error:
            return f"Verify the accepted brief before dispatch. {error}"
        if isinstance(brief, work_brief_models.WorkBriefFailure):
            return brief.message
        if isinstance(brief, work_brief_models.SmallWorkBrief):
            return "The small brief is delivered inline under attempt authority."
        if (failure := queries.validate_attempt_brief_identity(attempt, brief)) is not None:
            return failure.message
        round_ = dispatch_recovery.classify_review_event(dispatch_recovery.latest_review_event(snapshot, attempt))
        return _selected_dispatch_guidance(snapshot, source_checkout, attempt, brief, round_)


def _selected_dispatch_guidance(
    snapshot: EvidenceSelectionSnapshot,
    source_checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    round_: dispatch_recovery.ReturnRound,
) -> str:
    match round_:
        case dispatch_recovery.CurrentReturn(history_id=history_id):
            prefix = f"Return {history_id} is current. "
        case dispatch_recovery.HistoricalReturn(history_id=history_id):
            prefix = f"Return {history_id} is historical after rebind. "
        case dispatch_recovery.NoReturn():
            prefix = ""
        case _ as unreachable:
            assert_never(unreachable)
    try:
        route = dispatch_operations.observe_dispatch_route(snapshot, source_checkout, attempt, brief, round_)
    except ArtifactError as error:
        return f"{prefix}Verify the accepted brief review evidence before dispatch. {error}"
    except (OSError, ValueError, RootError) as error:
        return f"{prefix}Select a readable Git checkout on the bound branch '{brief.branch}'. {error}"
    if isinstance(route, dispatch_recovery.DispatchPrerequisite):
        prefix += "".join(
            f"{mismatch.field} expected '{mismatch.expected}', observed '{mismatch.observed}'. "
            for mismatch in route.mismatches
        )
    return prefix + route.guidance


def with_dispatch_guidance(
    continuation: query_models.NonterminalAttemptContinuation,
    snapshot: EvidenceSelectionSnapshot,
    source_checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
) -> query_models.NonterminalAttemptContinuation:
    if (
        isinstance(continuation, query_models.ActiveAttemptContinuation)
        and isinstance(continuation.next_operation.action, decision_models.DispatchAction)
        and isinstance(brief, work_brief_models.WorkBrief)
    ):
        round_ = dispatch_recovery.classify_review_event(dispatch_recovery.latest_review_event(snapshot, attempt))
        if isinstance(round_, dispatch_recovery.NoReturn):
            return replace(
                continuation,
                next_operation=replace(
                    continuation.next_operation,
                    condition=_selected_dispatch_guidance(snapshot, source_checkout, attempt, brief, round_),
                ),
            )
    return continuation
