"""Filesystem acquisition for application-owned brief source selection."""

from pathlib import Path

from pinboard.adapters.files import root
from pinboard.adapters.files.errors import RootError
from pinboard.application.brief_source_models import (
    AuthoritySelector,
    BriefSourceErrorCode,
    BriefSourceFailure,
    BriefSourceResult,
    SelectedBriefSource,
)
from pinboard.application.brief_sources import AbsentBriefSource, observe_brief_source_bytes, select_brief_source_bytes


def select_checkout_brief_source(
    source_checkout_root: Path,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource]:
    """Read one checkout-relative authority and delegate pure selection."""
    path = source_checkout_root / Path(*selector.relative_path.parts)
    try:
        raw = path.read_bytes()
    except OSError as error:
        return BriefSourceFailure(
            BriefSourceErrorCode.SOURCE_UNREADABLE,
            f"Cannot read authority at '{path}': {error}",
        )
    return select_brief_source_bytes(selector, raw, require_utf8)


def select_base_brief_source(
    source_checkout_root: Path,
    base_revision: str,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource]:
    """Select reviewed authority bytes from the accepted base revision."""
    selected = observe_base_brief_source(source_checkout_root, base_revision, selector, require_utf8)
    return selected.failure if isinstance(selected, AbsentBriefSource) else selected


def observe_base_brief_source(
    source_checkout_root: Path,
    base_revision: str,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource:
    try:
        raw = root.read_commit_file(source_checkout_root, base_revision, selector.relative_path.as_posix())
    except (RootError, OSError) as error:
        return BriefSourceFailure(
            BriefSourceErrorCode.SOURCE_UNREADABLE,
            f"Cannot read authority '{selector.relative_path}' at accepted base '{base_revision}': {error}",
        )
    if raw is None:
        return AbsentBriefSource(
            BriefSourceFailure(
                BriefSourceErrorCode.SOURCE_UNREADABLE,
                f"Authority '{selector.relative_path}' is absent at accepted base '{base_revision}'.",
            )
        )
    return observe_brief_source_bytes(selector, raw, require_utf8)
