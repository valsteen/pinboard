"""Verify the exact Git segments that continue a single unreviewed landing."""

import shlex
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pinboard.adapters import candidate_evidence
from pinboard.adapters.files import root
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import RootError
from pinboard.application import base_advances, ports, query_models
from pinboard.application.candidate_identity import candidate_diffs_match
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult


def _rejected(message: str) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(DecisionFailureCode.TRANSITION_INPUT_INVALID, message, None)


def candidate_comparison(
    store: ports.WorkStore, attempt: query_models.NonterminalAttemptContextFacts
) -> tuple[work_models.GitCommitId | None, work_models.ObservedEarlyContinuation | None]:
    """Select the immutable Git comparison for the current candidate binding."""
    identity = (attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision)
    early = store.read_early_continuation(*identity, snapshot_ref_id=None)
    if early is not None:
        return early.landing.followup_preimage, early
    return store.read_bound_base_commit(*identity, snapshot_ref_id=None), None


def prepare_rebind(
    checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    attempt: query_models.NonterminalAttemptContextFacts,
    command: decision_models.RebindAttemptCommand,
) -> DecisionResult[
    tuple[work_models.CheckoutSelection, decision_models.RebindAttemptCommand],
    Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    trusted_base = store.read_bound_base_commit(
        attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision, snapshot_ref_id=None
    )
    early = _observe_rebind(checkout, store, artifacts, attempt, command.value, trusted_base)
    if isinstance(early, DecisionFailure):
        return early
    if early is not None:
        return root.classify_checkout(checkout), replace(command, early_continuation=early)
    selection, commits = root.classify_rebind_checkout(
        checkout, attempt.base_revision, command.value.base_revision, previous_commit_id=trusted_base
    )
    return selection, replace(command, base_commits=commits)


def _observe_rebind(
    checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    attempt: query_models.NonterminalAttemptContextFacts,
    value: work_models.RebindAttemptInput,
    trusted_base: work_models.GitCommitId | None,
) -> DecisionResult[
    work_models.ObservedEarlyContinuation | None, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]
]:
    """Qualify the new checkout and carry only an attributed item patch from the unchanged review base."""

    current = store.read_early_continuation(
        attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision, snapshot_ref_id=None
    )
    selected = value.early_landing
    if selected is None:
        if current is not None and not attempt.checkpoint_requires_rebind:
            return _rejected(
                "Repeat early_landing on rebind so the current checkpoint's early review coverage stays bound."
            )
        return None
    if value.base_revision != attempt.base_revision or trusted_base is None:
        return _rejected(
            "Early continuation requires the attempt's unchanged trusted base_revision and its bound Git commit."
        )
    if attempt.checkpoint_requires_rebind:
        return _rejected("The current checkpoint already has an accepted review. Bind the next declared checkpoint.")
    landing = selected.landing
    try:
        branch, head = root.observe_checkout_identity(checkout)
        observed = _qualify_range(checkout, branch, head, value.branch, landing, trusted_base)
        if isinstance(observed, DecisionFailure):
            return observed
        digest = sha256(observed.diff).hexdigest()
        if current is not None:
            before = current.landing
            if (before.pre_landing_revision, before.landed_revision, current.diff_sha256) != (
                landing.pre_landing_revision,
                landing.landed_revision,
                digest,
            ):
                return _rejected("Rebinding a continuation must preserve its verified early endpoints and patch.")
            attribution = current.attribution
        else:
            attribution = _attribute_patch(
                checkout, store, artifacts, attempt, branch, trusted_base, observed.diff
            ) or (
                None
                if selected.operator_observation is None
                else work_models.EarlyOperatorAttribution(selected.operator_observation)
            )
            if attribution is None:
                return _rejected(
                    "The early patch does not match available attempt branch or submission evidence. "
                    "Verify the exact PR landing locally and give its attribution in early_landing.operator_observation."
                )
        return work_models.ObservedEarlyContinuation(landing, trusted_base, digest, attribution)
    except (OSError, RootError, ValueError) as error:
        return _rejected(f"Cannot verify the exact early landing and follow-up checkout: {error}")


