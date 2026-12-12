import hashlib
from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Literal, Protocol, assert_never

import msgspec

from pinboard.application import (
    artifact_identity,
    query_models,
    stored_state,
    work_brief_compatibility_models,
    work_brief_models,
)
from pinboard.application.artifact_publication import (
    AcceptedArtifactPublication,
    AcceptedEvidencePublication,
    ArtifactAcceptanceFailure,
    ArtifactPublisher,
    ArtifactReader,
    ArtifactWriteFailure,
    PublishedArtifactRejected,
    publish_accepted_artifact,
    publish_accepted_evidence,
)
from pinboard.application.artifacts import (
    BriefArtifactRef,
    CurrentAttemptWorkBriefIdentity,
    NewArtifact,
    WorkBriefIdentity,
)
from pinboard.application.brief_source_models import BriefSourceFailure, BriefSourcePlan, authority_selector
from pinboard.application.brief_sources import BriefSourceSelector
from pinboard.application.ports import StaleWriteCode, WorkStore
from pinboard.domain import work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CheckpointId, WorkItemId

type CheckpointWorkBriefValue = (
    work_brief_models.WorkBrief
    | work_brief_models.CompatibilityWorkBriefV4
    | work_brief_compatibility_models.HistoricalWorkBriefV3
    | work_brief_compatibility_models.HistoricalWorkBriefV2
)
type HistoricalWorkBriefValue = CheckpointWorkBriefValue | work_brief_models.SmallWorkBrief


V4_RECOVERY = (
    "pinboard-work-brief/v4 is read-only. Request a pinboard-work-brief/v5 starter from pinboard_brief_contract "
    "(small starter for small items without checkpoints). Publish a fresh brief without inferring provenance. "
    "For an unfinished attempt inspect pinboard_attempt_inspect, return a protected candidate for correction "
    "if necessary, then use an available rebind or revised-brief resume and obtain fresh review."
)
_SMALL_BRIEF_SCHEMA = "pinboard-small-work-brief/v1"
_SMALL_BRIEF_NOT_STANDARD = (
    "The accepted brief is a pinboard-small-work-brief/v1 brief, which this operation does not take. "
    "Small items take no worker dispatch, brief review, checkpoint package or correction dispatch: the owning "
    "coordinator acquires attempt authority with its own identity, edits, submits for review and releases, then "
    "commissions one independent candidate review; corrections are made inline the same way."
)


def publish_work_brief(
    store: WorkStore,
    publisher: ArtifactPublisher,
    brief: work_brief_models.AcceptedBrief,
    accepted_at: datetime,
) -> (
    AcceptedArtifactPublication
    | ArtifactAcceptanceFailure
    | ArtifactWriteFailure
    | PublishedArtifactRejected
    | DecisionFailure[StaleWriteCode]
    | work_brief_models.WorkBriefFailure
):
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _invalid(V4_RECOVERY)
    if (failure := validate_current_brief_definition(store, brief)) is not None:
        return failure
    if (failure := _validate_brief_route(store, brief)) is not None:
        return failure
    if (failure := _validate_contract_reference_form(brief)) is not None:
        return failure
    return publish_accepted_artifact(
        store,
        publisher,
        NewArtifact(
            work_models.ArtifactKind.BRIEF,
            brief.attempt_id,
            brief.artifact_revision,
            ".json",
            canonical_work_brief_bytes(brief),
        ),
        accepted_at,
        artifact_identity.AttemptMembership(AttemptId(brief.attempt_id), artifact_identity.AttemptRole.SOURCE),
    )


def _invalid(message: str) -> work_brief_models.WorkBriefFailure:
    return work_brief_models.WorkBriefFailure(work_brief_models.WorkBriefErrorCode.BRIEF_INVALID, message)


def _canonical_bytes[T](value: T) -> bytes:
    return msgspec.json.encode(value, order="sorted")


def _owner_key(owner: work_brief_models.CoverageOwner) -> tuple[str, str | int]:
    match owner:
        case work_brief_models.ContractRefCoverageOwner(contract=position):
            return "contract-ref", position
        case work_brief_models.CompatibilityInvariantCoverageOwner(contract_invariant=invariant):
            return "contract", invariant
        case work_brief_models.AcceptanceCoverageOwner(criterion=criterion):
            return "acceptance", criterion
        case work_brief_models.DeferredCoverageOwner(deferral_id=deferral_id):
            return "deferred", deferral_id
        case work_brief_models.NotApplicableCoverageOwner(reason=reason):
            return "not-applicable", reason
        case _ as unreachable:
            assert_never(unreachable)


def _brief_schema(data: bytes) -> str | None:
    """Read only the schema discriminator; raises msgspec.DecodeError for non-object bytes."""
    schema_raw = msgspec.json.decode(data, type=dict[str, msgspec.Raw]).get("schema")
    return None if schema_raw is None else msgspec.json.decode(schema_raw, type=str)


def canonical_work_brief_bytes(
    brief: work_brief_models.ReadableWorkBrief | work_brief_models.SmallWorkBrief,
) -> bytes:
    return _canonical_bytes(brief) + b"\n"


def decode_accepted_brief(data: bytes) -> work_brief_models.AcceptedBrief:
    """Decode stored evidence including read-only v4. Invalid bytes raise msgspec.DecodeError."""
    schema = _brief_schema(data)
    if schema == "pinboard-work-brief/v4":
        return msgspec.json.decode(data, type=work_brief_models.CompatibilityWorkBriefV4)
    return (
        msgspec.json.decode(data, type=work_brief_models.SmallWorkBrief)
        if schema == _SMALL_BRIEF_SCHEMA
        else msgspec.json.decode(data, type=work_brief_models.WorkBrief)
    )


def decode_canonical_accepted_brief(
    data: bytes,
) -> work_brief_models.WorkBriefResult[work_brief_models.AcceptedBrief]:
    """Decode a current accepted brief by its schema field, leaving every stored v4 brief's bytes unchanged."""
    try:
        brief = decode_accepted_brief(data)
    except msgspec.DecodeError as error:
        return _invalid(f"Cannot decode canonical work brief: {error}")
    if data != canonical_work_brief_bytes(brief):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.BRIEF_NOT_CANONICAL,
            "Accepted work brief bytes are not the canonical msgspec encoding.",
        )
    return brief


def decode_canonical_work_brief(data: bytes) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBrief]:
    """Decode a dispatchable standard brief and name the recovery path for other shapes."""
    brief = decode_canonical_accepted_brief(data)
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return _invalid(_SMALL_BRIEF_NOT_STANDARD)
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _invalid(V4_RECOVERY)
    return brief


def accepted_brief_checkpoint_id(brief: work_brief_models.AcceptedBrief) -> str:
    match brief:
        case (
            work_brief_models.WorkBrief(checkpoint=checkpoint)
            | work_brief_models.CompatibilityWorkBriefV4(checkpoint=checkpoint)
        ):
            return checkpoint.checkpoint_id
        case work_brief_models.SmallWorkBrief():
            return work_brief_models.SMALL_BRIEF_CHECKPOINT_ID
        case _ as unreachable:
            assert_never(unreachable)


def accepted_brief_checkpoint_title(brief: work_brief_models.AcceptedBrief) -> str:
    match brief:
        case (
            work_brief_models.WorkBrief(checkpoint=checkpoint)
            | work_brief_models.CompatibilityWorkBriefV4(checkpoint=checkpoint)
        ):
            return checkpoint.title
        case work_brief_models.SmallWorkBrief(title=title):
            return title
        case _ as unreachable:
            assert_never(unreachable)


def accepted_brief_disposition(brief: work_brief_models.AcceptedBrief) -> work_brief_models.CheckpointDisposition:
    """Return the checkpoint disposition; a small brief's implicit checkpoint is always terminal."""
    match brief:
        case (
            work_brief_models.WorkBrief(checkpoint=checkpoint)
            | work_brief_models.CompatibilityWorkBriefV4(checkpoint=checkpoint)
        ):
            return checkpoint.disposition
        case work_brief_models.SmallWorkBrief():
            return work_brief_models.TerminalCheckpointDisposition()
        case _ as unreachable:
            assert_never(unreachable)


