"""Raw candidate identity, its submission rule and exact patch comparison across Git object abbreviations."""

import hashlib
import io
import re
from dataclasses import dataclass
from enum import Enum
from itertools import zip_longest
from typing import assert_never

from pinboard.domain import work_models
from pinboard.domain.errors import FailureMismatch

_INDEX_HEADER = re.compile(rb"index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})( [0-7]{6})?\n")
WORKING_TREE_CANDIDATE_PREFIX = "working-tree-state-sha256:"


def working_tree_identity(preimage_revision: str, diff: bytes) -> str:
    digest = hashlib.sha256(preimage_revision.encode() + b"\0" + diff).hexdigest()
    return f"{WORKING_TREE_CANDIDATE_PREFIX}{digest}"


class CommitStep(Enum):
    """The commit route available for the observed working tree."""

    SUBMIT_HEAD_COMMIT = "submit-head-commit"
    COMMIT_TRACKED_CHANGES = "commit-tracked-changes"


@dataclass(frozen=True, slots=True)
class WorkingTreeSubmittable:
    """The working tree sits on the proven comparison commit, so its diff starts there."""


@dataclass(frozen=True, slots=True)
class WorkingTreeCommitRequired:
    """The observed working-tree identity cannot be submitted."""

    head_revision: str
    step: CommitStep
    message: str
    mismatches: tuple[FailureMismatch, ...]


type WorkingTreeSubmission = WorkingTreeSubmittable | WorkingTreeCommitRequired


def working_tree_submission(
    checkout_selection: work_models.CheckoutSelection,
    accepted_base_revision: str,
    bound_comparison_commit: str | None,
    preimage_revision: str,
    diff: bytes,
) -> WorkingTreeSubmission:
    """Accept working-tree identities only in a main checkout at the proven comparison commit."""

    mismatches: tuple[FailureMismatch, ...]
    match checkout_selection:
        case work_models.CheckoutSelection.MAIN:
            # An unbound spelling proves equality only if it is itself the observed full Git ID.
            if preimage_revision == (bound_comparison_commit or accepted_base_revision):
                return WorkingTreeSubmittable()
            mismatches = (FailureMismatch("preimage_revision", bound_comparison_commit, preimage_revision),)
            if bound_comparison_commit is None:
                reason = (
                    "This working-tree identity cannot be submitted for review: the commit bound to the accepted base "
                    f"{accepted_base_revision} cannot be established for HEAD {preimage_revision}."
                )
            else:
                reason = (
                    f"This working-tree identity cannot be submitted for review: HEAD {preimage_revision} differs from "
                    f"the bound comparison commit {bound_comparison_commit}, so a working-tree diff covers none of the commits "
                    "between them."
                )
        case work_models.CheckoutSelection.ISOLATED:
            reason = (
                f"An isolated attempt requires a clean HEAD commit for review. The current HEAD is {preimage_revision}."
            )
            mismatches = ()
        case _ as unreachable:
            assert_never(unreachable)
    if diff:
        step = CommitStep.COMMIT_TRACKED_CHANGES
        instruction = (
            "Commit the tracked changes on the attempt branch, committing or declaring any Git-visible "
            "untracked paths so the new HEAD is clean. Submit the new clean HEAD commit."
        )
    else:
        step = CommitStep.SUBMIT_HEAD_COMMIT
        instruction = (
            f"The tracked diff is empty. With a clean checkout, submit HEAD {preimage_revision} as a commit "
            "candidate, declaring any Git-visible untracked paths it omits."
        )
    message = (
        f"{reason} {instruction} A commit candidate records its diff from comparison preimage "
        f"{bound_comparison_commit or accepted_base_revision}."
    )
    return WorkingTreeCommitRequired(preimage_revision, step, message, mismatches)


def candidate_diffs_match(accepted: bytes, observed: bytes) -> bool:
    """Compare original patches, allowing only compatible index-header object prefixes.

    This does not produce canonical bytes or an identity: accepted evidence always
    retains its original bytes. File headers, modes, hunks and binary payload stay exact.
    """
    if accepted == observed:
        return True
    file_header = False
    for original, current in zip_longest(io.BytesIO(accepted), io.BytesIO(observed)):
        if original is None or current is None:
            return False
        if original == current:
            if original.startswith(b"diff --git "):
                file_header = True
            elif original.startswith((b"index ", b"--- ", b"GIT binary patch", b"Binary files ")):
                file_header = False
            continue
        if not file_header:
            return False
        original_index = _INDEX_HEADER.fullmatch(original)
        current_index = _INDEX_HEADER.fullmatch(current)
        if original_index is None or current_index is None or original_index[3] != current_index[3]:
            return False
        for original_id, current_id in zip(original_index.group(1, 2), current_index.group(1, 2), strict=True):
            if not (original_id.startswith(current_id) or current_id.startswith(original_id)):
                return False
        file_header = False
    return True
