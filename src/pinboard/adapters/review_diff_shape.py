"""Compose verified snapshot and Git evidence for review and correction diff comparisons."""

from pathlib import Path

from pinboard.adapters import candidate_evidence
from pinboard.adapters.files.root import observe_commit_file_touches
from pinboard.application import candidate_snapshots, diff_shape, ports, query_models
from pinboard.domain.errors import DecisionFailure


def analyze_review_candidate(
    source_checkout: Path,
    work_root: Path,
    snapshot: candidate_snapshots.CandidateSnapshot,
    facts: query_models.ReviewJobContextFacts,
    returned: candidate_snapshots.CandidateSnapshotEvidence | None,
) -> diff_shape.DiffAnalysis:
    return _analyze_snapshot(
        source_checkout, work_root, snapshot, facts.prior_submission_snapshots, returned, facts.correction_return_count
    )


def analyze_diff_shape_context(
    source_checkout: Path,
    work_root: Path,
    context: ports.DiffShapeContextFacts,
    *,
    projected_return_increment: int,
) -> diff_shape.DiffShapeSummary:
    """Summarize a correction snapshot window using the available verified patches."""
    candidate, returned = _read_diff_shape_candidates(work_root, context)
    return _analyze_diff_shape_candidates(
        source_checkout, work_root, context, candidate, returned, projected_return_increment
    )


def observe_proposed_correction_return(
    source_checkout: Path,
    work_root: Path,
    context: ports.ProposedCorrectionReturnFacts,
    recent_returned_candidates: tuple[str | None, ...],
) -> tuple[diff_shape.DiffShapeSummary, tuple[str, ...]]:
    """Summarize a proposed return and prove repeated path changes across actual returned rounds."""
    candidate, returned = _read_diff_shape_candidates(work_root, context.diff_shape)
    summary = _analyze_diff_shape_candidates(source_checkout, work_root, context.diff_shape, candidate, returned, 1)
    if len(recent_returned_candidates) < 2 or candidate is None or returned is None:
        return summary, ()
    earlier = _read_diff_shape_candidate(work_root, context.returned_rounds[1].snapshot)
    if earlier is None or (returned.snapshot.candidate, earlier.snapshot.candidate) != recent_returned_candidates:
        return summary, ()
    base = candidate_snapshots.live_comparison_preimage(candidate.snapshot)
    if (
        base is None
        or base != candidate_snapshots.live_comparison_preimage(returned.snapshot)
        or base != candidate_snapshots.live_comparison_preimage(earlier.snapshot)
    ):
        return summary, ()
    return summary, diff_shape.repeated_correction_paths(
        earlier.snapshot.diff, returned.snapshot.diff, candidate.snapshot.diff
    )


def _read_diff_shape_candidates(
    work_root: Path, context: ports.DiffShapeContextFacts
) -> tuple[candidate_snapshots.CandidateSnapshotEvidence | None, candidate_snapshots.CandidateSnapshotEvidence | None]:
    candidate = _read_diff_shape_candidate(work_root, context.candidate_snapshot)
    returned = None if candidate is None else _read_diff_shape_candidate(work_root, context.returned_candidate_snapshot)
    return candidate, returned


def _read_diff_shape_candidate(
    work_root: Path,
    context: query_models.CandidateSnapshotContextFacts | query_models.HistoricalCandidateSnapshotFacts | None,
) -> candidate_snapshots.CandidateSnapshotEvidence | None:
    if context is None:
        return None
    candidate = candidate_evidence.read_candidate_evidence_from_context(work_root, context, None)
    return None if isinstance(candidate, DecisionFailure) else candidate


def _analyze_diff_shape_candidates(
    source_checkout: Path,
    work_root: Path,
    context: ports.DiffShapeContextFacts,
    candidate: candidate_snapshots.CandidateSnapshotEvidence | None,
    returned: candidate_snapshots.CandidateSnapshotEvidence | None,
    projected_return_increment: int,
) -> diff_shape.DiffShapeSummary:
    correction_returns = context.correction_return_count + projected_return_increment
    if candidate is None:
        return diff_shape.analyze_diff(
            b"", None, correction_returns, prior_submission_diffs=None, returned_diff=None
        ).summary
    return _analyze_snapshot(
        source_checkout, work_root, candidate.snapshot, context.prior_submission_snapshots, returned, correction_returns
    ).summary


def _analyze_snapshot(
    source_checkout: Path,
    work_root: Path,
    snapshot: candidate_snapshots.CandidateSnapshot,
    prior: tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None,
    returned: candidate_snapshots.CandidateSnapshotEvidence | None,
    correction_returns: int,
) -> diff_shape.DiffAnalysis:
    committed = candidate_snapshots.candidate_kind(snapshot) == "commit"
    preimage = candidate_snapshots.live_comparison_preimage(snapshot) if committed else None
    commit_paths = (
        None if preimage is None else observe_commit_file_touches(source_checkout, preimage, snapshot.candidate)
    )
    return diff_shape.analyze_diff(
        snapshot.diff,
        commit_paths,
        correction_returns,
        prior_submission_diffs=None if committed else _prior_submission_diffs(work_root, prior, returned),
        returned_diff=None if returned is None else returned.snapshot.diff,
    )


def _prior_submission_diffs(
    work_root: Path,
    prior: tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None,
    returned: candidate_snapshots.CandidateSnapshotEvidence | None,
) -> tuple[bytes, ...] | None:
    if prior is None:
        return None
    diffs: list[bytes] = []
    for submission in prior:
        evidence = (
            returned
            if returned is not None and returned.receipt == submission.receipt
            else candidate_evidence.read_candidate_evidence_from_context(work_root, submission, None)
        )
        if isinstance(evidence, DecisionFailure):
            return None
        diffs.append(evidence.snapshot.diff)
    return tuple(diffs)