def decode_canonical_historical_work_brief(
    data: bytes,
) -> work_brief_models.WorkBriefResult[HistoricalWorkBriefValue]:
    """Read exact original facts for archive, checkpoint and completion closure only."""
    try:
        schema = _brief_schema(data)
        if schema in ("pinboard-work-brief/v2", "pinboard-work-brief/v3"):
            brief = (
                msgspec.json.decode(data, type=work_brief_compatibility_models.HistoricalWorkBriefV2)
                if schema == "pinboard-work-brief/v2"
                else msgspec.json.decode(data, type=work_brief_compatibility_models.HistoricalWorkBriefV3)
            )
            if data != canonical_work_brief_bytes(brief):
                return work_brief_models.WorkBriefFailure(
                    work_brief_models.WorkBriefErrorCode.BRIEF_NOT_CANONICAL,
                    "Historical work brief bytes are not the canonical msgspec encoding.",
                )
            return brief
    except msgspec.DecodeError as error:
        return _invalid(f"Cannot decode historical work brief facts: {error}")
    return decode_canonical_accepted_brief(data)


def _validate_checkout_selection(
    definition: work_models.WorkItemDefinition,
    selection: work_models.CheckoutSelection,
) -> work_brief_models.WorkBriefFailure | None:
    expected_selection = {
        work_models.CheckoutPolicy.MAIN: work_models.CheckoutSelection.MAIN,
        work_models.CheckoutPolicy.ISOLATED: work_models.CheckoutSelection.ISOLATED,
    }.get(definition.checkout_policy)
    if expected_selection is not None and selection != expected_selection:
        return _invalid("The resolved checkout selection does not match the fixed definition policy.")
    return None


def validate_definition_brief_agreement(
    definition: work_models.WorkItemDefinition,
    brief: work_brief_models.AcceptedBrief,
) -> work_brief_models.WorkBriefFailure | None:
    match brief:
        case work_brief_models.CompatibilityWorkBriefV4():
            return _invalid(V4_RECOVERY)
        case work_brief_models.WorkBrief():
            for entry in brief.exclusions:
                if isinstance(entry, work_brief_models.ItemNonScope) and (
                    entry.position > len(definition.non_scope) or definition.non_scope[entry.position - 1] != entry.text
                ):
                    return _invalid(
                        f"Copy exact non_scope text at 1-based position {entry.position} from the accepted item definition or correct that position."
                    )
            return _validate_definition_work_brief_agreement(definition, brief)
        case work_brief_models.SmallWorkBrief():
            if (
                failure := _obligation_mapping_failure(
                    definition,
                    work_brief_models.small_brief_obligation_ids(brief),
                    "Small-brief scope entries must together discharge every accepted obligation exactly once",
                )
            ) is not None:
                return failure
            return _validate_checkout_selection(definition, brief.checkout_selection)
        case _ as unreachable:
            assert_never(unreachable)


def _obligation_mapping_failure(
    definition: work_models.WorkItemDefinition, observed_ids: tuple[str, ...], requirement: str
) -> work_brief_models.WorkBriefFailure | None:
    """Refuse a mapping that misses, invents or repeats an accepted obligation, naming each such ID."""
    expected_ids = {str(value.obligation_id) for value in definition.obligations}
    duplicated = sorted({value for value in observed_ids if observed_ids.count(value) > 1})
    if not duplicated and set(observed_ids) == expected_ids:
        return None
    missing = ", ".join(sorted(expected_ids - set(observed_ids))) or "none"
    unknown = ", ".join(sorted(set(observed_ids) - expected_ids)) or "none"
    return _invalid(
        f"{requirement} (missing: {missing}; not accepted: {unknown}; duplicated: {', '.join(duplicated) or 'none'})."
    )


def _validate_definition_work_brief_agreement(
    definition: work_models.WorkItemDefinition,
    brief: work_brief_models.WorkBrief,
) -> work_brief_models.WorkBriefFailure | None:
    if (
        failure := _obligation_mapping_failure(
            definition,
            tuple(value.obligation_id for value in brief.obligation_correspondence),
            "Obligation correspondence must contain exactly one row for every accepted obligation",
        )
    ) is not None:
        return failure
    policies = {value.obligation_id: value.deferral_policy for value in definition.obligations}
    if any(
        isinstance(row.target, work_brief_models.DeferralObligationTarget)
        and policies[work_models.ObligationId(row.obligation_id)] == work_models.ObligationDeferralPolicy.FORBIDDEN
        for row in brief.obligation_correspondence
    ):
        return _invalid("An obligation whose deferral is forbidden cannot map to a deferral.")
    if (failure := _validate_checkout_selection(definition, brief.checkout_selection)) is not None:
        return failure
    if definition.checkpoints:
        checkpoint_id = CheckpointId(brief.checkpoint.checkpoint_id)
        if checkpoint_id not in definition.checkpoints:
            declared = ", ".join(str(value) for value in definition.checkpoints)
            return _invalid(
                f"Work brief checkpoint {brief.checkpoint.checkpoint_id} is not declared in the item definition's checkpoints ({declared})."
            )
        checkpoint_index = definition.checkpoints.index(checkpoint_id)
        remaining_checkpoints = definition.checkpoints[checkpoint_index + 1 :]
        if remaining_checkpoints:
            if not isinstance(brief.checkpoint.disposition, work_brief_models.ContinueCheckpointDisposition):
                remaining_names = ", ".join(str(value) for value in remaining_checkpoints)
                return _invalid(
                    f"Work brief checkpoint {brief.checkpoint.checkpoint_id} precedes remaining declared checkpoints ({remaining_names}) and must use a continue disposition."
                )
            missing_checkpoints = tuple(
                str(value)
                for value in remaining_checkpoints
                if str(value) not in brief.checkpoint.disposition.remaining_work
            )
            if missing_checkpoints:
                missing_names = ", ".join(missing_checkpoints)
                return _invalid(
                    f"Work brief checkpoint disposition.remaining_work must name every remaining declared checkpoint ID ({missing_names})."
                )
    return None


def validate_current_brief_definition(
    store: WorkStore,
    brief: work_brief_models.AcceptedBrief,
) -> work_brief_models.WorkBriefFailure | None:
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _invalid(V4_RECOVERY)
    if isinstance(brief, work_brief_models.WorkBrief) and (owners := phasing_owners(brief)):
        definitions = store.read_brief_definitions(brief_definition_ids(brief, owners))
        return check_brief_definitions(brief, owners, definitions)
    definition = store.read_item_definition(WorkItemId(brief.item_id)).definition
    return check_current_scope(brief, definition)


def phasing_owners(brief: work_brief_models.AcceptedBrief) -> tuple[work_brief_models.OwningItem, ...]:
    if not isinstance(brief, work_brief_models.WorkBrief):
        return ()
    return tuple(
        entry.owner
        for entry in brief.exclusions
        if isinstance(entry, work_brief_models.CheckpointPhasing)
        and isinstance(entry.owner, work_brief_models.OwningItem)
    )


def brief_definition_ids(
    brief: work_brief_models.WorkBrief, owners: tuple[work_brief_models.OwningItem, ...]
) -> tuple[WorkItemId, ...]:
    return tuple(dict.fromkeys((WorkItemId(brief.item_id), *(WorkItemId(owner.item_id) for owner in owners))))


def check_brief_definitions(
    brief: work_brief_models.WorkBrief,
    owners: tuple[work_brief_models.OwningItem, ...],
    definitions: Mapping[WorkItemId, stored_state.ItemDefinitionRevision],
) -> work_brief_models.WorkBriefFailure | None:
    if (failure := check_phasing_owners(owners, definitions)) is not None:
        return failure
    return check_current_scope(brief, definitions.get(WorkItemId(brief.item_id)))


def check_phasing_owners(
    owners: tuple[work_brief_models.OwningItem, ...],
    definitions: Mapping[WorkItemId, stored_state.ItemDefinitionRevision],
) -> work_brief_models.WorkBriefFailure | None:
    for owner in owners:
        selected = definitions.get(WorkItemId(owner.item_id))
        if (
            selected is None
            or not isinstance(selected.definition, work_models.WorkItemDefinition)
            or selected.revision != owner.accepted_scope.revision
            or selected.digest != owner.accepted_scope.digest
            or not any(
                value.obligation_id == owner.obligation_id and value.statement == owner.statement
                for value in selected.definition.obligations
            )
        ):
            return _invalid(
                f"Check '{owner.item_id}' with pinboard_item_status. A dropped or superseded item cannot carry checkpoint phasing. Read the current owner with pinboard_item_definition and copy its revision, digest and exact obligation '{owner.obligation_id}' statement."
            )
    return None


