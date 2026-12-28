"""Discover and describe currently legal actions from application-owned facts."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, assert_never, overload

import msgspec

from pinboard.application import action_models, ports, query_models, stored_state, work_brief_models, work_briefs
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.domain import decision_models, rebind_decisions, routing, work_models
from pinboard.domain.decisions import available_actions
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ActionId, AttemptId, LeaseId, ProposalId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot


def action_subject_ids(
    action: decision_models.Action,
) -> tuple[tuple[WorkItemId, ...], tuple[AttemptId, ...], tuple[ProposalId, ...]]:
    """Return the exact persisted subject family selected by one action."""

    match action:
        case (
            decision_models.ReviewCandidateAction(capability=capability)
            | decision_models.AcceptCheckpointAction(capability=capability)
            | decision_models.AcceptReviewAndContinueAction(capability=capability)
            | decision_models.BlockAttemptAction(capability=capability)
            | decision_models.CompleteAction(capability=capability)
            | decision_models.ContinueAction(capability=capability)
            | decision_models.DispatchAction(capability=capability)
            | decision_models.PauseAction(capability=capability)
            | decision_models.RebindAttemptAction(capability=capability)
            | decision_models.RefreshBaseAction(capability=capability)
            | decision_models.RecordAmendmentAction(capability=capability)
            | decision_models.ReportBlockerAction(capability=capability)
            | decision_models.ReturnForCorrectionAction(capability=capability)
            | decision_models.SubmitReviewAction(capability=capability)
        ):
            return (), (capability.subject,), ()
        case (
            decision_models.ActivateAction(capability=capability)
            | decision_models.PrepareAction(capability=capability)
            | decision_models.BlockWorkItemAction(capability=capability)
            | decision_models.CancelAction(capability=capability)
            | decision_models.CloseAction(capability=capability)
            | decision_models.RecordReplacementAction(capability=capability)
            | decision_models.ResumeAction(capability=capability)
            | decision_models.RetainTemporarilyAction(capability=capability)
            | decision_models.ReviseWorkItemAction(capability=capability)
        ):
            return (capability.subject,), (), ()
        case (
            decision_models.MergeProposalAction(capability=capability)
            | decision_models.RejectProposalAction(capability=capability)
        ):
            return (), (), (capability.subject,)
        case (
            decision_models.InspectAction()
            | decision_models.CreateProposalAction()
            | decision_models.PreviewParallelAction()
            | decision_models.OrderAction()
            | decision_models.InspectInitiativeAction()
            | decision_models.ConsolidateAction()
        ):
            return (), (), ()
        case _ as unreachable:
            assert_never(unreachable)


def discover_current_actions(
    snapshot: LedgerSnapshot,
    role: decision_models.Role,
    *,
    lease_id: LeaseId | None = None,
    generation: int | None = None,
) -> DecisionResult[
    tuple[decision_models.Action, ...],
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED],
]:
    """Discover actions from application-owned current facts."""

    selected_generation = generation if generation is not None else 0
    match role:
        case decision_models.Role.OBSERVER:
            actor = decision_models.ObserverActorAuthority()
        case decision_models.Role.PROJECT:
            actor = decision_models.ActorAuthority(
                decision_models.Role.PROJECT, decision_models.AuthorizationKind.PROJECT, 0
            )
        case decision_models.Role.WORKER:
            attempts = tuple(
                authority.attempt
                for authority in snapshot.command_attempt_authorities
                if lease_id is not None
                and authority.lease_id == lease_id
                and authority.generation == selected_generation
            )
            actor = decision_models.ActorAuthority(
                decision_models.Role.WORKER,
                decision_models.AuthorizationKind.ATTEMPT,
                selected_generation,
                lease_id,
                attempts,
            )
        case decision_models.Role.PREPARER:
            preparations = tuple(
                authority.work_item_id
                for authority in snapshot.command_preparation_authorities
                if lease_id is not None
                and authority.lease_id == lease_id
                and authority.generation == selected_generation
            )
            actor = decision_models.ActorAuthority(
                decision_models.Role.PREPARER,
                decision_models.AuthorizationKind.PREPARATION,
                selected_generation,
                lease_id,
                preparations=preparations,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return available_actions(snapshot, actor)


def action_identity_scope(action_id: ActionId) -> query_models.DecisionScope | None:
    """Map one known action identity to the exact persisted subject it selects."""

    if ":" not in action_id:
        return None
    kind_value, subject = action_id.split(":", 1)
    if not kind_value or not subject:
        return None
    try:
        semantics = decision_models.action_semantics(decision_models.ActionKind(kind_value))
    except ValueError:
        return None
    match semantics.subject_kind:
        case decision_models.ActionSubjectKind.ITEM:
            return query_models.DecisionScope(
                (WorkItemId(subject),), (), (), (), (), (), (), (), (), read_current_amendments=False
            )
        case decision_models.ActionSubjectKind.ATTEMPT:
            return query_models.DecisionScope(
                (), (), (), (), (), (AttemptId(subject),), (), (), (), read_current_amendments=False
            )
        case decision_models.ActionSubjectKind.PROPOSAL:
            return query_models.DecisionScope(
                (), (), (), (), (), (), (ProposalId(subject),), (), (), read_current_amendments=False
            )
        case decision_models.ActionSubjectKind.LEDGER:
            return query_models.DecisionScope((), (), (), (), (), (), (), (), (), read_current_amendments=False)
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class ItemActionSubject:
    item_id: WorkItemId


@dataclass(frozen=True, slots=True)
class AttemptActionSubject:
    attempt_id: AttemptId


type ActionSubject = ItemActionSubject | AttemptActionSubject


def _select_subject_actions(
    reader: ports.WorkStore,
    subject: ActionSubject,
    role: decision_models.Role,
    observed_at: datetime,
    lease_id: LeaseId | None,
    generation: int | None,
) -> DecisionResult[
    ActionSelection,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED],
]:
    if role == decision_models.Role.OBSERVER:
        return ActionSelection(
            (),
            LedgerSnapshot("", (), accepted_checkpoints=frozenset(), dependency_facts=(), dropped_item_ids=frozenset()),
        )
    match subject:
        case ItemActionSubject(subject_id):
            scope = query_models.DecisionScope(
                (subject_id,), (), (), (), (), (), (), (), (), read_current_amendments=False
            )
            kind = decision_models.ActionSubjectKind.ITEM
        case AttemptActionSubject(subject_id):
            scope = query_models.DecisionScope(
                (), (), (), (), (), (subject_id,), (), (), (), read_current_amendments=False
            )
            kind = decision_models.ActionSubjectKind.ATTEMPT
        case _ as unreachable:
            assert_never(unreachable)
    snapshot = reader.read_decision_facts(scope, observed_at).snapshot
    discovered = discover_current_actions(snapshot, role, lease_id=lease_id, generation=generation)
    if isinstance(discovered, DecisionFailure):
        return discovered
    return ActionSelection(
        tuple(
            action
            for action in discovered
            if action.capability.subject == subject_id
            and decision_models.action_semantics(action.kind).subject_kind == kind
            and routing.validate_action_route(snapshot, action) is None
        ),
        snapshot,
    )


def select_current_actions(
    reader: ports.WorkStore,
    role: decision_models.Role,
    *,
    observed_at: datetime,
    lease_id: LeaseId | None,
    generation: int | None,
    selection: ActionId | ActionSubject | None,
) -> (
    DecisionResult[
        ActionSelection,
        Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED],
    ]
    | routing.RouteClassificationRequired
):
    """Read only the facts needed for all actions, one subject, or one exact action."""

    if isinstance(selection, (ItemActionSubject, AttemptActionSubject)):
        return _select_subject_actions(reader, selection, role, observed_at, lease_id, generation)
    action_id = selection

    if role == decision_models.Role.OBSERVER or (
        role == decision_models.Role.PROJECT and action_id == ActionId("create-proposal:ledger")
    ):
        snapshot = LedgerSnapshot(
            "", (), accepted_checkpoints=frozenset(), dependency_facts=(), dropped_item_ids=frozenset()
        )
    elif action_id is not None:
        scope = action_identity_scope(action_id)
        if scope is None:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                f"Action '{action_id}' is not currently legal for this role and lease.",
                None,
            )
        snapshot = reader.read_decision_facts(scope, observed_at).snapshot
    elif role == decision_models.Role.PROJECT:
        snapshot = reader.read_current_action_snapshot(observed_at)
    elif lease_id is not None and generation is not None:
        snapshot = reader.read_leased_action_snapshot(role, lease_id, generation, observed_at)
    else:
        snapshot = LedgerSnapshot(
            "", (), accepted_checkpoints=frozenset(), dependency_facts=(), dropped_item_ids=frozenset()
        )
    discovered = discover_current_actions(snapshot, role, lease_id=lease_id, generation=generation)
    if isinstance(discovered, DecisionFailure):
        return discovered
    if action_id is None:
        return ActionSelection(
            tuple(action for action in discovered if routing.validate_action_route(snapshot, action) is None), snapshot
        )
    selected = tuple(action for action in discovered if decision_models.action_id(action) == action_id)
    if selected:
        if (refused := routing.validate_action_route(snapshot, selected[0])) is not None:
            return refused
        return ActionSelection(selected, snapshot)
    if (blocked := _blocked_base_sync(snapshot, role, action_id)) is not None:
        return blocked
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Action '{action_id}' is not currently legal for this role and lease.",
        None,
    )


def _blocked_base_sync(
    snapshot: LedgerSnapshot, role: decision_models.Role, action_id: ActionId
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Explain why a review-state attempt cannot select its base sync."""

    kind, _, subject = action_id.partition(":")
    if role != decision_models.Role.PROJECT or kind != decision_models.ActionKind.REBIND_ATTEMPT.value:
        return None
    return rebind_decisions.base_sync_unavailable(snapshot, AttemptId(subject))


