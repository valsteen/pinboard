"""Render candidate review sections for diff shape and base reconciliation."""

from pathlib import Path
from typing import TYPE_CHECKING, assert_never

import msgspec

from pinboard.adapters.native_inputs import NativeInputUnavailable, project_native_prerequisites
from pinboard.application import action_models, base_advances, work_brief_models
from pinboard.application.diff_shape import (
    DiffShapeElevated,
    DiffShapeSummary,
    format_diff_shape_summary,
)
from pinboard.domain.errors import DecisionFailure

if TYPE_CHECKING:
    from pinboard.adapters.artifact_repository import ArtifactRepository
    from pinboard.adapters.review_operations import LandingReviewContext, ObservedLandingDifference

CANDIDATE_REVIEW_RETURN = (
    "Return a complete verdict for this exact candidate, acceptance-criterion evidence, required verification, "
    "and actionable findings with file locations. Whole-seam enumeration applies in every round and for every diff "
    "shape. For a finding on a closed-family escape, a silent default or a missing sibling consumer, enumerate every "
    "matching site on the touched seam across the diff and the owning module in this one verdict, with file and "
    "symbol for each. Do not report one sample and leave the rest for a later round. In an amendment-delta or "
    "merge-delta review, such a finding is itself a demonstrated coverage gap that permits a sweep of that seam only. "
    "Accepted non_scope bounds the sweep. Classify every prior evidence family as reused, revalidated, "
    "or stale; justify reuse from unchanged relationships, reread changed owners and neighboring contracts or "
    "consumers, and never treat an unchanged hash alone as sufficient. Apply accepted non_scope and each declared "
    "best-effort heuristic's boundary. A blocking finding must cite an in-scope contract or supported-path "
    "counterexample. Report out-of-boundary cases as observations or human scope questions. "
    "Report the candidate, brief digest and "
    "result digest actually reviewed. Do not accept, complete, change lifecycle, or write candidate files; the "
    "invoking outcome task owns acceptance and preserves your review."
)

INITIAL_SEAM_SWEEP = (
    "First-Round Seam Sweep\n"
    "Run this sweep when the candidate introduces or reshapes a shared state, lifecycle or projection owner, changes "
    "what an existing helper or snapshot signature means, or consolidates 2 or more callers. Otherwise skip it. "
    "Check all 4 points on every owner, signature or consolidation that met the trigger, and report all findings in "
    "this one verdict:\n"
    "1. One closed transition owner returns outcomes that callers must handle (for example a Rust #[must_use] enum), "
    "with no parallel shadow flags.\n"
    "2. No optional identity or boolean is overloaded to carry policy (for example an Option<Id> whose absence means "
    "'skip the check').\n"
    "3. A changed meaning behind an existing helper or snapshot signature breaks that signature, or every production "
    "and test caller is audited.\n"
    "4. Tests cover orthogonal interleavings: partial or timed-out reads, consecutive quiet and fault lifecycle "
    "transitions, and mid-flight mutations.\n"
    "Accepted non_scope, declared best-effort limits and the supported-path requirement for blocking findings still "
    "bound this sweep."
)


def diff_shape_prompt(summary: DiffShapeSummary, *, correction_round: bool) -> str:
    """Format the diff-shape, round-delta, and elevated next-sibling prompt lines."""
    formatted = format_diff_shape_summary(summary)
    if not isinstance(summary.signal, DiffShapeElevated):
        return formatted
    focus = (
        " Look first in the correction delta for a plausible sibling of a newly expanded or re-touched mechanism. "
        "If the delta is unavailable or offers no plausible sibling, use retouch hotspots or scattered files."
        if correction_round
        else ""
    )
    return (
        f"{formatted}"
        "\n- Next-Sibling Memory-Site Check:"
        " If you already have a finding that requires whole-seam enumeration, enumerate that seam and skip the sibling "
        f"search. Only when no such finding exists, search for a plausible next sibling.{focus} In a touched closed "
        "family, start with the siblings that lack a new test. If the search confirms such a finding, enumerate its "
        "whole seam. If there is no plausible sibling, explain why the change is a one-off. "
        "For each sibling, identify file, symbol, and enforcement sites under the current design. "
        "Inspect the touched subsystem for parallel hand-synced inventories or formatters. "
        "Flag even 1 avoidable memory-enforced subset check or new single-variant policy predicate on an "
        "already-closed enum or sealed type within the accepted contract. Apply accepted non_scope before selecting "
        "a sibling. Check declared best-effort heuristics against their supported behavior. Cases beyond that "
        "boundary are observations or human scope questions."
    )