def check_current_scope(
    brief: work_brief_models.AcceptedBrief, definition: stored_state.ItemDefinitionRevision | None
) -> work_brief_models.WorkBriefFailure | None:
    if (
        definition is None
        or not isinstance(definition.definition, work_models.WorkItemDefinition)
        or definition.revision != brief.accepted_scope.revision
        or definition.digest != brief.accepted_scope.digest
    ):
        return _invalid("The work brief does not name the exact current accepted definition.")
    return validate_definition_brief_agreement(definition.definition, brief)


def takes_small_brief(route: work_models.RouteFacts | None) -> bool:
    """Whether a definition with these recorded route facts takes the small brief rather than a v5 brief."""
    return route is not None and route.size_class == work_models.SizeClass.SMALL and not route.declares_checkpoints


def _validate_brief_route(
    store: WorkStore,
    brief: work_brief_models.CurrentBrief,
) -> work_brief_models.WorkBriefFailure | None:
    """Require the small brief exactly for a recorded small item that declares no checkpoints.

    Executing an older standard brief requires a fresh publication on the current route.
    """
    selected = store.read_item_definition(WorkItemId(brief.item_id)).definition
    route = (
        selected.definition.route_facts
        if selected is not None and isinstance(selected.definition, work_models.WorkItemDefinition)
        else None
    )
    qualifies = takes_small_brief(route)
    match brief:
        case work_brief_models.WorkBrief():
            if qualifies:
                return _invalid(
                    f"Item '{brief.item_id}' records size_class small and declares no checkpoints, so it takes a "
                    "pinboard-small-work-brief/v1 brief that its coordinator delivers inline. Request the small "
                    "starter from pinboard_brief_contract and publish that brief instead of a v5 brief."
                )
        case work_brief_models.SmallWorkBrief():
            if not qualifies:
                observed = (
                    "is unclassified"
                    if route is None
                    else f"records size_class {route.size_class.value} and "
                    + ("declares checkpoints" if route.declares_checkpoints else "declares no checkpoints")
                )
                return _invalid(
                    f"Item '{brief.item_id}' cannot take a small brief: its current definition {observed}. A small "
                    "brief requires recorded size_class small and no declared checkpoints; publish a "
                    "pinboard-work-brief/v5 brief with a local or cross-boundary checkpoint instead."
                )
        case _ as unreachable:
            assert_never(unreachable)
    return None


def _validate_contract_reference_form(
    brief: work_brief_models.CurrentBrief,
) -> work_brief_models.WorkBriefFailure | None:
    """Require references by position at publication. Historical evidence can still use invariant text."""
    match brief:
        case work_brief_models.SmallWorkBrief():
            return None
        case work_brief_models.WorkBrief(checkpoint=checkpoint, obligation_correspondence=correspondence):
            pass
        case _ as unreachable:
            assert_never(unreachable)
    rows = [
        f"obligation_correspondence {row.obligation_id}"
        for row in correspondence
        if isinstance(row.target, work_brief_models.CompatibilityInvariantObligationTarget)
    ]
    if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        rows.extend(
            f"coverage {record.authority_id}#{record.family}"
            for record in checkpoint.coverage
            if isinstance(record.owner, work_brief_models.CompatibilityInvariantCoverageOwner)
        )
    if not rows:
        return None
    return _invalid(
        "New briefs reference contracts by position instead of repeating invariant text: replace "
        '{"disposition": "contract", "contract_invariant": ...} with {"disposition": "contract-ref", "contract": <n>} '
        'and {"kind": "contract", "invariant": ...} with {"kind": "contract-ref", "contract": <n>}, where <n> is the '
        f"contract's 1-based position in checkpoint.contracts (invariant-text rows: {'; '.join(rows)})."
    )


def validate_executable_work_brief(
    store: WorkStore,
    brief: work_brief_models.AcceptedBrief,
    observed_checkout: work_models.CheckoutSelection,
) -> work_brief_models.WorkBriefFailure | None:
    """Require the exact current definition, current brief schema, and selected checkout."""

    if (failure := validate_current_brief_definition(store, brief)) is not None:
        return failure
    if brief.checkout_selection != observed_checkout:
        return _invalid("The selected source checkout does not match the checkout recorded by the work brief.")
    return None


def canonical_checkpoint_bytes(checkpoint: work_brief_models.ReadableCheckpoint) -> bytes:
    return _canonical_bytes(checkpoint)


def canonical_reviewed_authority_set_bytes(authorities: tuple[work_brief_models.ReviewedAuthority, ...]) -> bytes:
    return _canonical_bytes(authorities)


def validate_reviewed_authority_digests(
    select_source: BriefSourceSelector,
    authorities: tuple[work_brief_models.ReviewedAuthority, ...],
) -> work_brief_models.ReviewedAuthorityValidationFailure | None:
    for authority in authorities:
        selected = select_source(authority_selector(authority.selector), True)
        if isinstance(selected, BriefSourceFailure):
            return work_brief_models.ReviewedAuthoritySelectionFailure(
                authority.authority_id,
                authority.selector,
                selected.message,
            )
        observed_sha256 = hashlib.sha256(selected.content).hexdigest()
        if observed_sha256 != authority.reviewed_sha256:
            return work_brief_models.ReviewedAuthorityDigestMismatch(
                authority.authority_id,
                authority.selector,
                authority.reviewed_sha256,
                observed_sha256,
            )
    return None


def decode_work_brief_review(data: bytes) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBriefReview]:
    try:
        return msgspec.json.decode(data, type=work_brief_models.WorkBriefReview)
    except (msgspec.DecodeError, ValueError) as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            f"Cannot decode canonical work brief review: {error}",
        )


def canonical_work_brief_review_bytes(review: work_brief_models.WorkBriefReview) -> bytes:
    return _canonical_bytes(review) + b"\n"


def canonical_correction_source_review_bytes(
    review: (
        work_brief_models.CorrectionSourceReview
        | work_brief_models.ReusedCoverageCorrectionReview
        | work_brief_models.LocalCorrectionSourceReview
    ),
) -> bytes:
    return _canonical_bytes(review) + b"\n"


def validate_reused_coverage_correction_review(
    review: work_brief_models.ReusedCoverageCorrectionReview,
    brief: work_brief_models.WorkBrief,
) -> work_brief_models.WorkBriefFailure | None:
    if not isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            "Coverage reuse requires a cross-boundary checkpoint.",
        )
    if review.reviewer_task_id == brief.owner_task_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT,
            "The correction reviewer must be a different task from the attempt owner.",
        )
    if review.accepted_brief_sha256 != hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest():
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Correction review is not bound to the exact accepted brief.",
        )
    return None


def validate_local_correction_source_review(
    review: work_brief_models.LocalCorrectionSourceReview,
    brief: work_brief_models.WorkBrief,
) -> work_brief_models.WorkBriefFailure | None:
    if not isinstance(brief.checkpoint, work_brief_models.LocalCheckpoint):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            "Local correction review requires a local checkpoint.",
        )
    if review.reviewer_task_id == brief.owner_task_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT,
            "The local correction reviewer must be a different task from the attempt owner.",
        )
    if review.accepted_brief_sha256 != hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest():
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Local correction review is not bound to the exact accepted brief.",
        )
    return None


def canonical_candidate_review_bytes(review: work_brief_models.CandidateReview) -> bytes:
    return _canonical_bytes(review) + b"\n"


def decode_canonical_candidate_review(
    data: bytes,
) -> work_brief_models.WorkBriefResult[work_brief_models.CandidateReview]:
    try:
        review = msgspec.json.decode(data, type=work_brief_models.CandidateReview)
    except (msgspec.DecodeError, ValueError) as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            f"Cannot decode canonical candidate review: {error}",
        )
    if data != canonical_candidate_review_bytes(review):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL,
            "Accepted candidate review bytes are not the canonical msgspec encoding.",
        )
    return review


def candidate_review_key(
    attempt_id: str,
    candidate: str,
    candidate_snapshot_sha256: str,
    accepted_brief_sha256: str,
    result_sha256: str,
    review_sha256: str,
) -> str:
    identity = _canonical_bytes(
        (
            "pinboard-candidate-review/v2",
            attempt_id,
            candidate,
            candidate_snapshot_sha256,
            accepted_brief_sha256,
            result_sha256,
            review_sha256,
        )
    )
    return f"candidate-review-{hashlib.sha256(identity).hexdigest()}"