@dataclass(frozen=True, slots=True)
class ActionSelection:
    actions: tuple[decision_models.Action, ...]
    snapshot: LedgerSnapshot


def select_exact_project_action[ActionT: decision_models.Action](
    reader: ports.WorkStore,
    kind: type[ActionT],
    action_id: ActionId,
    observed_at: datetime,
) -> (
    DecisionResult[
        ActionT,
        Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED],
    ]
    | routing.RouteClassificationRequired
):
    """Select the current legal project action of the caller's exact kind that the action identity names.

    The identity names its kind, so no current legal action of that kind with that identity is the same
    unavailable outcome as no current legal action with that identity.
    """

    selected = select_current_actions(
        reader,
        decision_models.Role.PROJECT,
        observed_at=observed_at,
        lease_id=None,
        generation=None,
        selection=action_id,
    )
    if isinstance(selected, routing.RouteClassificationRequired):
        return selected
    if isinstance(selected, DecisionFailure):
        return selected
    for action in selected.actions:
        if isinstance(action, kind):
            return action
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Action '{action_id}' is not currently legal for this role and lease.",
        None,
    )


def completion_candidate_recovery(
    selected: query_models.CompletionContextFacts,
) -> query_models.CompletionCandidateRequired | None:
    """Name missing current candidate evidence without starting delivery."""
    attempt = selected.attempt
    if (
        isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        and attempt.state == work_models.AttemptState.REVIEW
        and attempt.candidate_revision is not None
    ):
        return None
    if selected.continued_submission is not None and selected.continued_submission.ready_review is not None:
        return None
    return query_models.CompletionCandidateRequired(attempt.attempt_id)


