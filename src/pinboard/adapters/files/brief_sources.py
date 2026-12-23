"""Filesystem acquisition for application-owned brief source selection."""

import stat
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
from pinboard.application.brief_sources import (
    AbsentBriefSource,
    OutOfRangeBriefSource,
    observe_brief_source_bytes,
    observe_candidate_source_bytes,
    select_brief_source_bytes,
)


def select_checkout_brief_source(
    source_checkout_root: Path,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource]:
    """Read one checkout-relative authority and delegate pure selection."""
    raw = _read_checkout_file(source_checkout_root, selector)
    return raw if isinstance(raw, BriefSourceFailure) else select_brief_source_bytes(selector, raw, require_utf8)


def observe_checkout_brief_source(
    source_checkout_root: Path,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource:
    """Read one checkout authority, distinguishing a selection that is gone from one that cannot be read."""
    raw = _read_checkout_file(source_checkout_root, selector)
    if isinstance(raw, BriefSourceFailure):
        return AbsentBriefSource(raw) if _checkout_file_missing(source_checkout_root, selector) else raw
    return observe_candidate_source_bytes(selector, raw, require_utf8)


def observe_tracked_candidate_source(
    source_checkout_root: Path,
    base_revision: str,
    selector: AuthoritySelector,
    require_utf8: bool,
) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource:
    """Select from the candidate content Git tracks, which local index flags can make differ from the checkout."""
    path = selector.relative_path
    try:
        raw = root.read_tracked_candidate_file(source_checkout_root, base_revision, path.as_posix())
    except (RootError, OSError) as error:
        return BriefSourceFailure(
            BriefSourceErrorCode.SOURCE_UNREADABLE,
            f"Cannot read the candidate content Git tracks for '{path}': {error}",
        )
    if raw is None:
        return AbsentBriefSource(
            BriefSourceFailure(BriefSourceErrorCode.SOURCE_UNREADABLE, f"The tracked candidate has no '{path}'.")
        )
    return observe_candidate_source_bytes(selector, raw, require_utf8)


def _read_checkout_file(source_checkout_root: Path, selector: AuthoritySelector) -> BriefSourceResult[bytes]:
    path = source_checkout_root / selector.relative_path
    try:
        return path.read_bytes()
    except OSError as error:
        return BriefSourceFailure(
            BriefSourceErrorCode.SOURCE_UNREADABLE,
            f"Cannot read authority at '{path}': {error}",
        )


def _checkout_file_missing(source_checkout_root: Path, selector: AuthoritySelector) -> bool:
    try:
        return stat.S_ISDIR((source_checkout_root / selector.relative_path).lstat().st_mode)
    except FileNotFoundError, NotADirectoryError:
        return True
    except OSError:
        return False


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
    selected = observe_brief_source_bytes(selector, raw, require_utf8)
    return selected.failure if isinstance(selected, OutOfRangeBriefSource) else selected
