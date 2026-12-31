"""Render canonical worker dispatch prompts and correction context lines."""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard.application import diff_shape, stored_state, work_brief_models
from pinboard.application.dispatch_models import DispatchEnvironment
from pinboard.application.work_brief_views import brief_limits
from pinboard.domain import work_models
from pinboard.domain.identifiers import HistoryId


@dataclass(frozen=True, slots=True)
class CorrectionPromptContext:
    history_id: HistoryId
    snapshot_path: Path
    snapshot_identity: work_brief_models.PortableArtifactIdentity
    return_reason: str
    current_candidate_binding: work_brief_models.CorrectionCandidateBinding | None
    diff_shape_summary: diff_shape.DiffShapeSummary | None
    consolidation_decision: work_models.ReturnConsolidationDecision | None


def correction_diff_shape_lines(summary: diff_shape.DiffShapeSummary | None) -> str:
    if summary is None:
        return "- Diff shape: retouch history unavailable.\n"
    formatted = diff_shape.format_diff_shape_summary(summary)
    if formatted:
        return f"{formatted.lstrip('\n')}\n"
    history_note = (
        ", retouch history unavailable"
        if isinstance(summary.retouch_history, diff_shape.RetouchHistoryUnavailable)
        else ""
    )
    return (
        f"- Diff shape: {summary.changed_file_count} changed files, "
        f"{summary.total_hunks} hunks (+{summary.total_added_lines}/-{summary.total_deleted_lines} lines), "
        f"{summary.correction_return_count} correction returns{history_note}.\n"
    )


def consolidation_mandate_lines(decision: work_models.ReturnConsolidationDecision | None) -> str:
    if decision is None:
        return ""
    match decision:
        case work_models.ConsolidateSeam(seam=seam, target_owner=target_owner):
            return (
                "- Consolidation decision (consolidate): "
                f"seam={msgspec.json.encode(seam).decode()}, "
                f"target_owner={msgspec.json.encode(target_owner).decode()}\n"
            )
        case work_models.PatchForwardJustified(reason=reason):
            return f"- Consolidation decision (patch-forward): reason={msgspec.json.encode(reason).decode()}\n"
        case _ as unreachable:
            assert_never(unreachable)


def amendments_context(current: tuple[stored_state.StoredAttemptAmendment, ...]) -> str:
    """List the amendments current at dispatch and require a fresh read of them before submission."""
    listed = (
        "No amendment approvals are current at dispatch.\n"
        if not current
        else "".join(
            f"- Amendment {value.history_id} ({value.amendment.amendment_class.value}). Change (JSON string): "
            f"{msgspec.json.encode(value.amendment.change).decode()}. Reason (JSON string): "
            f"{msgspec.json.encode(value.amendment.reason).decode()}. Human's exact words (JSON string): "
            f"{msgspec.json.encode(value.amendment.human_decision).decode()}\n"
            for value in current
        )
    )
    return (
        "Recorded amendments current at dispatch:\n"
        f"{listed}"
        "Each recorded amendment is part of the contract within its class and stated change. An in-scope-behavioral "
        "amendment is bounded to the stated behavior change and observable verification check within the attempt's "
        "existing objective, obligations, exclusions, architecture boundary, and wire/persistence contracts; do not "
        "widen beyond them. Before submitting, read the attempt's current amendments from pinboard_attempt_inspect, "
        "because a coordinator may record one after this launch; a direction that is not recorded as an amendment is "
        "not one.\n\n"
    )


