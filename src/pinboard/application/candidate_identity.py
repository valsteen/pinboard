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
    """The working tree sits on the accepted base, so its diff starts there."""


@dataclass(frozen=True, slots=True)
class WorkingTreeCommitRequired:
    """The observed working-tree identity cannot be submitted."""

    checkout_selection: work_models.CheckoutSelection
    head_revision: str
    accepted_base_revision: str
    bound_base_commit: str | None
    step: CommitStep

    def base_mismatches(self) -> tuple[FailureMismatch, ...]:
        if self.checkout_selection == work_models.CheckoutSelection.ISOLATED:
            return ()
        return (FailureMismatch("preimage_revision", self.bound_base_commit, self.head_revision),)


type WorkingTreeSubmission = WorkingTreeSubmittable | WorkingTreeCommitRequired


def working_tree_submission(
    checkout_selection: work_models.CheckoutSelection,
    accepted_base_revision: str,
    bound_base_commit: str | None,
    preimage_revision: str,
    diff: bytes,
) -> WorkingTreeSubmission:
    """Accept working-tree identities only in a main checkout at the proven accepted base."""

    # An unbound spelling proves equality only if it is itself the observed full Git ID.
    if checkout_selection == work_models.CheckoutSelection.MAIN and preimage_revision == (
        bound_base_commit or accepted_base_revision
    ):
        return WorkingTreeSubmittable()
    step = CommitStep.COMMIT_TRACKED_CHANGES if diff else CommitStep.SUBMIT_HEAD_COMMIT
    return WorkingTreeCommitRequired(
        checkout_selection, preimage_revision, accepted_base_revision, bound_base_commit, step
    )


def commit_required_message(required: WorkingTreeCommitRequired) -> str:
    """State why the working-tree identity is refused and the exact commit step that replaces it."""

    if required.checkout_selection == work_models.CheckoutSelection.ISOLATED:
        reason = f"An isolated attempt requires a clean HEAD commit for review. The current HEAD is {required.head_revision}."
    elif required.bound_base_commit is None:
        reason = (
            f"This working-tree identity cannot be submitted for review: the commit bound to the accepted base "
            f"{required.accepted_base_revision} cannot be established for HEAD {required.head_revision}."
        )
    else:
        reason = (
            f"This working-tree identity cannot be submitted for review: HEAD {required.head_revision} differs from "
            f"the accepted base {required.bound_base_commit}, so a working-tree diff covers none of the commits "
            "between them."
        )
    match required.step:
        case CommitStep.SUBMIT_HEAD_COMMIT:
            step = (
                f"The tracked diff is empty. With a clean checkout, submit HEAD {required.head_revision} as a commit "
                "candidate, declaring any Git-visible untracked paths it omits."
            )
        case CommitStep.COMMIT_TRACKED_CHANGES:
            step = (
                "Commit the tracked changes on the attempt branch, committing or declaring any Git-visible "
                "untracked paths so the new HEAD is clean. Submit the new clean HEAD commit."
            )
        case _ as unreachable:
            assert_never(unreachable)
    return f"{reason} {step} A commit candidate records its diff from the accepted base."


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