def validate_candidate_review(
    review: work_brief_models.CandidateReview,
    *,
    brief: work_brief_models.AcceptedBrief,
    candidate: str,
    candidate_snapshot: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference,
    accepted_brief: stored_state.ArtifactReference | BriefArtifactRef,
    result_sha256: str,
    review_sha256: str,
) -> work_brief_models.WorkBriefFailure | None:
    snapshot = review.candidate_snapshot
    selected_brief = review.accepted_brief
    if (
        review.attempt_id,
        review.item_id,
        review.candidate,
        review.result_sha256,
        review.review_sha256,
    ) != (
        brief.attempt_id,
        brief.item_id,
        candidate,
        result_sha256,
        review_sha256,
    ):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Candidate review is not bound to the current attempt, candidate, result, and review bytes.",
        )
    if review.reviewer_task_id == brief.owner_task_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT,
            "The candidate reviewer must be a different task from the attempt owner.",
        )
    if (
        snapshot.key,
        snapshot.revision,
        snapshot.selector,
        snapshot.content_sha256,
        snapshot.size_bytes,
        selected_brief.key,
        selected_brief.revision,
        selected_brief.selector,
        selected_brief.content_sha256,
        selected_brief.size_bytes,
    ) != (
        candidate_snapshot.key,
        candidate_snapshot.revision,
        candidate_snapshot.selector,
        candidate_snapshot.content_sha256,
        candidate_snapshot.size_bytes,
        accepted_brief.key,
        accepted_brief.revision,
        accepted_brief.selector,
        accepted_brief.content_sha256,
        accepted_brief.size_bytes,
    ):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Candidate review is not bound to the current accepted candidate snapshot and brief.",
        )
    return None


def decode_canonical_work_brief_review(
    data: bytes,
) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBriefReview]:
    review = decode_work_brief_review(data)
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return review
    if data != canonical_work_brief_review_bytes(review):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL,
            "Accepted work brief review bytes are not the canonical msgspec encoding.",
        )
    return review


def decode_work_brief_review_needs_correction(
    data: bytes,
) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBriefReviewNeedsCorrection]:
    try:
        return msgspec.json.decode(data, type=work_brief_models.WorkBriefReviewNeedsCorrection)
    except msgspec.DecodeError as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            f"Cannot decode canonical needs-correction work brief review: {error}",
        )


def canonical_work_brief_review_needs_correction_bytes(
    review: work_brief_models.WorkBriefReviewNeedsCorrection,
) -> bytes:
    return _canonical_bytes(review) + b"\n"


def decode_canonical_work_brief_review_needs_correction(
    data: bytes,
) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBriefReviewNeedsCorrection]:
    review = decode_work_brief_review_needs_correction(data)
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return review
    if data != canonical_work_brief_review_needs_correction_bytes(review):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL,
            "Accepted needs-correction work brief review bytes are not the canonical msgspec encoding.",
        )
    return review


def needs_correction_review_key(
    brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4,
    checkpoint: work_brief_models.CrossBoundaryCheckpoint,
) -> str:
    brief_sha256 = hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest()
    checkpoint_sha256 = hashlib.sha256(canonical_checkpoint_bytes(checkpoint)).hexdigest()
    identity_sha256 = hashlib.sha256(
        _canonical_bytes((brief.attempt_id, checkpoint.checkpoint_id, brief_sha256, checkpoint_sha256))
    ).hexdigest()
    return f"brief-review-needs-correction-{identity_sha256}"


def reviewed_authorities_from_source_plan(
    plan: BriefSourcePlan,
) -> tuple[work_brief_models.ReviewedAuthority, ...]:
    """Project verified planned sources 1-to-1 into ReviewedAuthority entries without re-hashing live files."""
    return tuple(
        work_brief_models.ReviewedAuthority(
            source.authority_id,
            source.selector,
            source.selected_sha256,
            source.families,
        )
        for source in plan.sources
    )


def diff_reviewed_authorities(
    previous: tuple[work_brief_models.ReviewedAuthority, ...],
    current: tuple[work_brief_models.ReviewedAuthority, ...],
) -> tuple[work_brief_models.BriefDraftAuthorityChange, ...]:
    """Report exact authority changes between a previous reviewed set and a refreshed set."""
    previous_by_id = {authority.authority_id: authority for authority in previous}
    current_by_id = {authority.authority_id: authority for authority in current}
    changes: list[work_brief_models.BriefDraftAuthorityChange] = []
    for authority in current:
        prior = previous_by_id.get(authority.authority_id)
        if prior is None:
            changes.append(
                work_brief_models.BriefDraftAuthorityChange(
                    authority.authority_id,
                    authority.selector,
                    None,
                    authority.reviewed_sha256,
                    "added",
                )
            )
        elif prior.reviewed_sha256 != authority.reviewed_sha256:
            changes.append(
                work_brief_models.BriefDraftAuthorityChange(
                    authority.authority_id,
                    authority.selector,
                    prior.reviewed_sha256,
                    authority.reviewed_sha256,
                    "digest-changed",
                )
            )
        elif prior.selector != authority.selector or prior.families != authority.families:
            changes.append(
                work_brief_models.BriefDraftAuthorityChange(
                    authority.authority_id,
                    authority.selector,
                    prior.reviewed_sha256,
                    authority.reviewed_sha256,
                    "metadata-changed",
                )
            )
    changes.extend(
        work_brief_models.BriefDraftAuthorityChange(
            authority.authority_id,
            authority.selector,
            authority.reviewed_sha256,
            None,
            "removed",
        )
        for authority in previous
        if authority.authority_id not in current_by_id
    )
    return tuple(changes)


def _source_plan_base_error(plan: BriefSourcePlan, base_revision: str) -> work_brief_models.WorkBriefFailure | None:
    if plan.revision is not None and plan.revision != base_revision:
        return _invalid(
            f"source_plan revision '{plan.revision}' differs from brief base_revision '{base_revision}'. "
            "Plan and review sources at the exact base before binding."
        )
    return None


def bind_source_plan_to_brief_bytes(
    data: bytes,
    plan: BriefSourcePlan,
) -> work_brief_models.WorkBriefResult[work_brief_models.WorkBrief]:
    """Replace checkpoint.reviewed_authorities from a verified source plan, then strictly decode WorkBrief."""
    try:
        raw_brief = msgspec.json.decode(data, type=dict[str, msgspec.Raw])
        schema_raw = raw_brief.get("schema")
        schema = None if schema_raw is None else msgspec.json.decode(schema_raw, type=str)
    except msgspec.DecodeError as error:
        return _invalid(f"Cannot decode work brief JSON: {error}")
    if schema != "pinboard-work-brief/v5":
        return _invalid(
            "source_plan binding applies only to pinboard-work-brief/v5 briefs with a cross-boundary checkpoint; "
            "omit source_plan for small or local briefs."
        )
    checkpoint_raw = raw_brief.get("checkpoint")
    if checkpoint_raw is None:
        return _invalid("Work brief is missing required field 'checkpoint'.")
    try:
        raw_checkpoint = msgspec.json.decode(checkpoint_raw, type=dict[str, msgspec.Raw])
        boundary_raw = raw_checkpoint.get("boundary")
        boundary = None if boundary_raw is None else msgspec.json.decode(boundary_raw, type=str)
    except msgspec.DecodeError as error:
        return _invalid(f"Cannot decode work brief checkpoint: {error}")
    if boundary != "cross-boundary":
        return _invalid(
            "source_plan binding applies only to cross-boundary checkpoints; omit source_plan for local checkpoints."
        )
    authorities = reviewed_authorities_from_source_plan(plan)
    raw_checkpoint["reviewed_authorities"] = msgspec.Raw(msgspec.json.encode(authorities, order="sorted"))
    raw_brief["checkpoint"] = msgspec.Raw(msgspec.json.encode(raw_checkpoint, order="sorted"))
    bound_bytes = msgspec.json.encode(raw_brief, order="sorted")
    try:
        brief = msgspec.json.decode(bound_bytes, type=work_brief_models.WorkBrief)
    except (msgspec.DecodeError, ValueError) as error:
        return _invalid(f"Cannot decode work brief after binding source_plan: {error}")
    return _source_plan_base_error(plan, brief.base_revision) or brief