def canonical_prompt(
    work_root: Path,
    attempt_path: Path,
    accepted_brief_bytes: bytes,
    brief: work_brief_models.WorkBrief,
    checkpoint_id: str,
    environment: DispatchEnvironment,
    current_amendments: tuple[stored_state.StoredAttemptAmendment, ...],
    correction: CorrectionPromptContext | None,
    early: work_models.ObservedEarlyContinuation | None,
) -> str:
    attempt_id = brief.attempt_id
    permissions = ", ".join(sorted(permission.value for permission in environment.permissions)) or "none"
    result_path = work_root / "attempts" / attempt_id / "result.md"
    blocker_path = work_root / "attempts" / attempt_id / "blocker.md"
    brief_sha256 = hashlib.sha256(accepted_brief_bytes).hexdigest()
    brief_text = accepted_brief_bytes.decode()
    if correction is None:
        correction_context = ""
    else:
        correction_context = (
            "Correction context:\n"
            f"- Selected return history ID: {correction.history_id}\n"
            f"- Selected returned snapshot: {correction.snapshot_path} "
            f"(SHA-256 {correction.snapshot_identity.content_sha256}, {correction.snapshot_identity.size_bytes} bytes). "
            "Verify the file before reading its complete original patch. If the copy is unavailable, use "
            "pinboard_return_context with this history ID and historical selection, then follow starting_candidate_read.\n"
            f"- Canonical return reason (JSON string): {msgspec.json.encode(correction.return_reason).decode()}\n"
            f"- Read current review evidence before editing: {work_root / 'attempts' / attempt_id / 'review.md'}\n"
            f"{correction_diff_shape_lines(correction.diff_shape_summary)}"
            f"{consolidation_mandate_lines(correction.consolidation_decision)}\n"
        )
        if correction.current_candidate_binding is not None:
            binding_json = msgspec.json.encode(correction.current_candidate_binding, order="sorted").decode()
            correction_context += (
                "Independently assessed current starting checkout:\n"
                f"- Canonical current candidate binding (JSON): {binding_json}\n"
                "Begin from this assessed current checkout. The original returned snapshot remains historical "
                "evidence; omitted untracked content remains outside tracked candidate identity.\n\n"
            )
    continuation = (
        ""
        if early is None
        else f"Early landing: {early.landing.pre_landing_revision}..{early.landing.landed_revision}. "
        f"Keep the accepted review base and work from follow-up preimage {early.landing.followup_preimage}. "
        "Submit the follow-up candidate for a single commissioned review covering both item patches.\n\n"
    )
    return (
        "Use the verified launch envelope's one worker startup document for this repository attempt.\n\n"
        f"Attempt: {attempt_id}\n"
        f"Checkpoint: {checkpoint_id}\n"
        f"Canonical brief: {attempt_path}\n"
        f"Canonical brief SHA-256: {brief_sha256}\n"
        f"Canonical brief size: {len(accepted_brief_bytes)} bytes\n\n"
        "The complete accepted brief is included below as direct task content. Together with the attempt's "
        "recorded amendments, it is the semantic execution contract; the path and digest are provenance and "
        "read-back evidence, not another instruction source. Do not restate, narrow, defer, or add acceptance "
        "semantics beyond the accepted brief and its recorded amendments in this launch.\n\n"
        "----- BEGIN CANONICAL PINBOARD BRIEF -----\n"
        f"{brief_text}"
        "----- END CANONICAL PINBOARD BRIEF -----\n\n"
        f"{brief_limits(brief)}\n"
        f"{amendments_context(current_amendments)}"
        f"{correction_context}{continuation}"
        "Execution environment declaration:\n"
        f"- Checkout: {environment.checkout}\n"
        f"- Branch: {environment.branch}\n"
        f"- Starting revision: {environment.starting_revision}\n"
        "- Fresh context: required\n"
        f"- Runtime host: {environment.host_id}\n"
        f"- Declared permissions: {permissions}\n\n"
        "Pinboard validates the checkout and branch. The starting revision and permissions are task "
        "declarations for the worker; they neither grant authority nor enforce the environment.\n\n"
        "Worker startup after native launch:\n"
        "1. Worker task identity: use your own trusted post-launch identity from the current runtime adapter. "
        "Do not use a parent/session identity or a pre-launch value.\n"
        "2. Read the verified envelope's one native worker/runtime document before acquisition or implementation; load no additional Pinboard instruction file.\n"
        "3. Read the complete canonical brief, including its bootstrap, before choosing a startup route.\n"
        "4. Acquire your own attempt authority and follow its fresh leased continuation through the exact "
        "interface instructions in the verified native-launch envelope. An explicitly accepted source-development "
        "bootstrap remains available only under that canonical brief; never invent a disconnected-client fallback.\n\n"
        "Attempt evidence locations:\n"
        f"- Result: {result_path}\n"
        f"- Blocker: {blocker_path}\n"
    )