def base_advance_prompt(context: base_advances.ReviewBaseContext | None) -> str:
    """Render the same product check for all review routes that follow base reconciliation."""
    match context:
        case None:
            return ""
        case base_advances.BaseAdvance(source=source, previous_base_revision=previous, accepted_base_revision=accepted):
            evidence = f"Verified base change ({source}): {previous} to {accepted}."
        case base_advances.HistoricalBaseReconciliation(source=source, history_id=history_id):
            evidence = (
                f"The {source} receipt {history_id} does not identify both bases. "
                "Check for behavioral overlap without assuming a specific base change."
            )
        case _ as unreachable:
            assert_never(unreachable)
    return (
        "\n\nProduct-Gap and No-Op Exclusion Audit\n"
        f"{evidence} Compare target and branch behavior even after a clean merge on disjoint paths. "
        "Check the owning contract and direct consumers for bypassed obligations. Check each new exclusion, "
        "no-op or fallback for an independent domain reason or exact human decision, with observable contract "
        "tests that exercise the reason. Missing capability and a circular catch-all reason leave the obligation "
        "unresolved. Surface any positive product principles that cannot both hold, and proceed with obvious "
        "structural matches within the accepted contract. Apply accepted non_scope to both sides of the comparison."
    )


def build_landing_difference_prompt(
    source_checkout: Path,
    artifacts: ArtifactRepository,
    context: LandingReviewContext,
    observation: ObservedLandingDifference,
    candidate_review_ref_id: int,
) -> str | NativeInputUnavailable:
    evidence = context.evidence
    projected = project_native_prerequisites(
        artifacts.work_root,
        (
            (evidence.ready.review.accepted_brief.selector, context.brief_bytes),
            (evidence.ready.reference.selector, artifacts.read(evidence.ready.reference)),
            (evidence.candidate.reference.selector, artifacts.read(evidence.candidate.reference)),
        ),
    )
    if isinstance(projected, DecisionFailure):
        return projected
    brief_path, review_path, snapshot_path = projected
    return _landing_difference_prompt(
        observation.subject,
        source_checkout,
        brief_path,
        review_path,
        snapshot_path,
        observation.target_revision,
        observation.target_depths,
        candidate_review_ref_id,
    )


def _landing_difference_prompt(
    subject: work_brief_models.LandingDifferenceSubject,
    source_checkout: Path,
    brief_path: Path,
    review_path: Path,
    snapshot_path: Path,
    target_revision: str,
    target_depths: action_models.LandingTargetDepthsPayload,
    candidate_review_ref_id: int,
) -> str:
    return (
        f"Independently review the changes introduced by the landing for attempt {subject.attempt_id}.\n\n"
        f"Read the accepted brief at {brief_path} "
        f"and the ready review at {review_path}. "
        f"Use the accepted snapshot at {snapshot_path} "
        "and the original commission bound by the ready review to recover the original scope. "
        "Verify each accepted reference and its bytes. The subject below includes the applicable "
        "recorded decisions and approvals. Apply those exact facts to the landing review.\n\n"
        f"Inspect the Git range {subject.pre_landing_revision} to {subject.landed_revision} in "
        f"{source_checkout}, and verify it represents what landed on {subject.target} at "
        f"{target_revision}, at first-parent depths {target_depths.pre_landing} "
        f"and {target_depths.landed}. "
        "Credit the original review for identical content and exclude contributions that were already "
        "on the target before the landing. Where changes overlap, classify which ones are new and assess "
        "the complete difference against the accepted scope and decisions. Return unresolved or unreviewed "
        "content to the caller without recording a ready review.\n\n"
        "For a favorable finding, call pinboard_review_job kind record-landing-difference with the same "
        f"roots, attempt_id {subject.attempt_id}, candidate_review_ref_id {candidate_review_ref_id}, "
        "target, commit anchors and target_depths, and review.schema pinboard-landing-difference-review/v1. "
        "Supply your own task identity, the exact subject below, and a commission with kind pinboard "
        "and prompt.artifact_ref_id and prompt.sha256 from the verified launch prompt. "
        "Set verified_target_baseline and covered_complete_difference to true only if verified. "
        "Record the actual independent coverage as review.coverage.\n\n"
        f"{msgspec.json.encode(subject, order='sorted').decode()}\n"
    )