def export_work_brief_draft(
    brief: work_brief_models.AcceptedBrief,
    *,
    base_revision: str | None,
    source_plan: BriefSourcePlan | None,
) -> work_brief_models.WorkBriefResult[tuple[bytes, int, str, tuple[work_brief_models.BriefDraftAuthorityChange, ...]]]:
    """Project accepted brief rev N into deterministic indented rev N+1 JSON without failing on unedited coverage."""
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _invalid(V4_RECOVERY)
    if source_plan is not None and not (
        isinstance(brief, work_brief_models.WorkBrief)
        and isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    ):
        return _invalid(
            "source_plan refresh applies only to pinboard-work-brief/v5 briefs with a cross-boundary checkpoint; "
            "pass source_plan:null for local or small briefs."
        )
    raw_brief = msgspec.json.decode(canonical_work_brief_bytes(brief), type=dict[str, msgspec.Raw])
    next_revision = brief.artifact_revision + 1
    effective_base = brief.base_revision if base_revision is None else base_revision
    raw_brief["artifact_revision"] = msgspec.Raw(msgspec.json.encode(next_revision))
    raw_brief["base_revision"] = msgspec.Raw(msgspec.json.encode(effective_base))
    changed_authorities: tuple[work_brief_models.BriefDraftAuthorityChange, ...] = ()
    if (
        source_plan is not None
        and isinstance(brief, work_brief_models.WorkBrief)
        and isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    ):
        if (error := _source_plan_base_error(source_plan, effective_base)) is not None:
            return error
        new_authorities = reviewed_authorities_from_source_plan(source_plan)
        changed_authorities = diff_reviewed_authorities(brief.checkpoint.reviewed_authorities, new_authorities)
        raw_checkpoint = msgspec.json.decode(raw_brief["checkpoint"], type=dict[str, msgspec.Raw])
        raw_checkpoint["reviewed_authorities"] = msgspec.Raw(msgspec.json.encode(new_authorities, order="sorted"))
        raw_brief["checkpoint"] = msgspec.Raw(msgspec.json.encode(raw_checkpoint, order="sorted"))
    draft_bytes = msgspec.json.format(msgspec.json.encode(raw_brief, order="sorted"), indent=2) + b"\n"
    return draft_bytes, next_revision, effective_base, changed_authorities


def read_accepted_brief(
    store: WorkStore,
    reader: ArtifactReader,
    brief_artifact_ref_id: ArtifactRefId,
) -> work_brief_models.WorkBriefResult[work_brief_models.AcceptedBriefRecord]:
    """Resolve any exact accepted brief reference (local, cross-boundary, or small) and verify canonical bytes."""
    reference = store.read_artifact_reference_by_id(brief_artifact_ref_id)
    if reference is None or reference.kind != work_models.ArtifactKind.BRIEF:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.BRIEF_INVALID,
            "The selected accepted brief reference does not exist or is not a brief.",
        )
    brief = decode_canonical_accepted_brief(reader.read(reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief
    brief_reference = stored_state.BriefArtifactReference(
        reference.artifact_ref_id,
        reference.key,
        reference.revision,
        reference.kind,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
        reference.created_at,
        reference.owners,
    )
    return work_brief_models.AcceptedBriefRecord(brief_reference, brief)


def read_accepted_work_brief(
    store: WorkStore,
    reader: ArtifactReader,
    brief_artifact_ref_id: ArtifactRefId,
) -> work_brief_models.WorkBriefResult[work_brief_models.AcceptedWorkBrief]:
    """Resolve the exact accepted reference and decode its verified canonical bytes."""
    selected = read_accepted_brief(store, reader, brief_artifact_ref_id)
    if isinstance(selected, work_brief_models.WorkBriefFailure):
        return selected
    brief = selected.brief
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            "Small briefs take no brief review: a small item's one independent review is the commissioned candidate "
            "review after its coordinator submits the inline candidate.",
        )
    checkpoint = brief.checkpoint
    if not isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID, "Local checkpoints do not use brief reviews."
        )
    return work_brief_models.AcceptedWorkBrief(selected.reference, brief, checkpoint)


def publish_brief_review_needs_correction(
    store: WorkStore,
    reader: ArtifactReader,
    publisher: ArtifactPublisher,
    brief_artifact_ref_id: ArtifactRefId,
    review: work_brief_models.WorkBriefReviewNeedsCorrection,
    accepted_at: datetime,
) -> (
    AcceptedEvidencePublication
    | ArtifactAcceptanceFailure
    | ArtifactWriteFailure
    | PublishedArtifactRejected
    | DecisionFailure[StaleWriteCode]
    | work_brief_models.WorkBriefFailure
):
    """Validate an independent negative review, publish bytes, then accept their reference.

    Publication retains its irreversible-file failure contract. This operation
    does not acquire authority, change lifecycle, or establish dispatch readiness.
    """
    selected = read_accepted_work_brief(store, reader, brief_artifact_ref_id)
    if isinstance(selected, work_brief_models.WorkBriefFailure):
        return selected
    if isinstance(selected.brief, work_brief_models.CompatibilityWorkBriefV4):
        return _invalid(V4_RECOVERY)
    if (
        failure := validate_work_brief_review_needs_correction(review, selected.brief, selected.checkpoint)
    ) is not None:
        return failure
    return publish_accepted_evidence(
        store,
        publisher,
        needs_correction_review_key(selected.brief, selected.checkpoint),
        review.artifact_revision,
        ".json",
        canonical_work_brief_review_needs_correction_bytes(review),
        accepted_at,
        artifact_identity.AttemptMembership(AttemptId(selected.brief.attempt_id), artifact_identity.AttemptRole.SOURCE),
    )


def read_brief_review_status(
    store: WorkStore,
    reader: ArtifactReader,
    brief_artifact_ref_id: ArtifactRefId,
) -> work_brief_models.WorkBriefResult[work_brief_models.BriefReviewStatus]:
    """Read exact accepted brief and latest verified negative evidence without mutation."""
    selected = read_accepted_work_brief(store, reader, brief_artifact_ref_id)
    if isinstance(selected, work_brief_models.WorkBriefFailure):
        return selected
    reference = store.read_latest_evidence_reference(needs_correction_review_key(selected.brief, selected.checkpoint))
    if reference is None:
        return work_brief_models.NoNeedsCorrectionEvidence(selected)
    review = decode_canonical_work_brief_review_needs_correction(reader.read(reference))
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return review
    if (
        failure := validate_work_brief_review_needs_correction(review, selected.brief, selected.checkpoint)
    ) is not None:
        return failure
    return work_brief_models.NeedsCorrectionEvidence(selected, reference, review)


def validate_work_brief_review_needs_correction(
    review: work_brief_models.WorkBriefReviewNeedsCorrection,
    brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4,
    checkpoint: work_brief_models.CrossBoundaryCheckpoint,
) -> work_brief_models.WorkBriefFailure | None:
    if review.attempt_id != brief.attempt_id or review.checkpoint_id != checkpoint.checkpoint_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            "Needs-correction brief review names a different attempt or checkpoint.",
        )
    if review.reviewer_task_id == brief.owner_task_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT,
            "The brief reviewer must be a different task from the attempt owner.",
        )
    expected_brief_sha256 = hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest()
    expected_checkpoint_sha256 = hashlib.sha256(canonical_checkpoint_bytes(checkpoint)).hexdigest()
    expected_authority_sha256 = hashlib.sha256(
        canonical_reviewed_authority_set_bytes(checkpoint.reviewed_authorities)
    ).hexdigest()
    if (
        review.accepted_brief_sha256 != expected_brief_sha256
        or review.checkpoint_sha256 != expected_checkpoint_sha256
        or review.reviewed_authority_set_sha256 != expected_authority_sha256
    ):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Needs-correction brief review is not bound to the exact accepted brief, checkpoint, and reviewed authorities.",
        )
    return None


def decode_checkpoint_review_package(
    data: bytes,
) -> work_brief_models.ReviewEvidenceResult[work_brief_models.CheckpointReviewPackageV3]:
    try:
        return msgspec.json.decode(data, type=work_brief_models.CheckpointReviewPackageV3)
    except msgspec.DecodeError as error:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID,
            f"Cannot decode checkpoint review package: {error}",
        )


def canonical_checkpoint_review_package_bytes(package: work_brief_models.CheckpointReviewPackageV3) -> bytes:
    return _canonical_bytes(package) + b"\n"


