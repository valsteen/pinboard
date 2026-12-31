"""Verify the exact Git segments that continue a single unreviewed landing."""

import shlex
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Literal, assert_never

from pinboard.adapters import candidate_evidence, dispatch_recovery
from pinboard.adapters.files import root
from pinboard.adapters.files.errors import RootError
from pinboard.application import base_advances, candidate_snapshots, ports, query_models
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.application.candidate_identity import candidate_diffs_match
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)


def _rejected(message: str) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(DecisionFailureCode.TRANSITION_INPUT_INVALID, message, None)


def candidate_comparison(
    store: ports.EvidenceSelectionFacts, attempt: query_models.NonterminalAttemptContextFacts
) -> tuple[work_models.GitCommitId | None, work_models.ObservedEarlyContinuation | None]:
    """Select the immutable Git comparison for the current candidate binding."""
    identity = (attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision)
    early = store.read_early_continuation(*identity, snapshot_ref_id=None)
    if early is not None:
        return early.landing.followup_preimage, early
    return store.read_bound_base_commit(*identity, snapshot_ref_id=None), None


def followup_ancestry_failure(
    checkout: Path, followup_preimage: work_models.GitCommitId | None, revision: str
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    """Verify that the candidate can use the bound comparison preimage."""
    if followup_preimage is None or root.is_ancestor(checkout, followup_preimage, revision):
        return None
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        f"Follow-up commit {revision} must descend from the bound follow-up preimage {followup_preimage}. "
        "Restore that ancestry on the bound branch, then call pinboard_candidate_observe. "
        "To select a different preimage, discover action_id.kind 'rebind-attempt' in pinboard_actions.",
        FailureDetails(
            observed=(FailureFact("checkout_head", revision), FailureFact("followup_preimage", followup_preimage)),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def prepare_rebind(
    checkout: Path,
    store: ports.EvidenceSelectionFacts,
    artifacts: ArtifactReader,
    attempt: query_models.NonterminalAttemptContextFacts,
    command: decision_models.RebindAttemptCommand,
    reviewed_candidate: str | None,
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
    if (
        trusted_base is not None
        and commits is not None
        and trusted_base != commits.accepted_commit_id
        and not attempt.checkpoint_requires_rebind
        and root.resolve_local_ref_revision(checkout, trusted_base) is not None
    ):
        sources = tuple(
            source
            for source in _landing_sources(checkout, store, artifacts, attempt, trusted_base)
            if source.tip is not None
            and source.tip != reviewed_candidate
            and root.is_ancestor(checkout, source.tip, commits.accepted_commit_id)
        )
        if sources:
            for target in root.default_target_revisions(checkout, attempt.branch):
                if (proven := _prove_landing(checkout, sources, trusted_base, target)) is not None:
                    return _rejected(
                        f"The proposed base includes unreviewed attempt work from first-parent landing "
                        f"{proven.landed_revision} on the default target. "
                        "Use rebind-attempt with early_landing and the unchanged trusted base_revision."
                    )
    return selection, replace(command, base_commits=commits)


def _observe_rebind(
    checkout: Path,
    store: ports.EvidenceSelectionFacts,
    artifacts: ArtifactReader,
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
            sources = _landing_sources(checkout, store, artifacts, attempt, trusted_base)
            proven = _prove_landing(checkout, sources, trusted_base, observed.target_revision)
            attribution = _select_attribution(checkout, sources, proven, selected, observed.diff)
            if isinstance(attribution, DecisionFailure):
                return attribution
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


@dataclass(frozen=True, slots=True)
class _LandingSource:
    tip: str | None
    diff: bytes
    attribution: work_models.EarlyBranchAttribution | work_models.EarlySnapshotAttribution


@dataclass(frozen=True, slots=True)
class _ProvenLanding:
    source: _LandingSource
    landed_revision: str
    pre_landing_revision: str | None


def _select_attribution(
    checkout: Path,
    sources: tuple[_LandingSource, ...],
    proven: _ProvenLanding | None,
    selected: work_models.EarlyLandingSelection,
    diff: bytes,
) -> DecisionResult[work_models.EarlyLandingAttribution, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if proven is not None:
        landing = selected.landing
        start = proven.pre_landing_revision
        exact_endpoint = landing.landed_revision == proven.landed_revision
        # A proven two-parent landing uses the merge commit, distinct from the source tip.
        extension = (
            root.first_parent_distance(checkout, proven.landed_revision, landing.landed_revision)
            if not exact_endpoint and proven.landed_revision == proven.source.tip
            else None
        )
        if (start is not None and landing.pre_landing_revision != start) or (
            not exact_endpoint and (extension is None or landing.pre_landing_depth - landing.landed_depth <= extension)
        ):
            return _rejected(
                f"The selected early_landing contradicts first-parent attempt evidence at {proven.landed_revision}. "
                "Select that landing and its exact item patch before binding the follow-up."
            )
        if exact_endpoint and start is not None:
            return proven.source.attribution
        if selected.operator_observation is None:
            return _rejected(
                f"Git proves the fast-forward through {proven.landed_revision}. "
                "Identify the actual pre-landing target commit and attribute any unproven part of the range in "
                "early_landing.operator_observation."
            )
        return work_models.EarlyOperatorAttribution(selected.operator_observation)
    for source in sources:
        if isinstance(source.attribution, work_models.EarlySnapshotAttribution) and candidate_diffs_match(
            source.diff, diff
        ):
            return source.attribution
    if selected.operator_observation is not None:
        return work_models.EarlyOperatorAttribution(selected.operator_observation)
    return _rejected(
        "Git history and the verified submission do not independently attribute the selected early patch. "
        "Verify the exact PR landing locally and give its attribution in early_landing.operator_observation."
    )


def _landing_sources(
    checkout: Path,
    store: ports.EvidenceSelectionFacts,
    artifacts: ArtifactReader,
    attempt: query_models.NonterminalAttemptContextFacts,
    trusted_base: str,
) -> tuple[_LandingSource, ...]:
    sources: list[_LandingSource] = []
    accepted: query_models.CandidateSnapshotContextFacts | query_models.HistoricalCandidateSnapshotFacts | None = (
        store.read_candidate_snapshot_context(attempt.attempt_id)
    )
    if accepted is None:
        event = dispatch_recovery.latest_review_event(store, attempt)
        return_round = dispatch_recovery.classify_review_event(event)
        match return_round:
            case (
                dispatch_recovery.CurrentReturn(history_id=history_id)
                | dispatch_recovery.HistoricalReturn(history_id=history_id)
            ):
                returned = store.read_returned_candidate_context(attempt.attempt_id, history_id)
                if returned is not None:
                    accepted = returned.returned_candidate_snapshot
            case dispatch_recovery.NoReturn():
                if (
                    event is not None
                    and not event.rebound_since
                    and (ref_id := event.receipt.artifact_ref_id) is not None
                    and any(
                        record.amendment.brief_artifact_ref_id == attempt.brief_artifact_ref_id
                        and record.amendment.cleared_snapshot_artifact_ref_id == ref_id
                        for record in attempt.amendments.current
                    )
                ):
                    accepted = store.read_historical_candidate_submission(attempt.attempt_id, event.receipt.history_id)
            case _ as unreachable:
                assert_never(unreachable)
    if accepted is not None:
        evidence = candidate_evidence.read_candidate_evidence_from_context(artifacts.read, accepted, None)
        if not isinstance(evidence, DecisionFailure):
            snapshot = evidence.snapshot
            if snapshot.branch == attempt.branch and snapshot.accepted_base_revision == attempt.base_revision:
                tip = snapshot.candidate if candidate_snapshots.candidate_kind(snapshot) == "commit" else None
                sources.append(
                    _LandingSource(
                        tip,
                        snapshot.diff,
                        work_models.EarlySnapshotAttribution(
                            evidence.reference.artifact_ref_id, evidence.reference.content_sha256
                        ),
                    )
                )
    tip = root.resolve_local_ref_revision(checkout, f"refs/heads/{attempt.branch}")
    if tip is not None and tip != trusted_base:
        sources.append(
            _LandingSource(
                tip,
                root.read_commit_patch(checkout, trusted_base, tip),
                work_models.EarlyBranchAttribution(attempt.branch, tip),
            )
        )
    return tuple(sources)


def _prove_landing(
    checkout: Path, sources: tuple[_LandingSource, ...], trusted_base: str, target: str
) -> _ProvenLanding | None:
    proven = None
    for source in sources:
        tip = source.tip
        if not (
            source.diff
            and tip is not None
            and root.is_ancestor(checkout, trusted_base, tip)
            and root.is_ancestor(checkout, tip, target)
        ):
            continue
        if root.first_parent_distance(checkout, tip, target) is not None:
            if isinstance(source.attribution, work_models.EarlyBranchAttribution):
                # A mutable ref can follow target-only changes beyond an independently proven item prefix.
                continue
            # The trusted review base proves the start only when no other first-parent start fits.
            start = trusted_base if root.resolve_target_commit(checkout, f"{tip}^") == trusted_base else None
            landing = _ProvenLanding(source, tip, start)
        elif (merge := root.first_parent_merge_landing(checkout, trusted_base, tip, target)) is not None:
            pre_landing, landed = merge
            landing = _ProvenLanding(source, landed, pre_landing)
        else:
            continue
        if proven is None:
            proven = landing
        elif (
            (previous_tip := proven.source.tip) is not None
            and proven.landed_revision != landing.landed_revision
            and root.is_ancestor(checkout, previous_tip, tip)
            and root.is_ancestor(checkout, proven.landed_revision, landing.landed_revision)
        ):
            if landing.pre_landing_revision is None and proven.pre_landing_revision is not None:
                # The descendant extends an independently verified item prefix on this target chain.
                landing = replace(landing, pre_landing_revision=proven.pre_landing_revision)
            proven = landing
    return proven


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