@dataclass(frozen=True, slots=True)
class AcceptedEvidenceDamaged:
    """Accepted evidence a focused action projects is damaged, so no unchanged retry can succeed."""

    message: str
    observed: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]


@dataclass(frozen=True, slots=True)
class EligibleCompletion:
    """Verified focused evidence shared by completion discovery and exact input projection."""

    candidate: str | None
    packages: tuple[action_models.CompletionPackageView, ...]
    brief_sha256: str
    definition: stored_state.StoredDefinition
    disposition: work_brief_models.CheckpointDisposition
    continued_review: action_models.CompletionReviewView | None


type CompletionAvailability = (
    DecisionResult[EligibleCompletion, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]
    | AcceptedEvidenceDamaged
    | query_models.CompletionCandidateRequired
    | query_models.CompletionRecoveryRequired
)


def _completion_context_changed(
    attempt_id: AttemptId, message: str
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        message,
        FailureDetails(
            observed=(FailureFact("attempt_id", str(attempt_id)),),
            mismatches=(),
            retry=RetryDisposition.REFRESH_ACTION,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def read_completion_availability(
    reader: ports.WorkStore,
    artifacts: ArtifactReader,
    attempt_id: AttemptId,
) -> CompletionAvailability:
    """Read the selected attempt's completion eligibility and evidence.

    A completion context that changed since discovery is unavailable until it is read again; a missing accepted
    package reference is damaged stored evidence that no fresh read repairs.
    """
    completion = reader.read_completion_context(attempt_id)
    if completion is None:
        return _completion_context_changed(attempt_id, "Completion attempt disappeared; reinspect the focused action.")
    attempt = completion.attempt
    if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
        return _completion_context_changed(attempt_id, "Completion requires a current nonterminal attempt.")
    brief = work_briefs.decode_canonical_accepted_brief(artifacts.read(attempt.brief_reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Completion cannot read the accepted current brief: {brief.message} Diagnose that artifact before retrying.",
            FailureDetails(
                observed=(FailureFact("accepted_brief_artifact_ref_id", int(attempt.brief_artifact_ref_id)),),
                mismatches=(),
                retry=RetryDisposition.REFRESH_ACTION,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    if isinstance(brief, work_brief_models.ReadOnlyWorkBrief):
        return query_models.CompletionRecoveryRequired(attempt.attempt_id, work_briefs.READ_ONLY_BRIEF_RECOVERY)
    disposition = work_briefs.accepted_brief_disposition(brief)
    historic = completion.continued_submission
    if isinstance(disposition, work_brief_models.ContinueCheckpointDisposition) and (
        attempt.state != work_models.AttemptState.REVIEW and (historic is None or historic.ready_review is None)
    ):
        return query_models.CompletionRecoveryRequired(
            attempt.attempt_id,
            "The accepted brief marks this checkpoint as continuing work, and no applicable prior ready review was found. "
            f"Remaining work:\n{disposition.remaining_work}",
        )
    if (recovery := completion_candidate_recovery(completion)) is not None:
        return recovery
    packages: list[action_models.CompletionPackageView] = []
    for checkpoint in completion.checkpoints:
        reference = checkpoint.package_reference
        if reference is None:
            return AcceptedEvidenceDamaged(
                "An accepted checkpoint package reference is missing. Report this accepted evidence defect to the "
                "human; do not retry unchanged or reconstruct the package.",
                (
                    FailureFact("attempt_id", str(attempt.attempt_id)),
                    FailureFact("checkpoint_history_id", int(checkpoint.receipt.history_id)),
                ),
                (FailureMismatch("checkpoint_package_reference", "accepted package reference", None),),
            )
        packages.append(
            action_models.CompletionPackageView(
                int(checkpoint.receipt.history_id),
                reference.content_sha256,
                int(reference.artifact_ref_id),
                reference.selector,
                reference.size_bytes,
            )
        )
    candidate = attempt.candidate_revision
    continued_review = None
    if historic is not None and (reference := historic.ready_review) is not None:
        ready = work_briefs.decode_canonical_candidate_review(artifacts.read(reference))
        if isinstance(ready, work_brief_models.WorkBriefFailure) or (
            ready.attempt_id != str(attempt.attempt_id)
            or ready.candidate_snapshot.content_sha256 != historic.snapshot.reference.content_sha256
            or ready.accepted_brief.content_sha256 != attempt.brief_reference.content_sha256
        ):
            return query_models.CompletionRecoveryRequired(
                attempt.attempt_id,
                f"Historical ready review '{reference.selector}' does not match the current brief and continued submission.",
            )
        candidate = ready.candidate
        continued_review = action_models.CompletionReviewView(
            int(reference.artifact_ref_id),
            reference.selector,
            reference.content_sha256,
            reference.size_bytes,
            int(historic.acceptance.history_id),
            ready.reviewer_task_id,
            ready.result_sha256,
            ready.review_sha256,
        )
    definition = reader.read_item_definition(attempt.work_item_id).definition
    if definition is None or (definition.revision, definition.digest) != (
        attempt.accepted_scope_revision,
        attempt.accepted_scope_digest,
    ):
        return _completion_context_changed(
            attempt.attempt_id, "The completion definition changed. Rediscover this action."
        )
    return EligibleCompletion(
        candidate,
        tuple(packages),
        attempt.brief_reference.content_sha256,
        definition.definition,
        disposition,
        continued_review,
    )


def completion_input_contract(
    completion: EligibleCompletion, semantics: action_models.ActionSemanticsView
) -> action_models.CompletionInputContractView:
    disposition = completion.disposition
    return action_models.CompletionInputContractView(
        decision_models.ActionKind.COMPLETE,
        semantics,
        msgspec.json.schema(action_models.ReviewedCompleteInputPayload),
        completion.candidate,
        completion.packages,
        completion.brief_sha256,
        tuple(str(row.obligation_id) for row in completion.definition.obligations)
        if isinstance(completion.definition, work_models.WorkItemDefinition)
        else (),
        tuple(step.step_id for step in disposition.steps)
        if isinstance(disposition, work_brief_models.FinalHumanStepsDisposition)
        else (),
        disposition.remaining_work
        if isinstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        else None,
        completion.continued_review,
    )


def encoded_action_input_schema(kind: decision_models.ActionKind) -> bytes | None:
    """Return the canonical strict payload schema, or no generic transition payload for a separately owned operation."""

    schema = action_models.action_payload_schema(kind)
    return None if schema is None else msgspec.json.encode(schema, order="sorted")


def project_action_semantics(semantics: decision_models.ActionSemantics) -> action_models.ActionSemanticsView:
    return action_models.ActionSemanticsView(
        semantics.use_case,
        semantics.lifecycle_effect,
        semantics.permitted_roles,
        semantics.subject_kind,
        semantics.lifecycle_precondition,
        semantics.practical_result,
    )


@overload
def project_action(
    action: decision_models.Action, *, include_input_contract: Literal[True]
) -> action_models.ActionView: ...


@overload
def project_action(
    action: decision_models.Action, *, include_input_contract: Literal[False]
) -> action_models.ActionSummaryView: ...


@overload
def project_action(
    action: decision_models.Action, *, include_input_contract: bool
) -> action_models.ProjectedActionView: ...


def project_action(
    action: decision_models.Action, *, include_input_contract: bool
) -> action_models.ProjectedActionView:
    """Project one action and its shared payload contract without transport concerns."""

    capability = action.capability
    semantics = project_action_semantics(decision_models.action_semantics(action.kind))
    match capability.authorization:
        case None:
            authorization: action_models.ActionAuthorization = "observer"
        case decision_models.AuthorizationKind.PROJECT:
            authorization = "project"
        case decision_models.AuthorizationKind.ATTEMPT:
            authorization = "attempt"
        case decision_models.AuthorizationKind.PREPARATION:
            authorization = "preparation"
        case _ as unreachable:
            assert_never(unreachable)
    common = (
        action.kind,
        capability.subject,
        capability.label,
        capability.subject_revision if isinstance(capability, decision_models.MutationActionCapability) else None,
        authorization,
        capability.lease_id,
        capability.command_authority.generation
        if capability.command_authority is not None
        else capability.preparation_authority.generation
        if capability.preparation_authority is not None
        else None,
        semantics,
    )
    if not include_input_contract:
        return action_models.ActionSummaryView(*common, None)
    return action_models.ActionView(
        *common,
        action_models.InputContractView(
            action.kind,
            semantics,
            msgspec.UNSET
            if (schema := encoded_action_input_schema(action.kind)) is None
            else msgspec.json.decode(schema, type=action_models.JsonSchema),
        ),
    )