def decode_canonical_checkpoint_review_package(
    data: bytes,
) -> work_brief_models.ReviewEvidenceResult[work_brief_models.CheckpointReviewPackageV3]:
    package = decode_checkpoint_review_package(data)
    if isinstance(package, work_brief_models.ReviewEvidenceFailure):
        return package
    if data != canonical_checkpoint_review_package_bytes(package):
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_NOT_CANONICAL,
            "Checkpoint review package bytes are not the canonical msgspec encoding.",
        )
    return package


def decode_completion_review_package(
    data: bytes,
) -> work_brief_models.ReviewEvidenceResult[work_brief_models.CompletionReviewPackage]:
    try:
        return msgspec.json.decode(data, type=work_brief_models.CompletionReviewPackage)
    except msgspec.DecodeError as error:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID,
            f"Cannot decode completion review package: {error}",
        )


def canonical_completion_review_package_bytes(
    package: work_brief_models.CompletionReviewPackage | work_brief_models.VerifiedCompletionReviewPackage,
) -> bytes:
    return _canonical_bytes(package) + b"\n"


def landing_review_subject_sha256(subject: work_brief_models.LandingDifferenceSubject) -> str:
    return hashlib.sha256(_canonical_bytes(subject)).hexdigest()


def landing_review_bytes(review: work_brief_models.LandingDifferenceReview) -> bytes:
    return _canonical_bytes(review) + b"\n"


def landing_review_key(review: work_brief_models.LandingDifferenceReview) -> str:
    return f"landing-difference-review-{hashlib.sha256(landing_review_bytes(review)).hexdigest()}"


type CompletionHistoryPackage = (
    work_brief_compatibility_models.HistoricalCompletionReviewPackage
    | work_brief_models.VerifiedCompletionReviewPackage
)


def _completion_package_schema(data: bytes) -> work_brief_models.ReviewEvidenceResult[str | None]:
    try:
        schema_raw = msgspec.json.decode(data, type=dict[str, msgspec.Raw]).get("schema")
        return None if schema_raw is None else msgspec.json.decode(schema_raw, type=str)
    except msgspec.DecodeError as error:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID,
            f"Cannot decode completion package schema: {error}",
        )


def _decode_report_completion_package(
    data: bytes,
    schema: str | None,
) -> work_brief_models.ReviewEvidenceResult[work_brief_compatibility_models.HistoricalCompletionReviewPackage]:
    if schema != "pinboard-completion-review-package/v1":
        return decode_canonical_completion_review_package(data)
    try:
        package = msgspec.json.decode(data, type=work_brief_compatibility_models.HistoricalCompletionReviewPackageV1)
    except msgspec.DecodeError as error:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID,
            f"Cannot decode historical completion review package facts: {error}",
        )
    if data != work_brief_compatibility_models.canonical_historical_completion_review_package_bytes(package):
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_NOT_CANONICAL,
            "Historical completion review package bytes are not the canonical msgspec encoding.",
        )
    return package


def decode_canonical_historical_completion_review_package(
    data: bytes,
) -> work_brief_models.ReviewEvidenceResult[work_brief_compatibility_models.HistoricalCompletionReviewPackage]:
    """Decode completion packages that own the original result and review report roles."""
    schema = _completion_package_schema(data)
    if isinstance(schema, work_brief_models.ReviewEvidenceFailure):
        return schema
    return _decode_report_completion_package(data, schema)


def decode_completion_history_package(data: bytes) -> work_brief_models.ReviewEvidenceResult[CompletionHistoryPackage]:
    """Decode current and historical completion packages for validation and export."""
    schema = _completion_package_schema(data)
    if isinstance(schema, work_brief_models.ReviewEvidenceFailure):
        return schema
    if schema != "pinboard-completion-review-package/v3":
        return _decode_report_completion_package(data, schema)
    try:
        package = msgspec.json.decode(data, type=work_brief_models.VerifiedCompletionReviewPackage)
    except msgspec.DecodeError as error:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID,
            f"Cannot decode completion review package: {error}",
        )
    if data != canonical_completion_review_package_bytes(package):
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_NOT_CANONICAL,
            "Completion review package bytes are not the canonical msgspec encoding.",
        )
    return package


def decode_canonical_completion_review_package(
    data: bytes,
) -> work_brief_models.ReviewEvidenceResult[work_brief_models.CompletionReviewPackage]:
    package = decode_completion_review_package(data)
    if isinstance(package, work_brief_models.ReviewEvidenceFailure):
        return package
    if data != canonical_completion_review_package_bytes(package):
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.PACKAGE_NOT_CANONICAL,
            "Completion review package bytes are not the canonical msgspec encoding.",
        )
    return package


def validate_work_brief_review(
    review: work_brief_models.WorkBriefReview,
    brief: work_brief_models.WorkBrief
    | work_brief_models.CompatibilityWorkBriefV4
    | work_brief_compatibility_models.HistoricalWorkBriefV3,
) -> work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure | None:
    """Check exact ready-review facts; current callers separately require current briefs."""
    checkpoint = brief.checkpoint
    if not isinstance(
        checkpoint,
        (work_brief_models.CrossBoundaryCheckpoint, work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint),
    ):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID, "Local checkpoints do not use brief reviews."
        )
    if review.attempt_id != brief.attempt_id or review.checkpoint_id != checkpoint.checkpoint_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            "Brief review names a different attempt or checkpoint.",
        )
    if review.reviewer_task_id == brief.owner_task_id:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT,
            "The brief reviewer must be a different task from the attempt owner.",
        )
    if (
        review.accepted_brief_sha256 != hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest()
        or review.checkpoint_sha256 != hashlib.sha256(canonical_checkpoint_bytes(checkpoint)).hexdigest()
        or (
            review.reviewed_authority_set_sha256
            != hashlib.sha256(canonical_reviewed_authority_set_bytes(checkpoint.reviewed_authorities)).hexdigest()
        )
    ):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_STALE,
            "Brief review is not bound to the exact accepted brief, checkpoint, and reviewed authorities.",
        )
    expected = {(record.authority_id, record.family, _owner_key(record.owner)) for record in checkpoint.coverage}
    observed = {(record.authority_id, record.family, _owner_key(record.owner)) for record in review.coverage}
    if len(observed) != len(review.coverage) or observed != expected:
        return work_brief_models.ReviewEvidenceFailure(
            work_brief_models.ReviewEvidenceErrorCode.REVIEW_NOT_READY,
            "Brief review must contain exactly one covered result for every coverage owner.",
        )
    return None


def ready_review_key_sha256(brief: work_brief_models.ReadableWorkBrief) -> str:
    return hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest()


def _authorization_text(
    basis: work_brief_models.AcceptedScopeAuthorization
    | work_brief_models.AuthorityAuthorization
    | work_brief_models.RepositoryPolicyAuthorization
    | work_brief_models.ExistingConsumerAuthorization,
) -> str:
    match basis:
        case work_brief_models.AcceptedScopeAuthorization(item_id=item_id, scope_revision=revision):
            return f"accepted-scope:{item_id}@{revision}"
        case work_brief_models.AuthorityAuthorization(authority_id=authority_id, family=family):
            return f"authority:{authority_id}#{family}"
        case work_brief_models.RepositoryPolicyAuthorization(authority_id=authority_id, family=family):
            return f"repository-policy:{authority_id}#{family}"
        case work_brief_models.ExistingConsumerAuthorization(authority_id=authority_id, family=family):
            return f"existing-consumer:{authority_id}#{family}"
        case _ as unreachable:
            assert_never(unreachable)


def _architecture_text(impact: work_brief_models.ArchitectureImpact) -> str:
    match impact:
        case work_brief_models.NoArchitectureImpact(reason=reason):
            return f"none — {reason}"
        case work_brief_models.ReadOnlyArchitecture(selector=selector, reason=reason):
            return f"read-only — `{selector}` — {reason}"
        case work_brief_models.UpdateRequiredArchitecture(selector=selector, reason=reason):
            return f"update-required — `{selector}` — {reason}"
        case _ as unreachable:
            assert_never(unreachable)


def _section(lines: list[str], heading: str, values: tuple[str, ...]) -> None:
    lines.extend((f"## {heading}", ""))
    lines.extend(f"- {value}" for value in values)
    lines.append("")


