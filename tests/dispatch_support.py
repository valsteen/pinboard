"""Shared helpers for dispatch prompt tests."""

from pathlib import Path

from pinboard.adapters.dispatch_operations import (
    DispatchFailure,
    DispatchResult,
    OrdinaryDispatch,
    _BriefReviewBindingSource,
    _read_dispatch_brief,
    _render_dispatch_prompt,
)
from pinboard.application import stored_state, work_brief_models
from pinboard.application.dispatch_models import DispatchEnvironment


def render_ordinary_prompt(
    brief: work_brief_models.WorkBrief,
    brief_bytes: bytes,
    work_root: Path,
    attempt_path: Path,
    checkpoint: str,
    environment: DispatchEnvironment,
    accepted_review: bytes | None,
    supplied_prompt: bytes | None,
    amendments: tuple[stored_state.StoredAttemptAmendment, ...],
) -> DispatchResult[str]:
    return _render_dispatch_prompt(
        brief,
        brief,
        brief_bytes,
        work_root,
        attempt_path,
        checkpoint,
        environment,
        accepted_review,
        supplied_prompt,
        OrdinaryDispatch(),
        True,
        amendments,
        None,
        None,
        None,
        None,
        _BriefReviewBindingSource.STATUS,
    )


def prepare_dispatch_from_artifact(
    attempt_path: Path,
    attempt_id: str,
    attempt_branch: str,
    attempt_base_revision: str,
    source_checkout_root: Path,
    checkpoint: str,
    environment: DispatchEnvironment,
    *,
    accepted_item_id: str | None = None,
    accepted_scope_revision: int | None = None,
    accepted_scope_digest: str | None = None,
    supplied_prompt: bytes | None = None,
    accepted_review: bytes | None = None,
) -> DispatchResult[str]:
    brief = _read_dispatch_brief(
        attempt_path.read_bytes(),
        attempt_id,
        attempt_branch,
        attempt_base_revision,
        source_checkout_root,
        checkpoint,
        environment,
        accepted_item_id,
        accepted_scope_revision,
        accepted_scope_digest,
        validate_original_authorities=True,
        trusted_base_commit=None,
    )
    if isinstance(brief, DispatchFailure):
        return brief
    return render_ordinary_prompt(
        brief,
        attempt_path.read_bytes(),
        attempt_path.parent,
        attempt_path,
        checkpoint,
        environment,
        accepted_review,
        supplied_prompt,
        (),
    )