def _qualify_range(
    checkout: Path,
    branch: str,
    head: str,
    expected_branch: str,
    landing: work_models.EarlyLandingRange,
    trusted_base: str,
) -> DecisionResult[root.LandingRange, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if branch != expected_branch or not root.is_ancestor(checkout, landing.followup_preimage, head):
        return _rejected("Select the exact follow-up checkout and a branch descending from followup_preimage.")
    if not root.is_ancestor(checkout, trusted_base, landing.pre_landing_revision):
        return _rejected("The early landing range starts outside the attempt's trusted Git baseline.")
    observed = root.read_landing_range(
        checkout, landing.target, landing.pre_landing_revision, landing.landed_revision, landing.depths
    )
    if isinstance(observed, root.LandingRangeUnavailable):
        return _rejected(observed.message)
    if not observed.diff or observed.target_revision != landing.followup_preimage:
        return _rejected(
            "Select a nonempty early patch and use the exact current local target tip as followup_preimage."
        )
    return observed


def _attribute_patch(
    checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    attempt: query_models.NonterminalAttemptContextFacts,
    branch: str,
    trusted_base: str,
    diff: bytes,
) -> work_models.EarlyBranchAttribution | work_models.EarlySnapshotAttribution | None:
    accepted = store.read_candidate_snapshot_context(attempt.attempt_id)
    if accepted is not None:
        snapshot = candidate_evidence.read_candidate_evidence_from_context(artifacts.work_root, accepted, None)
        if not isinstance(snapshot, DecisionFailure) and candidate_diffs_match(snapshot.snapshot.diff, diff):
            return work_models.EarlySnapshotAttribution(
                snapshot.reference.artifact_ref_id, snapshot.reference.content_sha256
            )
    if attempt.branch == branch:
        return None
    old_tip = root.resolve_local_ref_revision(checkout, f"refs/heads/{attempt.branch}")
    if old_tip is not None and candidate_diffs_match(root.read_commit_patch(checkout, trusted_base, old_tip), diff):
        return work_models.EarlyBranchAttribution(attempt.branch, old_tip)
    return None


def verify_review_scope(
    checkout: Path, early: work_models.ObservedEarlyContinuation, snapshot_preimage: str
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    landing = early.landing
    if snapshot_preimage != landing.followup_preimage:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "The protected snapshot differs from the bound follow-up preimage.",
            None,
        )
    try:
        failure = verify_landing(checkout, early, landing.followup_preimage, 0)
    except (OSError, RootError, ValueError) as error:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Cannot reverify the early review patch: {error}", None
        )
    return failure


def verify_landing(
    checkout: Path,
    binding: work_models.ObservedEarlyContinuation,
    target_revision: str,
    followup_pre_landing_depth: int,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Revalidate the early patch on the very same first-parent target as the follow-up landing."""
    landing = binding.landing
    offset = root.first_parent_distance(checkout, landing.followup_preimage, target_revision)
    if offset is not None and followup_pre_landing_depth <= offset:
        current = root.read_landing_range(
            checkout,
            target_revision,
            landing.pre_landing_revision,
            landing.landed_revision,
            work_models.LandingTargetDepths(offset + landing.pre_landing_depth, offset + landing.landed_depth),
        )
        if isinstance(current, root.LandingRange) and sha256(current.diff).hexdigest() == binding.diff_sha256:
            return None
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        "The local target no longer proves the commissioned early landing and ordered follow-up range. "
        "Use the exact target containing the bound early endpoints and the follow-up landing after its preimage.",
        None,
    )


def commission_covers(content: bytes, binding: work_models.ObservedEarlyContinuation | None) -> bool:
    return binding is None or content.startswith(base_advances.early_commission_marker(binding))


def review_instructions(binding: work_models.ObservedEarlyContinuation | None) -> str:
    if binding is None:
        return ""
    landing = binding.landing
    arguments = root.binary_diff_arguments(landing.pre_landing_revision, landing.landed_revision)
    return (
        base_advances.early_commission_marker(binding).decode()
        + f"Review both item patches under this one commission. In the source checkout run "
        f"`{shlex.join(('git', *arguments))}` and verify the early patch SHA-256, "
        "then read the protected follow-up snapshot diff from its recorded "
        "preimage. The intervening target history is outside the item diff. Verify how the follow-up changes "
        "compose with the early patch, and cite both segments in the verdict. Stop if either is unavailable.\n\n"
    )