def _obligation_target_text(target: work_brief_models.ObligationTarget) -> str:
    match target:
        case work_brief_models.ContractRefObligationTarget(contract=position):
            return f"contract-ref:{position}"
        case work_brief_models.CompatibilityInvariantObligationTarget(invariant=invariant):
            return f"contract:{invariant}"
        case work_brief_models.CriterionObligationTarget(number=number):
            return f"criterion:{number}"
        case work_brief_models.DeferralObligationTarget(deferral_id=deferral_id):
            return f"deferral:{deferral_id}"
        case _ as unreachable:
            assert_never(unreachable)


def _contract_ref_note(
    owner: work_brief_models.CoverageOwner, contracts: tuple[work_brief_models.ContractRecord, ...]
) -> str:
    """Name the referenced contract's invariant beside a positional owner in the generated projection."""
    match owner:
        case work_brief_models.ContractRefCoverageOwner(contract=position):
            return f" ({contracts[position - 1].invariant})"
        case (
            work_brief_models.AcceptanceCoverageOwner()
            | work_brief_models.DeferredCoverageOwner()
            | work_brief_models.NotApplicableCoverageOwner()
            | work_brief_models.CompatibilityInvariantCoverageOwner()
        ):
            return ""
        case _ as unreachable:
            assert_never(unreachable)


def _boundary_text(
    checkpoint: work_brief_models.WorkBriefCheckpoint | work_brief_compatibility_models.HistoricalWorkBriefCheckpoint,
) -> str:
    match checkpoint:
        case work_brief_models.LocalCheckpoint() | work_brief_compatibility_models.HistoricalLocalCheckpoint():
            return "local"
        case (
            work_brief_models.CrossBoundaryCheckpoint()
            | work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint()
        ):
            return "cross-boundary"
        case _ as unreachable:
            assert_never(unreachable)


def render_work_brief_markdown(brief: work_brief_models.AcceptedBrief) -> bytes:
    """Render the selected operational brief family."""
    return render_historical_work_brief_markdown(brief)


def render_historical_work_brief_markdown(brief: HistoricalWorkBriefValue) -> bytes:
    """Project verified historical facts without making them operational briefs."""
    match brief:
        case work_brief_models.SmallWorkBrief():
            return _render_small_work_brief_markdown(brief)
        case (
            work_brief_models.WorkBrief()
            | work_brief_models.CompatibilityWorkBriefV4()
            | work_brief_compatibility_models.HistoricalWorkBriefV3()
            | work_brief_compatibility_models.HistoricalWorkBriefV2()
        ):
            return _render_work_brief_markdown(brief)
        case _ as unreachable:
            assert_never(unreachable)


def _brief_view_front_matter(brief: HistoricalWorkBriefValue) -> list[str]:
    return [
        "---",
        "kind: work-attempt-view",
        f"authority: {brief.schema}",
        f"attempt: {brief.attempt_id}",
        f"item_id: {brief.item_id}",
        f"branch: {brief.branch}",
        f"base_revision: {brief.base_revision}",
        f"owner_task_id: {brief.owner_task_id}",
        f"accepted_scope_revision: {brief.accepted_scope.revision}",
        f"accepted_scope_digest: {brief.accepted_scope.digest}",
        f"artifact_revision: {brief.artifact_revision}",
        *(
            (f"checkout_selection: {brief.checkout_selection.value}",)
            if not isinstance(brief, work_brief_compatibility_models.HistoricalWorkBriefV2)
            else ()
        ),
        "---",
        "",
        "> Generated projection; canonical JSON is authoritative.",
        "",
    ]


def _render_small_work_brief_markdown(brief: work_brief_models.SmallWorkBrief) -> bytes:
    lines = [
        *_brief_view_front_matter(brief),
        f"# {brief.title}",
        "",
        brief.outcome,
        "",
        f"## Checkpoint: {brief.title}",
        "",
        f"- Checkpoint ID: `{work_brief_models.SMALL_BRIEF_CHECKPOINT_ID}`",
        "- Boundary: `small`",
        f"- Architecture impact: {_architecture_text(brief.architecture_impact)}",
        "",
        "## Scope",
        "",
    ]
    lines.extend(
        f"- {entry.statement} (discharges " + ", ".join(f"`{value}`" for value in entry.obligations) + ")"
        for entry in brief.scope
    )
    lines.append("")
    _section(lines, "Exclusions", brief.exclusions)
    lines.extend(("## Check", "", brief.check, "", "## Checkpoint disposition", "", "Terminal", ""))
    return "\n".join(lines).encode()


def _checkpoint_disposition_markdown(disposition: work_brief_models.CheckpointDisposition) -> tuple[str, ...]:
    match disposition:
        case work_brief_models.ContinueCheckpointDisposition(remaining_work=remaining_work):
            return ("", "## Checkpoint disposition", "", "Continue", "", "## Remaining work", "", remaining_work, "")
        case work_brief_models.TerminalCheckpointDisposition():
            return ("", "## Checkpoint disposition", "", "Terminal", "")
        case work_brief_models.FinalHumanStepsDisposition(steps=steps):
            return ("", "## Final human steps", "", *(f"- `{step.step_id}` — {step.description}" for step in steps))
        case _ as unreachable:
            assert_never(unreachable)


def brief_limits(brief: HistoricalWorkBriefValue) -> str:
    """Give both launch roles the same labelled view as the Markdown projection."""
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return ""
    if not isinstance(brief, work_brief_models.WorkBrief):
        historical: list[str] = []
        _section(historical, "Historical non-goals (provenance unknown)", brief.non_goals)
        return "\n".join(historical)
    accepted: list[str] = []
    phased: list[str] = []
    for entry in brief.exclusions:
        match entry:
            case work_brief_models.ItemNonScope(position=position, text=text):
                accepted.append(f"non_scope[{position}] — {text}")
            case work_brief_models.CheckpointPhasing(owner=owner):
                match owner:
                    case work_brief_models.RemainingWork(remaining_work=text):
                        phased.append(f"Continue checkpoint — {text}")
                    case work_brief_models.OwningItem():
                        phased.append(
                            f"{owner.item_id} revision {owner.accepted_scope.revision}, {owner.obligation_id} — {owner.statement}"
                        )
                    case _ as unreachable:
                        assert_never(unreachable)
            case _ as unreachable:
                assert_never(unreachable)
    lines: list[str] = []
    _section(lines, "Human-accepted non-scope", tuple(accepted))
    _section(lines, "Checkpoint phasing", tuple(phased))
    _section(
        lines,
        "Coordinator write limits (no human scope authority)",
        tuple(
            f"{boundary.surface} — {boundary.reason} Bounded read-only inspection is permitted."
            for boundary in brief.edit_boundaries
        ),
    )
    return "\n".join(lines)


def _render_work_brief_markdown(brief: CheckpointWorkBriefValue) -> bytes:
    checkpoint = brief.checkpoint
    lines = [
        *_brief_view_front_matter(brief),
        f"# {brief.title}",
        "",
        brief.outcome,
        "",
        f"## Checkpoint: {checkpoint.title}",
        "",
        f"- Checkpoint ID: `{checkpoint.checkpoint_id}`",
        f"- Boundary: `{_boundary_text(checkpoint)}`",
        f"- Architecture impact: {_architecture_text(checkpoint.architecture_impact)}",
        "",
        checkpoint.outcome_description,
        "",
    ]
    _section(lines, "Supported production roots", brief.supported_production_roots)
    _section(lines, "Scope", brief.scope)
    _section(lines, "Bootstrap", brief.bootstrap)
    _section(lines, "Compatibility", brief.compatibility)
    lines.append(brief_limits(brief))
    lines.extend(("## Product decision and provenance", "", brief.product_decision_and_provenance, ""))
    lines.extend(("## Testing strategy", "", brief.testing_strategy, ""))
    if not isinstance(brief, work_brief_compatibility_models.HistoricalWorkBriefV2):
        lines.extend(("## Obligation correspondence", ""))
        lines.extend(
            f"- `{row.obligation_id}` — `{_obligation_target_text(row.target)}`"
            for row in brief.obligation_correspondence
        )
        lines.append("")
    if isinstance(
        checkpoint,
        (work_brief_models.CrossBoundaryCheckpoint, work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint),
    ):
        lines.extend(("## Contract", ""))
        for record in checkpoint.contracts:
            lines.extend(
                (
                    f"### {record.invariant}",
                    "",
                    f"- Authority: {record.authority}",
                    f"- Consumer: {record.consumer}",
                    f"- Failure: {record.failure}",
                    f"- Verification: {record.verification}",
                    f"- Revalidation: {record.revalidation}",
                    f"- Authorization: `{_authorization_text(record.authorization_basis)}`",
                    "",
                )
            )
        lines.extend(("## Reviewed authorities", ""))
        lines.extend(
            (
                f"- `{authority.authority_id}` — `{authority.selector}` — `{authority.reviewed_sha256}` — "
                + ", ".join(f"`{family}`" for family in authority.families)
            )
            for authority in checkpoint.reviewed_authorities
        )
        lines.extend(("", "## Authoritative coverage", ""))
        for record in checkpoint.coverage:
            lines.extend(
                (
                    f"### {record.authority_id}#{record.family}",
                    "",
                    f"- Distinction: {record.distinction}",
                    f"- Consumer: {record.consumer}",
                    f"- Owner: `{_owner_key(record.owner)[0]}:{_owner_key(record.owner)[1]}`"
                    + _contract_ref_note(record.owner, checkpoint.contracts),
                    f"- Counterexample: {record.counterexample}",
                    "",
                )
            )
        match checkpoint.lifecycle_partition:
            case work_brief_models.NoLifecyclePartition(reason=reason):
                lines.extend(("## Lifecycle partition", "", f"Not applicable — {reason}", ""))
            case work_brief_models.RequiredLifecyclePartition(operations=operations):
                lines.extend(("## Lifecycle partition", ""))
                for operation in operations:
                    lines.extend(
                        (
                            f"### {operation.operation}",
                            "",
                            f"- Source state: {operation.source_state}",
                            f"- Authority: {operation.authority}",
                            f"- Evidence: {operation.evidence}",
                            f"- Effects: {operation.effects}",
                            f"- Illegal sibling: {operation.illegal_sibling}",
                            "",
                        )
                    )
            case _ as unreachable:
                assert_never(unreachable)
    lines.extend(("## Acceptance criteria", ""))
    lines.extend(f"{value.number}. {value.requirement}" for value in checkpoint.acceptance_criteria)
    lines.extend(("", "## Verification", ""))
    lines.extend(
        f"- `{_authorization_text(value.authorization_basis)}` — `{value.obligation}`"
        for value in checkpoint.verification
    )
    lines.extend(("", "## Deferrals", ""))
    lines.extend(
        f"- `{value.deferral_id}` — {value.reason} Reopen when: {value.reopen_when}" for value in checkpoint.deferrals
    )
    match brief:
        case (
            work_brief_models.WorkBrief(checkpoint=current_checkpoint)
            | work_brief_models.CompatibilityWorkBriefV4(checkpoint=current_checkpoint)
        ):
            lines.extend(_checkpoint_disposition_markdown(current_checkpoint.disposition))
        case (
            work_brief_compatibility_models.HistoricalWorkBriefV3(remaining_work=remaining_work)
            | work_brief_compatibility_models.HistoricalWorkBriefV2(remaining_work=remaining_work)
        ):
            lines.extend(("", "## Remaining work", "", remaining_work, ""))
        case _ as unreachable:
            assert_never(unreachable)
    return "\n".join(lines).encode()


def decode_work_brief_identity(data: bytes) -> work_brief_models.WorkBriefResult[WorkBriefIdentity]:
    brief = decode_canonical_accepted_brief(data)
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief
    return WorkBriefIdentity(
        brief.attempt_id,
        brief.item_id,
        brief.branch,
        brief.base_revision,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
        phasing_owners(brief),
    )


def current_attempt_work_brief_identity(
    brief: work_brief_models.AcceptedBrief,
    artifact_ref_id: ArtifactRefId,
) -> CurrentAttemptWorkBriefIdentity:
    disposition = accepted_brief_disposition(brief)
    match disposition:
        case work_brief_models.ContinueCheckpointDisposition():
            disposition_kind = "continue"
        case work_brief_models.TerminalCheckpointDisposition():
            disposition_kind = "terminal"
        case work_brief_models.FinalHumanStepsDisposition():
            disposition_kind = "final-human-steps"
        case _ as unreachable:
            assert_never(unreachable)
    return CurrentAttemptWorkBriefIdentity(
        brief.attempt_id,
        brief.item_id,
        brief.branch,
        brief.base_revision,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
        phasing_owners(brief),
        artifact_ref_id,
        disposition_kind,
    )


def read_selected_work_brief_identity(
    reference: stored_state.ArtifactReference | BriefArtifactRef | None,
    artifacts: ArtifactReader,
) -> DecisionResult[WorkBriefIdentity | None, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if reference is None or reference.kind != work_models.ArtifactKind.BRIEF:
        return None
    identity = decode_work_brief_identity(artifacts.read(reference))
    if isinstance(identity, work_brief_models.WorkBriefFailure):
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"The selected brief artifact is not a valid canonical typed work brief: {identity}",
            None,
        )
    return identity


class AttemptBriefIdentity(Protocol):
    """The stored attempt identity an accepted brief must match before any of its facts is used."""

    @property
    def attempt_id(self) -> AttemptId: ...

    @property
    def item_id(self) -> WorkItemId: ...

    @property
    def branch(self) -> str: ...

    @property
    def base_revision(self) -> str: ...

    @property
    def accepted_scope_revision(self) -> int: ...

    @property
    def accepted_scope_digest(self) -> str: ...


def decode_attempt_brief(
    attempt: AttemptBriefIdentity,
    reference: stored_state.ArtifactReference | BriefArtifactRef | None,
    artifacts: ArtifactReader,
) -> work_brief_models.WorkBriefResult[work_brief_models.AcceptedBrief]:
    """Decode a live attempt's current accepted brief and require its identity to match the stored attempt.

    Reading the verified bytes may raise the artifact reader's exception; every other defect is a returned failure.
    """

    if reference is None or reference.kind != work_models.ArtifactKind.BRIEF:
        return _invalid(f"Live attempt '{attempt.attempt_id}' has no accepted brief reference.")
    if not reference.selector.endswith(".json"):
        return _invalid(f"Live attempt '{attempt.attempt_id}' accepted brief is not canonical typed JSON.")
    brief = decode_canonical_accepted_brief(artifacts.read(reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief
    expected = (
        str(attempt.attempt_id),
        str(attempt.item_id),
        attempt.branch,
        attempt.base_revision,
        attempt.accepted_scope_revision,
        attempt.accepted_scope_digest,
    )
    observed = (
        brief.attempt_id,
        brief.item_id,
        brief.branch,
        brief.base_revision,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
    )
    if observed != expected:
        return _invalid(f"Live attempt '{attempt.attempt_id}' brief identity does not match SQLite.")
    return brief


def _render_attempt_brief_view(
    attempt: stored_state.StoredAttempt,
    reference: stored_state.ArtifactReference | BriefArtifactRef | None,
    artifacts: ArtifactReader,
) -> work_brief_models.WorkBriefResult[bytes]:
    brief = decode_attempt_brief(attempt, reference, artifacts)
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return brief
    return render_work_brief_markdown(brief)


def build_attempt_brief_views(
    state: stored_state.StoredWorkState, artifacts: ArtifactReader
) -> work_brief_models.WorkBriefResult[Mapping[AttemptId, bytes]]:
    result: dict[AttemptId, bytes] = {}
    references = {value.artifact_ref_id: value for value in state.artifact_references}
    for attempt in state.lifecycle.attempts:
        if attempt.state == work_models.AttemptState.DONE:
            continue
        reference = references.get(attempt.brief_artifact_ref_id)
        rendered = _render_attempt_brief_view(attempt, reference, artifacts)
        if isinstance(rendered, work_brief_models.WorkBriefFailure):
            return rendered
        result[attempt.attempt_id] = rendered
    return MappingProxyType(result)


def build_selected_attempt_brief_views(
    attempts: tuple[query_models.AttemptProjectionFacts, ...], artifacts: ArtifactReader
) -> work_brief_models.WorkBriefResult[Mapping[AttemptId, bytes]]:
    """Render only the accepted briefs required by selected attempt views."""

    result: dict[AttemptId, bytes] = {}
    for selected in attempts:
        attempt = selected.attempt
        if attempt.state == work_models.AttemptState.DONE:
            continue
        rendered = _render_attempt_brief_view(attempt, selected.brief_reference, artifacts)
        if isinstance(rendered, work_brief_models.WorkBriefFailure):
            return rendered
        result[attempt.attempt_id] = rendered
    return MappingProxyType(result)
