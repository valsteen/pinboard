"""Strict request and correlated result contracts for the MCP transport."""

from collections.abc import Mapping
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard import diagnostic_codes
from pinboard.adapters import dispatch_operations, review_design_notes, review_operations
from pinboard.application import (
    action_models,
    brief_source_models,
    cancellation_models,
    decision_batches,
    dispatch_models,
    obligation_coverage,
    pr_reviews,
    proposal_models,
    query_models,
    unblockers,
    work_brief_contract,
    work_brief_models,
)
from pinboard.application.candidate_identity import CommitStep
from pinboard.domain import authority_models, decision_models, ordering
from pinboard.domain.errors import DecisionFailureCode, RetryDisposition
from pinboard.domain.history import DependencyPayload, Identity, RecordText
from pinboard.domain.identifiers import RuntimeIdentity
from pinboard.mcp.instruction_models import ActionInstructions

type JsonScalar = bool | int | float | str | None


type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
type JsonSchemaValue = JsonScalar | list[JsonSchemaValue] | dict[str, JsonSchemaValue]
type NonEmptyText = Annotated[str, msgspec.Meta(min_length=1)]
type RootPath = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\x00]+\z")]
type PositiveInt = Annotated[int, msgspec.Meta(ge=1)]
type NonNegativeInt = Annotated[int, msgspec.Meta(ge=0)]
type Sha256 = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
type PathComponent = Annotated[
    str,
    msgspec.Meta(min_length=1, pattern=r"\A(?!\.{1,2}\z)[^/\r\n\x00]+\z"),
]
type Empty = tuple[()]
type LedgerSurface = tuple[Literal["ledger"]]
type ArtifactSurface = tuple[Literal["immutable-artifact"]]
type ReferenceSurfaces = tuple[Literal["accepted-artifact-reference"], Literal["ledger"]]
type PublicationSurfaces = tuple[
    Literal["immutable-artifact"],
    Literal["accepted-artifact-reference"],
    Literal["ledger"],
]
type JobPublicationSurface = Literal["immutable-artifact", "accepted-artifact-reference", "ledger"]


class PrReviewStatusRequest(
    msgspec.Struct, tag="status", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent


class PrReviewActionsRequest(
    msgspec.Struct, tag="actions", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent


class PrReviewStartRequest(msgspec.Struct, tag="start", tag_field="operation", frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    brief: pr_reviews.ReviewBrief


class PrReviewStartFileRequest(
    msgspec.Struct, tag="start-file", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    brief_path: RootPath
    brief_sha256: Sha256


class PrReviewObserveRequest(
    msgspec.Struct, tag="observe", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    observation: pr_reviews.HeadObservation


class PrReviewBriefReviewRequest(
    msgspec.Struct, tag="review-brief", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    brief_review: pr_reviews.BriefReview


class PrReviewBriefReviewFileRequest(
    msgspec.Struct, tag="review-brief-file", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    brief_review_path: RootPath
    brief_review_sha256: Sha256


class PrReviewRoundRequest(msgspec.Struct, tag="round", tag_field="operation", frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    round: pr_reviews.ReviewRound


class PrReviewRoundFileRequest(
    msgspec.Struct, tag="round-file", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    round_path: RootPath
    round_sha256: Sha256


class PrReviewCloseRequest(msgspec.Struct, tag="close", tag_field="operation", frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    expected_subject_revision: NonNegativeInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity
    close: pr_reviews.ReviewClose


type PrReviewRequest = (
    PrReviewStatusRequest
    | PrReviewActionsRequest
    | PrReviewStartRequest
    | PrReviewStartFileRequest
    | PrReviewBriefReviewRequest
    | PrReviewBriefReviewFileRequest
    | PrReviewObserveRequest
    | PrReviewRoundRequest
    | PrReviewRoundFileRequest
    | PrReviewCloseRequest
)


class PrReviewEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: PrReviewRequest


class PrReviewRoundView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: int
    round: pr_reviews.ReviewRound


class PrReviewSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-pr-review-status/v1"]
    status: Literal["ok", "committed", "committed-with-warning"]
    item_id: str
    item_state: str
    subject_revision: int
    project_revision: int
    brief_history_id: int | None
    brief: pr_reviews.ReviewBrief | None
    brief_review: pr_reviews.BriefReview | None
    rounds: tuple[PrReviewRoundView, ...]
    round_status: Literal["no-pr-round-completed", "reviewed-head-recorded"]
    latest_observation: pr_reviews.HeadObservation | None
    unreviewed_head: str | None
    close: pr_reviews.ReviewClose | None
    available_actions: tuple[Literal["start", "review-brief", "observe", "round", "close"], ...]
    instructions: ActionInstructions
    reviewer_startup_document: dispatch_models.NativeInstruction | None
    remote_freshness: Literal["unverified"]
    state_changed: bool
    effect: Literal["committed", "unchanged"]
    retry: Literal["do-not-retry", "safe-to-repeat"]
    changed_surfaces: tuple[Literal["ledger"], ...]
    view_warning: str | None


class PrReviewRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-pr-review-result/v1"]
    status: Literal["rejected"]
    code: str
    message: str
    state_changed: bool
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "refresh-action", "do-not-retry"]
    changed_surfaces: tuple[()]


# A committed job publication names one of these exact terminal surface sets.
_PUBLISHED_SURFACE_SETS: list[JsonSchemaValue] = [
    ["immutable-artifact"],
    ["accepted-artifact-reference", "ledger"],
    ["immutable-artifact", "accepted-artifact-reference", "ledger"],
]
type PublishedSurfaces = Annotated[
    tuple[JobPublicationSurface, ...], msgspec.Meta(min_length=1, extra_json_schema={"enum": _PUBLISHED_SURFACE_SETS})
]
type DispatchPublishedSurfaces = Annotated[
    tuple[JobPublicationSurface, ...],
    msgspec.Meta(
        min_length=1,
        extra_json_schema={"enum": [*_PUBLISHED_SURFACE_SETS, ["ledger"], ["immutable-artifact", "ledger"]]},
    ),
]
# A committed candidate review always accepts a reference, and may also create the review artifact.
type ReviewRecordSurfaces = Annotated[
    tuple[JobPublicationSurface, ...],
    msgspec.Meta(min_length=1, extra_json_schema={"enum": _PUBLISHED_SURFACE_SETS[1:]}),
]
_INFRASTRUCTURE_FAILURE_CODES = ("ARTIFACT_ACCEPTANCE_FAILED", "ARTIFACT_PUBLICATION_FAILED")
_DISPATCH_FAILURE_CODES: list[JsonSchemaValue] = [
    *sorted(
        {*(code.value for code in dispatch_operations.DispatchErrorCode), *(code.value for code in DecisionFailureCode)}
    )
]
# msgspec cannot declare a union of two string enums or of an enum and string literals, so these code sets are
# declared on a string field instead; SDK-client schema validation of emitted results rejects a value outside them.
type DispatchRejectedCode = Annotated[str, msgspec.Meta(extra_json_schema={"enum": _DISPATCH_FAILURE_CODES})]
type DispatchPublishedFailureCode = Annotated[
    str, msgspec.Meta(extra_json_schema={"enum": [*_INFRASTRUCTURE_FAILURE_CODES, *_DISPATCH_FAILURE_CODES]})
]
type ReviewJobPublishedFailureCode = Annotated[
    str,
    msgspec.Meta(
        extra_json_schema={"enum": [*_INFRASTRUCTURE_FAILURE_CODES, *(code.value for code in DecisionFailureCode)]}
    ),
]


class ItemStatusItemRequest(msgspec.Struct, tag="item", tag_field="operation", frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent


class ItemStatusBranchRequest(
    msgspec.Struct, tag="branch", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    branch: action_models.NonEmptyLine


class ItemStatusIntegrationRequest(
    msgspec.Struct, tag="integration", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    target: action_models.IntegrationTarget
    """A local branch, remote-tracking ref, tag, or full commit id; Pinboard never fetches it."""


class ItemStatusEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: ItemStatusItemRequest | ItemStatusBranchRequest | ItemStatusIntegrationRequest


class ProposalCreateRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    proposal: proposal_models.ProposalInput
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


class BriefPublishRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Publish a v5 brief; the advertised schema offers this and SmallBriefPublishRequest's brief as one choice."""

    project_root: RootPath
    work_root: RootPath
    brief: work_brief_models.WorkBrief


class SmallBriefPublishRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Publish a small brief, selected by its brief.schema before decoding the exact record."""

    project_root: RootPath
    work_root: RootPath
    brief: work_brief_models.SmallWorkBrief


class VerifiedSourcePlanInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: RootPath
    sha256: Sha256


class BriefPublishFileRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    brief_path: RootPath
    brief_sha256: Sha256
    source_plan: VerifiedSourcePlanInput | None = None


class BriefDraftExportRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    brief_artifact_ref_id: PositiveInt
    destination: RootPath
    base_revision: action_models.FullGitCommit | None
    source_plan: VerifiedSourcePlanInput | None


class BriefDraftExportEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: BriefDraftExportRequest


class RootDiscoveryRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath | None


class RootDiscoverySuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-root-discovery/v1"]
    status: Literal["ok"]
    project_root: RootPath
    shared_repository: RootPath
    default_work_root: RootPath | None
    work_root: RootPath
    selection: Literal["default", "explicit"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class RootDiscoveryRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-root-discovery/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.RootDiscoveryInvalidCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


type RootDiscoveryResult = RootDiscoverySuccess | RootDiscoveryRejected


class OverviewRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    max_items: Annotated[int, msgspec.Meta(ge=1, le=200)]
    continuation: query_models.OverviewCursor | None


class OrderRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    order: ordering.OrderRequest
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


class OrderEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: OrderRequest


class PlaceOrderRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    order: ordering.PlaceOrderRequest
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


class PlaceOrderEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: PlaceOrderRequest


class SelectedParallelPreviewRequest(
    msgspec.Struct, tag="selected", tag_field="selection", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_ids: Annotated[tuple[ordering.OrderWorkItemId, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        if len(set(self.item_ids)) != len(self.item_ids):
            raise ValueError("Selected item identities must be unique.")


class AllSafeParallelPreviewRequest(
    msgspec.Struct, tag="all-safe", tag_field="selection", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath


class ParallelPreviewEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: SelectedParallelPreviewRequest | AllSafeParallelPreviewRequest


class BriefContractFullRequest(
    msgspec.Struct, tag="full", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath


class BriefContractStarterRequest(
    msgspec.Struct, tag="starter", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    boundary: Literal["local", "cross-boundary", "small"]


class BriefContractEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: BriefContractFullRequest | BriefContractStarterRequest


class _SourceSelection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    manifest: brief_source_models.BriefSourceManifest
    max_batch_bytes: Literal["host-profile"] | PositiveInt


class BriefSourcesPlanRequest(_SourceSelection, tag="plan", tag_field="operation", frozen=True):
    pass


class BriefSourcesPlanToFileRequest(_SourceSelection, tag="plan-to-file", tag_field="operation", frozen=True):
    destination: RootPath


class BriefSourcesRevisionRequest(_SourceSelection, tag="plan-revision", tag_field="operation", frozen=True):
    revision: brief_source_models.SourceRevision


class BriefSourcesRevisionToFileRequest(
    _SourceSelection, tag="plan-revision-to-file", tag_field="operation", frozen=True
):
    revision: brief_source_models.SourceRevision
    destination: RootPath


class BriefSourcesEmitRequest(
    msgspec.Struct, tag="emit", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    plan: brief_source_models.BriefSourcePlanView
    batch_index: NonNegativeInt


class BriefSourcesEmitFileRequest(
    msgspec.Struct, tag="emit-file", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    plan_path: RootPath
    batch_index: NonNegativeInt


class BriefSourcesEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: (
        BriefSourcesPlanRequest | BriefSourcesRevisionRequest | BriefSourcesEmitRequest | BriefSourcesEmitFileRequest
    )


class BriefSourcePlanOutputEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: BriefSourcesPlanToFileRequest | BriefSourcesRevisionToFileRequest


class EvidenceReadArtifactSource(
    msgspec.Struct, tag="artifact", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt


class EvidenceReadFileSource(msgspec.Struct, tag="file", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    path: RootPath
    sha256: Sha256
    size_bytes: NonNegativeInt


type EvidenceReadSource = EvidenceReadArtifactSource | EvidenceReadFileSource
# An integer is a ceiling under the connected host profile; "host-profile" selects that profile's page size.
type EvidenceReadBudget = PositiveInt | Literal["host-profile"]


class EvidenceReadArtifactStart(
    msgspec.Struct, tag="artifact-start", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    source: EvidenceReadArtifactSource
    max_batch_bytes: EvidenceReadBudget


class EvidenceReadFileStart(
    msgspec.Struct, tag="file-start", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    path: RootPath
    max_batch_bytes: EvidenceReadBudget


class EvidenceReadContinue(
    msgspec.Struct, tag="continue", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    source: EvidenceReadSource
    start_character: PositiveInt
    max_batch_bytes: EvidenceReadBudget


class EvidenceReadEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: EvidenceReadArtifactStart | EvidenceReadFileStart | EvidenceReadContinue


class EvidenceReadPage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-evidence-read-page/v1"]
    status: Literal["ok"]
    source: EvidenceReadSource
    start_character: NonNegativeInt
    end_character: NonNegativeInt
    text: str
    max_batch_bytes: PositiveInt
    continuation: EvidenceReadContinue | None
    authority: Literal["delivery-only"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty

    def __post_init__(self) -> None:
        if self.end_character - self.start_character != len(self.text):
            raise ValueError("Character range must identify exactly the returned text.")
        if self.continuation is not None and (
            self.continuation.source != self.source
            or self.continuation.start_character != self.end_character
            or self.continuation.max_batch_bytes != self.max_batch_bytes
        ):
            raise ValueError("Continuation must preserve source, budget and next character.")


class EvidenceReadRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-evidence-read-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.EvidenceReadRejectedCode
    resource: NonEmptyText
    message: NonEmptyText
    recovery: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


class FixtureSource(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: RootPath
    sha256: Sha256


class FixtureRepeatRecipe(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    repeat_text: NonEmptyText
    repeat_count: PositiveInt

    def __post_init__(self) -> None:
        self.repeat_text.encode("utf-8")


class FixtureReviewStartRequest(
    msgspec.Struct, tag="start", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    before: FixtureSource
    after: FixtureSource
    recipe: FixtureRepeatRecipe
    max_batch_bytes: Annotated[int, msgspec.Meta(ge=1, le=16_000)]


class FixtureReviewContinueRequest(
    msgspec.Struct, tag="continue", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    before: FixtureSource
    after: FixtureSource
    recipe: FixtureRepeatRecipe
    max_batch_bytes: Annotated[int, msgspec.Meta(ge=1, le=16_000)]
    view_sha256: Sha256
    start_character: PositiveInt


class FixtureReviewEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: FixtureReviewStartRequest | FixtureReviewContinueRequest


class FixtureReviewRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-fixture-review-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.FixtureReviewRejectedCode
    resource: NonEmptyText
    message: NonEmptyText
    recovery: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


class FixtureReviewPage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-fixture-review-page/v1"]
    status: Literal["ok"]
    before: FixtureSource
    before_size_bytes: NonNegativeInt
    after: FixtureSource
    after_size_bytes: NonNegativeInt
    recipe: FixtureRepeatRecipe
    view_sha256: Sha256
    view_size_bytes: PositiveInt
    start_character: NonNegativeInt
    end_character: PositiveInt
    text: NonEmptyText
    max_batch_bytes: PositiveInt
    continuation: FixtureReviewContinueRequest | None
    authority: Literal["presentation-only"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty

    def __post_init__(self) -> None:
        if self.end_character != self.start_character + len(self.text):
            raise ValueError("Page character bounds must match the text")
        if self.continuation is not None and (
            self.continuation.start_character != self.end_character
            or self.continuation.view_sha256 != self.view_sha256
            or self.continuation.before != self.before
            or self.continuation.after != self.after
            or self.continuation.recipe != self.recipe
            or self.continuation.max_batch_bytes != self.max_batch_bytes
        ):
            raise ValueError("Continuation must retain exact source, recipe and view binding")


class BriefContractRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-contract-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.BriefContractRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


class BriefSourcesRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-sources-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.BriefSourcesRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


class BriefSourceBatchResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-brief-source-batch/v1"]
    batch_index: NonNegativeInt
    content_byte_count: NonNegativeInt
    rendered_byte_count: PositiveInt
    presented_byte_count: PositiveInt
    text: NonEmptyText

    def __post_init__(self) -> None:
        if len(self.text.encode("utf-8")) != self.rendered_byte_count:
            raise ValueError("rendered_byte_count must equal the UTF-8 batch text size")
        if len(msgspec.json.encode(msgspec.to_builtins(self))) != self.presented_byte_count:
            raise ValueError("presented_byte_count must equal the JSON result size")


class BriefSourcePlanOutputResult(brief_source_models.BriefSourcePlanOutputReceipt, frozen=True):
    """The plan was published at its selected output."""

    created: Literal[True]
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["selected-output"]]


class BriefSourcePlanOutputUnchanged(brief_source_models.BriefSourcePlanOutputReceipt, frozen=True):
    """The selected output already held the identical plan bytes."""

    created: Literal[False]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class BriefSourcesPublishedFailure(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-sources-result/v1"]
    status: Literal["committed-effect"]
    code: diagnostic_codes.BriefSourcesPublishedFailureCode
    message: NonEmptyText
    destination: RootPath
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["selected-output"]]


class ItemDefinitionCurrentRequest(
    msgspec.Struct, tag="current", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent


class ItemDefinitionHistoryRequest(
    msgspec.Struct, tag="history", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: PathComponent
    limit: Annotated[int, msgspec.Meta(ge=1, le=100)]
    before_revision: PositiveInt | None


class ItemDefinitionEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: ItemDefinitionCurrentRequest | ItemDefinitionHistoryRequest


class BriefReviewPublishRequest(
    msgspec.Struct, tag="publish", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    brief_artifact_ref_id: PositiveInt
    review: work_brief_models.WorkBriefReviewNeedsCorrection


class BriefReviewPublishFileRequest(
    msgspec.Struct, tag="publish-file", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    brief_artifact_ref_id: PositiveInt
    review_path: RootPath
    review_sha256: Sha256


class BriefReviewStatusRequest(
    msgspec.Struct, tag="status", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    brief_artifact_ref_id: PositiveInt


class BriefReviewEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: BriefReviewPublishRequest | BriefReviewPublishFileRequest | BriefReviewStatusRequest


class ActionIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    kind: decision_models.ActionKind
    subject: PathComponent


class _ActionRoots(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath


class _LeasedActionRoots(_ActionRoots, frozen=True):
    lease_id: RuntimeIdentity
    generation: PositiveInt


class ObserverActionsRequest(_ActionRoots, tag="observer", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class ProjectActionsRequest(_ActionRoots, tag="project", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class WorkerActionsRequest(_LeasedActionRoots, tag="worker", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


class PreparerActionsRequest(_LeasedActionRoots, tag="preparer", tag_field="role", frozen=True):
    action_id: ActionIdentity | None = None


type ActionsRequest = ObserverActionsRequest | ProjectActionsRequest | WorkerActionsRequest | PreparerActionsRequest


class ActionsEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: ActionsRequest


class ItemActionSubject(msgspec.Struct, tag="item", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    item_id: PathComponent


class AttemptActionSubject(msgspec.Struct, tag="attempt", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    attempt_id: PathComponent


type ActionSubject = ItemActionSubject | AttemptActionSubject


class ObserverSubjectActionsRequest(_ActionRoots, tag="observer", tag_field="role", frozen=True):
    subject: ActionSubject


class ProjectSubjectActionsRequest(_ActionRoots, tag="project", tag_field="role", frozen=True):
    subject: ActionSubject


class WorkerSubjectActionsRequest(_LeasedActionRoots, tag="worker", tag_field="role", frozen=True):
    subject: ActionSubject


class PreparerSubjectActionsRequest(_LeasedActionRoots, tag="preparer", tag_field="role", frozen=True):
    subject: ActionSubject


type SubjectActionsRequest = (
    ObserverSubjectActionsRequest
    | ProjectSubjectActionsRequest
    | WorkerSubjectActionsRequest
    | PreparerSubjectActionsRequest
)


class SubjectActionsEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: SubjectActionsRequest


class AttemptInspectRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    reconciliation: query_models.AttemptReconciliation | None


class CorrectionContextRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    correction_history_id: PositiveInt


class HistoricalReturnSelection(
    msgspec.Struct, tag="historical", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_history_id: PositiveInt


class CurrentCandidateReturnSelection(
    msgspec.Struct, tag="current-candidate", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_history_id: PositiveInt


type ReturnSelection = HistoricalReturnSelection | CurrentCandidateReturnSelection


class ReturnContextRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    selection: ReturnSelection


class CandidateObserveRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent


class CandidateRestoreRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    candidate: NonEmptyText


class ArtifactVerifyRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt


class BriefLookupRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: PathComponent
    artifact_revision: PositiveInt


class BriefLookupStarterArguments(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    attempt_id: None
    artifact_revision: None


class BriefLookupInvocation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    tool: Literal["pinboard_brief_lookup"]
    arguments: BriefLookupStarterArguments
    unresolved_fields: tuple[Literal["attempt_id"], Literal["artifact_revision"]]


class WorkBriefContractResult(work_brief_contract.WorkBriefContract, frozen=True):
    lookup: BriefLookupInvocation


class WorkBriefStarterContractResult(work_brief_contract.WorkBriefStarterContract, frozen=True):
    lookup: BriefLookupInvocation


class TransitionActionIdentity[KindT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    kind: KindT
    subject: PathComponent


class DispatchReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    action_id: TransitionActionIdentity[Literal["dispatch"]]
    subject_revision: NonEmptyText


class DispatchChoiceBase(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    receipt: DispatchReceipt
    checkpoint_id: PathComponent
    environment: dispatch_models.DispatchEnvironment
    prompt: str | None


class OrdinaryDispatchChoice(DispatchChoiceBase, tag="ordinary", tag_field="kind", frozen=True):
    pass


class ReviewedDispatchChoice(DispatchChoiceBase, tag="reviewed", tag_field="kind", frozen=True):
    brief_review: work_brief_models.WorkBriefReview
    review_id: PathComponent


class CorrectionContractReviewInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: work_brief_models.KebabId
    checkpoint_id: work_brief_models.KebabId
    accepted_brief_sha256: Sha256
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256
    status: Literal["complete"]
    verdict: Literal["ready"]
    coverage: Annotated[tuple[work_brief_models.ReviewCoverageResult, ...], msgspec.Meta(min_length=1)]


class CorrectionSourceReviewInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-dispatch-correction-source-review/v1"]
    reviewer_task_id: work_brief_models.NonEmptyLine
    contract_review: CorrectionContractReviewInput
    starting_candidate: work_brief_models.PortableArtifactIdentity
    correction_input: action_models.ReasonInputPayload
    assessment: work_brief_models.NonEmptyText


class CurrentCrossBoundaryCorrectionReviewInput(
    msgspec.Struct, tag="cross-boundary", tag_field="boundary", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-dispatch-current-correction-source-review/v1"]
    source_review: CorrectionSourceReviewInput
    current_candidate: work_brief_models.CorrectionCandidateBinding


type CurrentCorrectionReviewInput = (
    CurrentCrossBoundaryCorrectionReviewInput | work_brief_models.CurrentLocalCorrectionReview
)


class CorrectionDispatchChoice(DispatchChoiceBase, tag="correction", tag_field="kind", frozen=True):
    brief_review: CorrectionSourceReviewInput
    review_id: PathComponent
    correction_history_id: PositiveInt


class ReuseCorrectionDispatchChoice(DispatchChoiceBase, tag="reuse-correction", tag_field="kind", frozen=True):
    brief_review: work_brief_models.ReusedCoverageCorrectionReview
    review_id: PathComponent
    correction_history_id: PositiveInt


class LocalCorrectionDispatchChoice(DispatchChoiceBase, tag="local-correction", tag_field="kind", frozen=True):
    brief_review: work_brief_models.LocalCorrectionSourceReview
    review_id: PathComponent
    correction_history_id: PositiveInt


class CandidateCorrectionDispatchChoice(DispatchChoiceBase, tag="candidate-correction", tag_field="kind", frozen=True):
    brief_review: CurrentCorrectionReviewInput
    review_id: PathComponent
    correction_history_id: PositiveInt


class ReplacementReadinessChoice(
    msgspec.Struct, tag="replacement-readiness", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    receipt: DispatchReceipt
    checkpoint_id: PathComponent
    brief_review: CorrectionSourceReviewInput
    current_candidate: NonEmptyText
    review_id: PathComponent
    correction_history_id: PositiveInt


class ReviewedFileDispatchChoice(DispatchChoiceBase, tag="reviewed-file", tag_field="kind", frozen=True):
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    review_id: PathComponent


class CorrectionFileDispatchChoice(DispatchChoiceBase, tag="correction-file", tag_field="kind", frozen=True):
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    review_id: PathComponent
    correction_history_id: PositiveInt


class ReuseCorrectionFileDispatchChoice(DispatchChoiceBase, tag="reuse-correction-file", tag_field="kind", frozen=True):
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    review_id: PathComponent
    correction_history_id: PositiveInt


class LocalCorrectionFileDispatchChoice(DispatchChoiceBase, tag="local-correction-file", tag_field="kind", frozen=True):
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    review_id: PathComponent
    correction_history_id: PositiveInt


class CandidateCorrectionFileDispatchChoice(
    DispatchChoiceBase, tag="candidate-correction-file", tag_field="kind", frozen=True
):
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    review_id: PathComponent
    correction_history_id: PositiveInt


class ReplacementReadinessFileChoice(
    msgspec.Struct, tag="replacement-readiness-file", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    receipt: DispatchReceipt
    checkpoint_id: PathComponent
    brief_review_path: RootPath
    brief_review_sha256: Sha256
    current_candidate: NonEmptyText
    review_id: PathComponent
    correction_history_id: PositiveInt


type DispatchChoice = (
    OrdinaryDispatchChoice
    | ReviewedDispatchChoice
    | CorrectionDispatchChoice
    | ReuseCorrectionDispatchChoice
    | LocalCorrectionDispatchChoice
    | CandidateCorrectionDispatchChoice
    | ReplacementReadinessChoice
    | ReviewedFileDispatchChoice
    | CorrectionFileDispatchChoice
    | ReuseCorrectionFileDispatchChoice
    | LocalCorrectionFileDispatchChoice
    | CandidateCorrectionFileDispatchChoice
    | ReplacementReadinessFileChoice
)


class DispatchRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    dispatch: DispatchChoice


class ReviewChoiceBase(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    runtime: dispatch_models.NativeRuntime
    background: bool


class InitialReviewChoice(ReviewChoiceBase, tag="initial", tag_field="kind", frozen=True):
    pass


class PackageInitialReviewChoice(ReviewChoiceBase, tag="package-initial", tag_field="kind", frozen=True):
    checkpoint_history_id: PositiveInt


class CorrectionReviewChoice(ReviewChoiceBase, tag="correction", tag_field="kind", frozen=True):
    correction_history_id: PositiveInt


class PackageCorrectionReviewChoice(ReviewChoiceBase, tag="package-correction", tag_field="kind", frozen=True):
    checkpoint_history_id: PositiveInt
    correction_history_id: PositiveInt


class AmendmentDeltaReviewChoice(ReviewChoiceBase, tag="amendment-delta", tag_field="kind", frozen=True):
    """Review only the diff since the ready-reviewed candidate an amendment captured, when Pinboard records one."""


class MergeDeltaReviewChoice(ReviewChoiceBase, tag="merge-delta", tag_field="kind", frozen=True):
    """Commission an independent focused delta review after refreshing a ready-reviewed attempt onto a newer base."""

    prior_candidate_review_ref_id: PositiveInt


class RecordReadyReviewChoice(
    msgspec.Struct, tag="record-ready", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    candidate_snapshot_sha256: Sha256
    accepted_brief_sha256: Sha256
    result_sha256: Sha256
    review_sha256: Sha256
    reviewer_prompt_sha256: Sha256
    reviewer_task_id: RuntimeIdentity
    verdict: Literal["ready"]
    acceptance_evidence: NonEmptyText


type ReviewLaunchChoice = (
    InitialReviewChoice
    | PackageInitialReviewChoice
    | CorrectionReviewChoice
    | PackageCorrectionReviewChoice
    | AmendmentDeltaReviewChoice
    | MergeDeltaReviewChoice
)


class LandingDifferenceChoice(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    attempt_id: PathComponent
    candidate_review_ref_id: PositiveInt
    target: action_models.IntegrationTarget
    pre_landing_revision: action_models.FullGitCommit
    landed_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload | msgspec.UnsetType = msgspec.UNSET


class ObserveLandingDifferenceChoice(
    LandingDifferenceChoice, tag="observe-landing-difference", tag_field="kind", frozen=True
):
    pass


class CommissionLandingDifferenceChoice(
    LandingDifferenceChoice, tag="commission-landing-difference", tag_field="kind", frozen=True
):
    runtime: dispatch_models.NativeRuntime
    background: bool


class RecordLandingDifferenceChoice(
    LandingDifferenceChoice, tag="record-landing-difference", tag_field="kind", frozen=True
):
    review: work_brief_models.LandingDifferenceReview


type LandingReviewChoice = (
    ObserveLandingDifferenceChoice | CommissionLandingDifferenceChoice | RecordLandingDifferenceChoice
)
type ReviewChoice = ReviewLaunchChoice | RecordReadyReviewChoice | LandingReviewChoice


class ReviewJobRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    review: ReviewChoice


class ReviewLaunchStarter(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    runtime: None
    background: None


class InitialReviewStarter(ReviewLaunchStarter, tag="initial", tag_field="kind", frozen=True):
    pass


class PackageInitialReviewStarter(ReviewLaunchStarter, tag="package-initial", tag_field="kind", frozen=True):
    checkpoint_history_id: None


class CorrectionReviewStarter(ReviewLaunchStarter, tag="correction", tag_field="kind", frozen=True):
    correction_history_id: None


class PackageCorrectionReviewStarter(ReviewLaunchStarter, tag="package-correction", tag_field="kind", frozen=True):
    checkpoint_history_id: None
    correction_history_id: None


class ReviewStarterArguments[ChoiceT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    review: ChoiceT


class ReviewInvocation[ChoiceT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    tool: Literal["pinboard_review_job"]
    arguments: ReviewStarterArguments[ChoiceT]


class ReviewLaunchInvocations(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    initial: ReviewInvocation[InitialReviewStarter]
    package_initial: ReviewInvocation[PackageInitialReviewStarter]
    correction: ReviewInvocation[CorrectionReviewStarter]
    package_correction: ReviewInvocation[PackageCorrectionReviewStarter]


class RecordReadyReviewStarter(
    msgspec.Struct, tag="record-ready", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    candidate_snapshot_sha256: Sha256
    accepted_brief_sha256: Sha256
    result_sha256: Sha256
    reviewer_prompt_sha256: Sha256
    review_sha256: None
    reviewer_task_id: None
    verdict: None
    acceptance_evidence: None


class TransitionReceipt[KindT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    action_id: TransitionActionIdentity[KindT]
    subject_revision: NonEmptyText


class ProjectTransitionRequest[KindT, PayloadT](
    msgspec.Struct, tag="project", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    receipt: TransitionReceipt[KindT]
    payload: PayloadT
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


class WorkerTransitionRequest[KindT, PayloadT](
    msgspec.Struct, tag="worker", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    receipt: TransitionReceipt[KindT]
    payload: PayloadT
    lease_id: RuntimeIdentity
    generation: PositiveInt


class PreparerTransitionRequest[KindT, PayloadT](
    msgspec.Struct, tag="preparer", tag_field="role", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    receipt: TransitionReceipt[KindT]
    payload: PayloadT
    lease_id: RuntimeIdentity
    generation: PositiveInt


type AcceptCheckpointTransitionRequest = ProjectTransitionRequest[
    Literal["accept-checkpoint"], action_models.AcceptCheckpointInputPayload
]
type AcceptReviewAndContinueTransitionRequest = ProjectTransitionRequest[
    Literal["accept-review-and-continue"], action_models.AcceptReviewAndContinueInputPayload
]
type ActivateTransitionRequest = PreparerTransitionRequest[Literal["activate"], action_models.ActivateInputPayload]
type BlockTransitionRequest = ProjectTransitionRequest[Literal["block"], action_models.BlockInputPayload]
type BlockItemTransitionRequest = ProjectTransitionRequest[Literal["block-item"], action_models.BlockInputPayload]
type DirectCompleteTransitionRequest = ProjectTransitionRequest[Literal["complete"], action_models.EvidenceInputPayload]
type ReviewedCompleteTransitionRequest = ProjectTransitionRequest[
    Literal["complete"], action_models.ReviewedCompleteInputPayload
]
type MergeProposalTransitionRequest = ProjectTransitionRequest[
    Literal["merge-proposal"], action_models.MergeProposalInputPayload
]
type PauseTransitionRequest = ProjectTransitionRequest[Literal["pause"], action_models.PlainPauseInputPayload]
type WorkerPauseTransitionRequest = WorkerTransitionRequest[Literal["pause"], action_models.PlainPauseInputPayload]
type DecisionPauseTransitionRequest = ProjectTransitionRequest[Literal["pause"], decision_batches.PauseDecisionsInput]
type WorkerDecisionPauseTransitionRequest = WorkerTransitionRequest[
    Literal["pause"], decision_batches.PauseDecisionsInput
]
type RejectProposalTransitionRequest = ProjectTransitionRequest[
    Literal["reject-proposal"], action_models.RejectProposalInputPayload
]
type RecordAmendmentTransitionRequest = ProjectTransitionRequest[
    Literal["record-amendment"], action_models.RecordAmendmentInputPayload
]
type RecordReplacementTransitionRequest = ProjectTransitionRequest[
    Literal["record-replacement"], action_models.RecordPlannedReplacementInputPayload
]
type RebindAttemptTransitionRequest = ProjectTransitionRequest[
    Literal["rebind-attempt"], action_models.RebindAttemptInputPayload
]
type RefreshBaseTransitionRequest = ProjectTransitionRequest[
    Literal["refresh-base"], action_models.RefreshBaseInputPayload
]
type ResumeTransitionRequest = ProjectTransitionRequest[Literal["resume"], action_models.ResumeInputPayload]
type ResolveDecisionsTransitionRequest = ProjectTransitionRequest[
    Literal["resume"], decision_batches.ResolveDecisionsInput
]
type ReturnForCorrectionTransitionRequest = ProjectTransitionRequest[
    Literal["return-for-correction"], action_models.ReasonInputPayload
]
type RetainTemporarilyTransitionRequest = ProjectTransitionRequest[
    Literal["retain-temporarily"], action_models.RetainTemporarilyInputPayload
]
type ReviseItemTransitionRequest = ProjectTransitionRequest[
    Literal["revise-item"], action_models.ReviseItemInputPayload
]
type SubmitReviewTransitionRequest = WorkerTransitionRequest[
    Literal["submit-review"], action_models.SubmitReviewInputPayload
]
type DeclaredSubmitReviewTransitionRequest = WorkerTransitionRequest[
    Literal["submit-review"], action_models.DeclaredSubmitReviewInputPayload
]

type TransitionRequest = (
    AcceptCheckpointTransitionRequest
    | AcceptReviewAndContinueTransitionRequest
    | ActivateTransitionRequest
    | BlockTransitionRequest
    | BlockItemTransitionRequest
    | DirectCompleteTransitionRequest
    | ReviewedCompleteTransitionRequest
    | MergeProposalTransitionRequest
    | PauseTransitionRequest
    | WorkerPauseTransitionRequest
    | DecisionPauseTransitionRequest
    | WorkerDecisionPauseTransitionRequest
    | RejectProposalTransitionRequest
    | RecordAmendmentTransitionRequest
    | RecordReplacementTransitionRequest
    | RebindAttemptTransitionRequest
    | RefreshBaseTransitionRequest
    | ResumeTransitionRequest
    | ResolveDecisionsTransitionRequest
    | ReturnForCorrectionTransitionRequest
    | RetainTemporarilyTransitionRequest
    | ReviseItemTransitionRequest
    | SubmitReviewTransitionRequest
    | DeclaredSubmitReviewTransitionRequest
)


class TransitionEnvelope[RequestT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: RequestT


class CloseRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The pinboard_close tool's ordinary top-level arguments; close has one project role and no wrapper."""

    project_root: RootPath
    work_root: RootPath
    receipt: TransitionReceipt[Literal["close"]]
    payload: action_models.CloseInputPayload
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


def decode_transition_request(raw: Mapping[str, JsonValue]) -> TransitionRequest:  # noqa: C901, PLR0912, PLR0915 - exhaustive exact wire leaves
    """Decode one strict envelope and exact leaf before resources or effects.

    Transition leaves share role tags, so receipt action identity selects the
    leaf. Complete additionally distinguishes its independently required payload
    shapes. These relational choices cannot be an ordinary tagged union. Close
    is not a leaf: it has its own human-confirmed pinboard_close request.

    This is the MCP request decoding boundary: the receipt's action kind is
    caller-supplied text, so a kind that names no transition leaf raises
    `ValueError`, which the transition tool returns as a typed request rejection.
    """

    inner = raw.get("request")
    receipt = inner.get("receipt") if isinstance(inner, dict) else None
    if isinstance(inner, dict) and not isinstance(receipt, dict):
        if "action" in inner:
            raise ValueError(
                "Transition request supplied 'request.action' instead of 'request.receipt'; no action identity was "
                "decoded (placeholder action_id 'inspect'/'invalid'). Pass request.receipt: "
                "{'action_id': {'kind': '<action>', 'subject': '<id>'}, 'subject_revision': '<revision>'} "
                "containing only action_id and subject_revision from pinboard_actions, not the whole action."
            )
        if "action_id" in inner or "subject_revision" in inner:
            misplaced = ", ".join(f"request.{key}" for key in ("action_id", "subject_revision") if key in inner)
            raise ValueError(
                f"Transition request placed receipt fields at the top of request ({misplaced}) instead of inside "
                "'request.receipt'; no action identity was decoded (placeholder action_id 'inspect'/'invalid'). "
                "Pass request.receipt: {'action_id': {'kind': '<action>', 'subject': '<id>'}, "
                "'subject_revision': '<revision>'} containing only action_id and subject_revision from pinboard_actions."
            )
        raise ValueError(
            "Transition request is missing 'request.receipt'; no action identity was decoded (placeholder action_id "
            "'inspect'/'invalid'). Pass request.receipt: {'action_id': {'kind': '<action>', 'subject': '<id>'}, "
            "'subject_revision': '<revision>'} containing only action_id and subject_revision from pinboard_actions."
        )
    action_id = receipt.get("action_id") if isinstance(receipt, dict) else None
    kind = action_id.get("kind") if isinstance(action_id, dict) else None
    if isinstance(receipt, dict) and (not isinstance(action_id, dict) or not isinstance(kind, str)):
        raise ValueError(
            "Transition request 'request.receipt' is missing a valid 'action_id'; no action identity was decoded "
            "(placeholder action_id 'inspect'/'invalid'). Pass request.receipt: {'action_id': {'kind': '<action>', "
            "'subject': '<id>'}, 'subject_revision': '<revision>'} containing only action_id and subject_revision "
            "from pinboard_actions."
        )
    request: TransitionRequest
    match kind:
        case "accept-checkpoint":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[AcceptCheckpointTransitionRequest], strict=True
            ).request
        case "accept-review-and-continue":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[AcceptReviewAndContinueTransitionRequest], strict=True
            ).request
        case "activate":
            request = msgspec.convert(raw, type=TransitionEnvelope[ActivateTransitionRequest], strict=True).request
        case "block":
            request = msgspec.convert(raw, type=TransitionEnvelope[BlockTransitionRequest], strict=True).request
        case "block-item":
            request = msgspec.convert(raw, type=TransitionEnvelope[BlockItemTransitionRequest], strict=True).request
        case "complete":
            payload = inner.get("payload") if isinstance(inner, dict) else None
            schema = payload.get("schema") if isinstance(payload, dict) else None
            if schema is not None:
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[ReviewedCompleteTransitionRequest], strict=True
                ).request
            else:
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[DirectCompleteTransitionRequest], strict=True
                ).request
        case "merge-proposal":
            request = msgspec.convert(raw, type=TransitionEnvelope[MergeProposalTransitionRequest], strict=True).request
        case "pause":
            payload = inner.get("payload") if isinstance(inner, dict) else None
            schema = payload.get("schema") if isinstance(payload, dict) else None
            role = inner.get("role") if isinstance(inner, dict) else None
            if schema is not None:
                if role == "worker":
                    request = msgspec.convert(
                        raw, type=TransitionEnvelope[WorkerDecisionPauseTransitionRequest], strict=True
                    ).request
                else:
                    request = msgspec.convert(
                        raw, type=TransitionEnvelope[DecisionPauseTransitionRequest], strict=True
                    ).request
            elif role == "worker":
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[WorkerPauseTransitionRequest], strict=True
                ).request
            else:
                request = msgspec.convert(raw, type=TransitionEnvelope[PauseTransitionRequest], strict=True).request
        case "reject-proposal":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[RejectProposalTransitionRequest], strict=True
            ).request
        case "record-amendment":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[RecordAmendmentTransitionRequest], strict=True
            ).request
        case "record-replacement":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[RecordReplacementTransitionRequest], strict=True
            ).request
        case "rebind-attempt":
            request = msgspec.convert(raw, type=TransitionEnvelope[RebindAttemptTransitionRequest], strict=True).request
        case "refresh-base":
            request = msgspec.convert(raw, type=TransitionEnvelope[RefreshBaseTransitionRequest], strict=True).request
        case "resume":
            payload = inner.get("payload") if isinstance(inner, dict) else None
            schema = payload.get("schema") if isinstance(payload, dict) else None
            if schema is not None:
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[ResolveDecisionsTransitionRequest], strict=True
                ).request
            else:
                request = msgspec.convert(raw, type=TransitionEnvelope[ResumeTransitionRequest], strict=True).request
        case "return-for-correction":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[ReturnForCorrectionTransitionRequest], strict=True
            ).request
        case "retain-temporarily":
            request = msgspec.convert(
                raw, type=TransitionEnvelope[RetainTemporarilyTransitionRequest], strict=True
            ).request
        case "revise-item":
            request = msgspec.convert(raw, type=TransitionEnvelope[ReviseItemTransitionRequest], strict=True).request
        case "submit-review":
            payload = inner.get("payload") if isinstance(inner, dict) else None
            schema = payload.get("schema") if isinstance(payload, dict) else None
            if schema is None:
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[SubmitReviewTransitionRequest], strict=True
                ).request
            else:
                request = msgspec.convert(
                    raw, type=TransitionEnvelope[DeclaredSubmitReviewTransitionRequest], strict=True
                ).request
        case _:
            raise ValueError(f"Action '{kind}' is not a supported MCP transition.")
    return request


class AuthorityRequestBase(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath


class PreparationAuthorityStatusRequest(
    AuthorityRequestBase, tag="status", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    item_id: PathComponent


class PreparationAuthorityStartRequest(
    AuthorityRequestBase, tag="start", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    item_id: PathComponent
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    ttl_seconds: PositiveInt


class PreparationAuthorityRenewRequest(
    AuthorityRequestBase, tag="renew", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    item_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt
    ttl_seconds: PositiveInt


class PreparationAuthorityReleaseRequest(
    AuthorityRequestBase, tag="release", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    item_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt


class PreparationAuthorityRevokeRequest(
    AuthorityRequestBase, tag="revoke", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    item_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


type PreparationAuthorityRequest = (
    PreparationAuthorityStatusRequest
    | PreparationAuthorityStartRequest
    | PreparationAuthorityRenewRequest
    | PreparationAuthorityReleaseRequest
    | PreparationAuthorityRevokeRequest
)


class AttemptAuthorityStatusRequest(
    AuthorityRequestBase, tag="status", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent


class AttemptAuthorityAcquireRequest(
    AuthorityRequestBase, tag="acquire", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    ttl_seconds: PositiveInt


class AttemptAuthorityRenewRequest(
    AuthorityRequestBase, tag="renew", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt
    ttl_seconds: PositiveInt


class AttemptAuthorityReleaseRequest(
    AuthorityRequestBase, tag="release", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt


class AttemptAuthorityRevokeRequest(
    AuthorityRequestBase, tag="revoke", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    attempt_id: PathComponent
    lease_id: RuntimeIdentity
    generation: PositiveInt
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity


type AttemptAuthorityRequest = (
    AttemptAuthorityStatusRequest
    | AttemptAuthorityAcquireRequest
    | AttemptAuthorityRenewRequest
    | AttemptAuthorityReleaseRequest
    | AttemptAuthorityRevokeRequest
)


class PreparationAuthorityEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: PreparationAuthorityRequest


class AttemptAuthorityEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: AttemptAuthorityRequest


class FailureObservation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: NonEmptyText
    value: JsonScalar


class FailureMismatch(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: NonEmptyText
    expected: JsonScalar
    observed: JsonScalar


class _UnchangedReadRejection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["rejected"]
    code: NonEmptyText
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "do-not-retry", "refresh-action", "reacquire-authority"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class _InvalidReadRequest(_UnchangedReadRejection, frozen=True):
    retry: Literal["correct-input"]
    observed: Empty
    mismatches: Empty


class _ReadEvidenceUnavailable(_UnchangedReadRejection, frozen=True):
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=1)]
    mismatches: Annotated[tuple[FailureMismatch, ...], msgspec.Meta(min_length=1)]


class _DamagedReadEvidence(_ReadEvidenceUnavailable, frozen=True):
    retry: Literal["do-not-retry"]
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=4)]
    recovery: NonEmptyText


class ItemStatusInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.ItemStatusInvalidCode


class ItemStatusUnavailable(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.ItemStatusUnavailableCode


class ItemStatusInconsistent(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.ItemStatusInconsistentCode
    retry: Literal["do-not-retry"]


class BranchOwnerNotFound(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.BranchOwnerNotFoundCode
    retry: Literal["correct-input"]
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=2)]
    mismatches: Empty
    recovery: NonEmptyText


class ItemStatusReceiptDamaged(_DamagedReadEvidence, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.DamagedReceiptResultCode


class IntegrationTargetUnresolved(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.IntegrationTargetUnresolvedCode
    retry: Literal["correct-input"]
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=2)]
    mismatches: Empty
    recovery: NonEmptyText


class IntegrationCandidateUnavailable(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.IntegrationCandidateUnavailableCode
    retry: Literal["correct-input"]
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=4)]
    mismatches: Empty
    recovery: NonEmptyText


class IntegrationCandidateEvidenceInvalid(_DamagedReadEvidence, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.IntegrationCandidateEvidenceInvalidCode


class ItemStatusGitUnavailable(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-item-status-result/v3"]
    code: diagnostic_codes.ItemStatusGitCode
    retry: Literal["correct-input"]
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=1)]
    mismatches: Empty
    recovery: NonEmptyText


class OverviewRejected(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-overview-result/v1"]
    code: diagnostic_codes.OverviewRejectedCode


class ActionsInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: diagnostic_codes.ActionsInvalidCode


class ItemDefinitionRejected(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-item-definition-result/v1"]
    code: diagnostic_codes.ItemDefinitionRejectedCode


class ActionUnavailable(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: diagnostic_codes.ActionUnavailableCode
    retry: Literal["refresh-action"]


class ActionEvidenceDamaged(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: diagnostic_codes.ActionUnavailableCode
    retry: Literal["do-not-retry"]


class ActionCoverageUnavailable(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: diagnostic_codes.ActionCoverageUnavailableCode
    retry: Literal["do-not-retry"]


class ActionRouteClassificationRequired(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: Literal["ROUTE_CLASSIFICATION_REQUIRED"]
    retry: Literal["correct-input"]


class AttemptLeaseRequired(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    code: diagnostic_codes.AttemptLeaseRequiredCode
    retry: Literal["reacquire-authority"]


class AttemptInspectInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    code: diagnostic_codes.AttemptInspectInvalidCode


class AttemptNotFound(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    code: diagnostic_codes.AttemptNotFoundCode


class AttemptBriefInvalid(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    code: diagnostic_codes.AttemptBriefInvalidCode
    retry: Literal["do-not-retry"]


class AttemptReceiptDamaged(_DamagedReadEvidence, frozen=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    code: diagnostic_codes.DamagedReceiptResultCode


class AttemptActionUnavailable(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    code: diagnostic_codes.ActionUnavailableCode
    retry: Literal["refresh-action"]


class ArtifactVerificationInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-artifact-verification-result/v1"]
    code: diagnostic_codes.ArtifactVerificationInvalidCode


class ArtifactReferenceMismatch(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-artifact-verification-result/v1"]
    code: diagnostic_codes.ArtifactReferenceMismatchCode
    retry: Literal["correct-input"]


class ArtifactBytesInvalid(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-artifact-verification-result/v1"]
    code: diagnostic_codes.ArtifactBytesInvalidCode
    retry: Literal["do-not-retry"]


class BriefLookupInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-brief-lookup-result/v1"]
    code: diagnostic_codes.BriefLookupInvalidCode


class BriefNotFound(_ReadEvidenceUnavailable, frozen=True):
    schema: Literal["pinboard-mcp-brief-lookup-result/v1"]
    code: diagnostic_codes.BriefNotFoundCode
    retry: Literal["correct-input"]


class CloseCallStarter(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Replace unresolved null values using the destination's negotiated input schema."""

    project_root: RootPath
    work_root: RootPath
    receipt: TransitionReceipt[decision_models.ActionKind]
    payload: None
    actor_task_id: None
    actor_host_id: None


class ProjectCallStarter(CloseCallStarter, tag="project", tag_field="role", frozen=True):
    pass


type TransitionCallStarter = (
    ProjectCallStarter
    | WorkerTransitionRequest[decision_models.ActionKind, None]
    | PreparerTransitionRequest[decision_models.ActionKind, None]
)


class TransitionInvocation(
    msgspec.Struct, tag="pinboard_transition", tag_field="tool", frozen=True, forbid_unknown_fields=True
):
    """Copy arguments and replace null payload/actor values from the action contract and caller facts before calling."""

    arguments: TransitionEnvelope[TransitionCallStarter]


class CloseInvocation(msgspec.Struct, tag="pinboard_close", tag_field="tool", frozen=True, forbid_unknown_fields=True):
    arguments: CloseCallStarter


class DispatchCallChoice(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Choose kind and add its required semantic fields from pinboard_dispatch's input schema; retain receipt."""

    receipt: DispatchReceipt
    kind: None


class DispatchCallStarter(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: RootPath
    work_root: RootPath
    dispatch: DispatchCallChoice


class DispatchInvocation(
    msgspec.Struct, tag="pinboard_dispatch", tag_field="tool", frozen=True, forbid_unknown_fields=True
):
    arguments: DispatchCallStarter


type ActionInvocation = TransitionInvocation | CloseInvocation | DispatchInvocation | None


def action_invocation_tool(
    kind: decision_models.ActionKind,
) -> Literal["pinboard_transition", "pinboard_close", "pinboard_dispatch"] | None:
    """Select only the destinations covered by action-call starters."""
    match kind:
        case decision_models.ActionKind.DISPATCH:
            return "pinboard_dispatch"
        case decision_models.ActionKind.CLOSE:
            return "pinboard_close"
        case (
            decision_models.ActionKind.START_PR_REVIEW
            | decision_models.ActionKind.REVIEW_PR_BRIEF
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.CLOSE_PR_REVIEW
            | decision_models.ActionKind.CANCEL
            | decision_models.ActionKind.CONSOLIDATE
            | decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.REPORT_BLOCKER
        ):
            return None
        case (
            decision_models.ActionKind.ACCEPT_CHECKPOINT
            | decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.RECORD_AMENDMENT
            | decision_models.ActionKind.ACTIVATE
            | decision_models.ActionKind.BLOCK
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.COMPLETE
            | decision_models.ActionKind.MERGE_PROPOSAL
            | decision_models.ActionKind.PAUSE
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REBIND_ATTEMPT
            | decision_models.ActionKind.REFRESH_BASE
            | decision_models.ActionKind.RESUME
            | decision_models.ActionKind.RETURN_FOR_CORRECTION
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVISE_ITEM
            | decision_models.ActionKind.SUBMIT_REVIEW
        ):
            return "pinboard_transition"
        case _ as unreachable:
            assert_never(unreachable)


def action_invocation(action: action_models.ActionView, project_root: str, work_root: str) -> ActionInvocation:
    """Preserve discovered inputs; null values require caller facts and grant no execution authority."""
    tool = action_invocation_tool(action.kind)
    if tool == "pinboard_dispatch":
        assert action.subject_revision is not None
        return DispatchInvocation(
            DispatchCallStarter(
                project_root,
                work_root,
                DispatchCallChoice(
                    DispatchReceipt(TransitionActionIdentity("dispatch", action.subject), action.subject_revision),
                    None,
                ),
            )
        )
    if tool is None:
        return None
    assert action.subject_revision is not None
    receipt = TransitionReceipt(TransitionActionIdentity(action.kind, action.subject), action.subject_revision)
    if tool == "pinboard_close":
        return CloseInvocation(CloseCallStarter(project_root, work_root, receipt, None, None, None))
    match action.authorization:
        case "project":
            request: TransitionCallStarter = ProjectCallStarter(project_root, work_root, receipt, None, None, None)
        case "attempt":
            assert action.lease_id is not None and action.generation is not None
            request = WorkerTransitionRequest(
                project_root, work_root, receipt, None, action.lease_id, action.generation
            )
        case "preparation":
            assert action.lease_id is not None and action.generation is not None
            request = PreparerTransitionRequest(
                project_root, work_root, receipt, None, action.lease_id, action.generation
            )
        case "observer":
            return None
        case _ as unreachable:
            assert_never(unreachable)
    return TransitionInvocation(TransitionEnvelope(request))


class ActionView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    action_id: ActionIdentity
    label: NonEmptyText
    subject_revision: NonEmptyText | None
    authorization: action_models.ActionAuthorization
    lease_id: NonEmptyText | None
    generation: PositiveInt | None
    semantics: action_models.ActionSemanticsView
    input_contract: action_models.InputContractView
    invocation: ActionInvocation
    instructions: ActionInstructions

    def __post_init__(self) -> None:
        identity = self.action_id
        projected = action_models.ActionView(
            identity.kind,
            identity.subject,
            self.label,
            self.subject_revision,
            self.authorization,
            self.lease_id,
            self.generation,
            self.semantics,
            self.input_contract,
        )
        match self.invocation:
            case TransitionInvocation(arguments=arguments):
                project_root, work_root = arguments.request.project_root, arguments.request.work_root
            case CloseInvocation(arguments=arguments) | DispatchInvocation(arguments=arguments):
                project_root, work_root = arguments.project_root, arguments.work_root
            case None:
                if action_invocation_tool(identity.kind) is not None:
                    raise ValueError("this action requires an invocation starter")
                return
            case _ as unreachable:
                assert_never(unreachable)
        if self.invocation != action_invocation(projected, project_root, work_root):
            raise ValueError("action invocation must preserve its exact receipt, authority and destination")


class ActionsSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-actions-result/v1"]
    status: Literal["ok"]
    actions: tuple[ActionView, ...]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class SubjectActionsSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-subject-actions-result/v1"]
    status: Literal["ok"]
    subject: ActionSubject
    actions: tuple[ActionIdentity, ...]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class CompletionActionView(ActionView, frozen=True, forbid_unknown_fields=True):
    input_contract: action_models.CompletionInputContractView


class CompletionActionsSuccess(ActionsSuccess, frozen=True, forbid_unknown_fields=True):
    actions: Annotated[tuple[CompletionActionView, ...], msgspec.Meta(min_length=1, max_length=1)]


class CloseActionView(ActionView, frozen=True, forbid_unknown_fields=True):
    replacement_coverage: obligation_coverage.CoverageReport | None


class CloseActionsSuccess(ActionsSuccess, frozen=True, forbid_unknown_fields=True):
    actions: Annotated[tuple[CloseActionView, ...], msgspec.Meta(min_length=1, max_length=1)]


class AcceptedBriefIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: PositiveInt
    path: NonEmptyText
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    accepted_revision: PositiveInt
    accepted_scope_revision: PositiveInt
    accepted_scope_digest: Sha256


class EvidenceAbsent(msgspec.Struct, tag="absent", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    path: NonEmptyText


class EvidencePresent(msgspec.Struct, tag="present", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    path: NonEmptyText
    sha256: Sha256
    size_bytes: NonNegativeInt


type EvidenceReference = EvidenceAbsent | EvidencePresent


class CandidateReviewAbsent(msgspec.Struct, tag="absent", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class CandidateReviewPresent(msgspec.Struct, tag="present", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    accepted_revision: PositiveInt


type CandidateReviewReference = CandidateReviewAbsent | CandidateReviewPresent


# Each live state's legal actions name their kinds as strings on the wire; the target tag selects attempt or item.
class ActiveAttemptAction(msgspec.Struct, tag="attempt", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal["continue", "dispatch", "record-amendment", "rebind-attempt", "pause", "block", "complete"]


class ReviewAttemptAction(msgspec.Struct, tag="attempt", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal[
        "return-for-correction",
        "review-candidate",
        "refresh-base",
        "accept-checkpoint",
        "accept-review-and-continue",
        "record-amendment",
        "complete",
    ]


class PausedAttemptAction(msgspec.Struct, tag="attempt", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal["complete", "rebind-attempt"]


class LiveItemAction(msgspec.Struct, tag="item", tag_field="target", frozen=True, forbid_unknown_fields=True):
    """An item action of an active or review attempt."""

    action_kind: Literal["record-replacement", "retain-temporarily", "revise-item"]


class HeldItemAction(msgspec.Struct, tag="item", tag_field="target", frozen=True, forbid_unknown_fields=True):
    """An item action of a paused or blocked attempt."""

    action_kind: Literal["record-replacement", "close", "retain-temporarily", "revise-item", "resume"]


type ActiveLegalAction = ActiveAttemptAction | LiveItemAction
type ReviewLegalAction = ReviewAttemptAction | LiveItemAction
type PausedLegalAction = PausedAttemptAction | HeldItemAction
type BlockedLegalAction = HeldItemAction


class ActiveNextAction(msgspec.Struct, tag="attempt", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal["continue", "rebind-attempt", "pause", "complete"]


class ReviewNextAction(msgspec.Struct, tag="attempt", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal["accept-checkpoint", "complete", "return-for-correction"]


class HeldNextAction(msgspec.Struct, tag="item", tag_field="target", frozen=True, forbid_unknown_fields=True):
    action_kind: Literal["resume", "close"]


class ActiveContinuationAction(msgspec.Struct, tag="action", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    action: ActiveNextAction
    condition: NonEmptyText


class ReviewContinuationAction(msgspec.Struct, tag="action", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    action: ReviewNextAction
    condition: NonEmptyText


class HeldContinuationAction(msgspec.Struct, tag="action", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    action: HeldNextAction
    condition: NonEmptyText


class ContinuationReview(
    msgspec.Struct, tag="review-subagent", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    candidate_revision: NonEmptyText
    required_capability: Literal["runtime-subagent"]


class ContinuationReconcileRepository(
    msgspec.Struct, tag="reconcile-repository", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    candidate_revision: NonEmptyText
    condition: NonEmptyText


class ContinuationDependencies(
    msgspec.Struct, tag="wait-for-dependencies", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    dependencies: Annotated[
        tuple[DependencyPayload, ...], msgspec.Meta(min_length=1, extra_json_schema={"uniqueItems": True})
    ]


class ContinuationRefreshTarget(
    msgspec.Struct, tag="refresh-target", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: NonEmptyText


class ContinuationPermissionRecovery(
    msgspec.Struct, tag="permission-recovery", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: NonEmptyText
    effect: query_models.RuntimeEffect
    status: Literal["denied", "unknown", "missing"]


type PendingCandidateRelation = Literal[
    "candidate-pending-on-accepted-base", "candidate-pending-on-squash-equivalent-base"
]


class ContinuationRepositoryDisposition(
    msgspec.Struct, tag="repository-disposition", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: NonEmptyText
    relation: PendingCandidateRelation


class ContinuationCommitThenReinspect(
    msgspec.Struct, tag="commit-then-reinspect", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: NonEmptyText
    relation: PendingCandidateRelation


class ContinuationRepositoryCleanup(
    msgspec.Struct, tag="repository-cleanup", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: NonEmptyText


type ReconciliationContinuation = (
    ContinuationRefreshTarget
    | ContinuationPermissionRecovery
    | ContinuationRepositoryDisposition
    | ContinuationCommitThenReinspect
    | ContinuationRepositoryCleanup
)
type ReviewContinuationOperation = (
    ContinuationReview | ContinuationReconcileRepository | ReconciliationContinuation | ReviewContinuationAction
)
type HeldContinuationOperation = ContinuationDependencies | HeldContinuationAction

type ForbiddenRoutes = tuple[
    Literal["create-user-task"], Literal["wake-user-task"], Literal["return-ownership-to-parent"]
]


class TerminalAttemptContinuation(
    msgspec.Struct, tag="done", tag_field="state", frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-attempt-continuation/v2"]
    attempt_id: PathComponent
    item_id: PathComponent
    revision: PositiveInt
    owner_task_id: None
    terminal: Literal[True]
    user_input_required: Literal[False]
    next_operation: None
    legal_actions: Empty
    forbidden_routes: ForbiddenRoutes


class CancelledAttemptContinuation(
    TerminalAttemptContinuation, tag="dropped", tag_field="state", frozen=True, forbid_unknown_fields=True
):
    """Dropped parent disposition for a terminal retained attempt."""


class SupersededAttemptContinuation(
    TerminalAttemptContinuation, tag="superseded", tag_field="state", frozen=True, forbid_unknown_fields=True
):
    """Superseded parent disposition for a terminal retained attempt."""


class NonterminalAttemptContinuationBase[OperationT, ActionT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One live state's continuation: its state tag fixes the next operations and legal action kinds it admits."""

    schema: Literal["pinboard-attempt-continuation/v2"]
    attempt_id: PathComponent
    item_id: PathComponent
    revision: PositiveInt
    owner_task_id: RuntimeIdentity
    terminal: Literal[False]
    user_input_required: Literal[False]
    next_operation: OperationT
    legal_actions: Annotated[tuple[ActionT, ...], msgspec.Meta(min_length=1, extra_json_schema={"uniqueItems": True})]
    forbidden_routes: ForbiddenRoutes
    decision_batch: decision_batches.DecisionBatchView | None


class ActiveAttemptContinuation(
    NonterminalAttemptContinuationBase[ActiveContinuationAction, ActiveLegalAction],
    tag="active",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    pass


class ReviewAttemptContinuation(
    NonterminalAttemptContinuationBase[ReviewContinuationOperation, ReviewLegalAction],
    tag="review",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    pass


class PausedAttemptContinuation(
    NonterminalAttemptContinuationBase[HeldContinuationOperation, PausedLegalAction],
    tag="paused",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    pause_reason: NonEmptyText | None
    unblocker: unblockers.UnblockerPayload


class BlockedAttemptContinuation(
    NonterminalAttemptContinuationBase[HeldContinuationOperation, BlockedLegalAction],
    tag="blocked",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    unblocker: unblockers.UnblockerPayload


type NonterminalAttemptContinuation = (
    ActiveAttemptContinuation | ReviewAttemptContinuation | PausedAttemptContinuation | BlockedAttemptContinuation
)
type AttemptContinuation = (
    TerminalAttemptContinuation
    | CancelledAttemptContinuation
    | SupersededAttemptContinuation
    | NonterminalAttemptContinuation
)


class CandidateRecoveryAbsent(msgspec.Struct, tag="absent", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class CandidateRestoreArguments(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    project_root: None
    work_root: RootPath
    attempt_id: PathComponent
    candidate: NonEmptyText


class CandidateRestoreInvocation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    tool: Literal["pinboard_candidate_restore"]
    arguments: CandidateRestoreArguments
    unresolved_fields: tuple[Literal["project_root"]]


class CandidateRecoveryPresent(
    msgspec.Struct, tag="present", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    candidate_kind: Literal["working-tree", "commit"]
    candidate: NonEmptyText
    branch: NonEmptyText
    preimage_revision: NonEmptyText
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    restore: CandidateRestoreInvocation

    def __post_init__(self) -> None:
        if self.candidate != self.restore.arguments.candidate:
            raise ValueError("Recovery must retain its inspected candidate binding.")


type CandidateRecovery = CandidateRecoveryAbsent | CandidateRecoveryPresent


class TerminalAttemptInspectionSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    status: Literal["ok"]
    continuation: TerminalAttemptContinuation | CancelledAttemptContinuation | SupersededAttemptContinuation
    candidate_recovery: CandidateRecovery
    accepted_brief: None
    result: EvidenceReference
    review: EvidenceReference
    blocker: EvidenceReference
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class NonterminalAttemptInspectionSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-inspection-result/v2"]
    status: Literal["ok"]
    continuation: NonterminalAttemptContinuation
    candidate_recovery: CandidateRecovery
    candidate_review: CandidateReviewReference
    accepted_brief: AcceptedBriefIdentity
    amendments: Annotated[
        tuple[query_models.AttemptAmendmentView, ...],
        msgspec.Meta(
            description="The current approvals; with the accepted brief they form the attempt's current contract."
        ),
    ]
    result: EvidenceReference
    review: EvidenceReference
    blocker: EvidenceReference
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    review_launch: ReviewLaunchInvocations | None
    launch_recovery: Annotated[
        dispatch_models.NativeInstruction,
        msgspec.Meta(
            description="Read before native launch or launch-response recovery; host activity is not observed by Pinboard."
        ),
    ]
    turn_continuation: str | None

    def __post_init__(self) -> None:
        operation = self.continuation.next_operation
        if not isinstance(operation, ContinuationReview):
            if self.review_launch is not None:
                raise ValueError("Only a review continuation supplies review launch starters.")
            return
        if self.review_launch is None:
            raise ValueError("A review continuation requires its explicit launch selections.")
        for invocation in (
            self.review_launch.initial,
            self.review_launch.package_initial,
            self.review_launch.correction,
            self.review_launch.package_correction,
        ):
            choice = invocation.arguments.review
            if (choice.attempt_id, choice.candidate_revision) != (
                self.continuation.attempt_id,
                operation.candidate_revision,
            ):
                raise ValueError("Review launch starters must retain the inspected subject.")


class ReviewEvidenceReference(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: PositiveInt
    kind: Literal["evidence"]
    key: NonEmptyText
    revision: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    accepted_revision: PositiveInt


class CorrectionSnapshotMetadata(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    snapshot_schema: Literal[
        "pinboard-candidate-snapshot/v1", "pinboard-candidate-snapshot/v2", "pinboard-candidate-snapshot/v3"
    ]
    candidate_kind: Literal["working-tree", "commit"]
    attempt_id: NonEmptyText
    item_id: NonEmptyText
    candidate: NonEmptyText
    branch: NonEmptyText
    preimage_revision: NonEmptyText
    accepted_base_revision: NonEmptyText
    recorded_at: NonEmptyText
    diff_sha256: Sha256
    diff_size_bytes: NonNegativeInt
    excluded_untracked_paths: tuple[action_models.CanonicalRepoRelativeFile, ...]


type ReuseBlockers = Annotated[tuple[NonEmptyText, ...], msgspec.Meta(min_length=1)]


class _CorrectionReviewEvidence[EligibleT, BlockersT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Correction review facts; reuse is eligible exactly when no blocker is named."""

    attempt_id: PathComponent
    correction_history_id: PositiveInt
    correction_reason: NonEmptyText
    effective_brief: work_brief_models.WorkBrief
    effective_brief_sha256: Sha256
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256 | None
    starting_candidate: work_brief_models.PortableArtifactIdentity
    starting_candidate_reference: ReviewEvidenceReference
    starting_candidate_verification: ArtifactVerifyRequest
    starting_snapshot_metadata: CorrectionSnapshotMetadata
    reuse_eligible: EligibleT
    reuse_blockers: BlockersT


class CorrectionReviewEvidence(_CorrectionReviewEvidence[bool, tuple[NonEmptyText, ...]], frozen=True):
    """Evidence nested in another record, whose field declares the reuse correlation.

    msgspec cannot advertise a field holding either of two untagged records, so this record keeps the wide reuse
    types and its use declares `REUSE_CORRELATION` instead.
    """


REUSE_CORRELATION: dict[str, JsonSchemaValue] = {
    "anyOf": [
        {"properties": {"reuse_eligible": {"const": True}, "reuse_blockers": {"maxItems": 0}}},
        {"properties": {"reuse_eligible": {"const": False}, "reuse_blockers": {"minItems": 1}}},
    ]
}


class _CorrectionContextReady[EligibleT, BlockersT](
    _CorrectionReviewEvidence[EligibleT, BlockersT], frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-correction-context/v2"]
    status: Literal["ready"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class CorrectionContextReusable(_CorrectionContextReady[Literal[True], Empty], frozen=True):
    """The returned candidate and accepted review may be reused by a reuse-correction dispatch."""


class CorrectionContextNotReusable(_CorrectionContextReady[Literal[False], ReuseBlockers], frozen=True):
    """At least one named blocker requires a fresh correction review."""


class CorrectionContextRejected(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-correction-context/v2"]
    code: NonEmptyText
    retry: Literal["correct-input", "refresh-action", "do-not-retry"]


class ReturnReceiptEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: PositiveInt
    project_revision: PositiveInt
    action_id: NonEmptyText
    action_kind: Literal["return-for-correction"]
    subject_id: PathComponent
    artifact_ref_id: None
    authorization: Literal["project"]
    input_schema: Literal["return-for-correction/v1"]
    input_payload: NonEmptyText
    outcome_schema: Literal["transition-receipt/v1"]
    outcome_payload: NonEmptyText
    actor_task_id: NonEmptyText | None
    actor_host_id: NonEmptyText | None
    committed_at: NonEmptyText


class HistoricalReturnContext(
    msgspec.Struct, tag="historical", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_receipt: ReturnReceiptEvidence
    correction_reason: NonEmptyText
    starting_candidate: work_brief_models.PortableArtifactIdentity
    starting_candidate_reference: ReviewEvidenceReference
    starting_candidate_verification: ArtifactVerifyRequest
    starting_snapshot_metadata: CorrectionSnapshotMetadata


class CurrentCandidateReturnContext(
    msgspec.Struct, tag="current-candidate", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    return_receipt: ReturnReceiptEvidence
    review_context: Annotated[CorrectionReviewEvidence, msgspec.Meta(extra_json_schema=REUSE_CORRELATION)]
    current_candidate: work_brief_models.CorrectionCandidateBinding


class ReturnContextReady(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-return-context/v2"]
    status: Literal["ready"]
    attempt_id: PathComponent
    context: HistoricalReturnContext | CurrentCandidateReturnContext
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class ReturnContextRejected(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-return-context/v2"]
    code: NonEmptyText
    retry: Literal["correct-input", "refresh-action", "do-not-retry"]


class ArtifactVerified(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-verified-artifact-reference/v1"]
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    accepted_revision: PositiveInt
    verified: Literal[True]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


type MigrationPreviewArguments = tuple[
    Literal["--project-root"],
    RootPath,
    Literal["--work-root"],
    RootPath,
    Literal["migrate-schema"],
    Literal["--json"],
]


class SchemaMismatch(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    database_path: RootPath
    observed_schema: NonEmptyText
    required_schema: NonEmptyText
    preview_arguments: MigrationPreviewArguments | None


class TracePreflightEffects(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Auxiliary effects before the callback, independent of its ledger effect."""

    settings_parent_creation: Literal["none", "unconfirmed"]
    settings_file_creation: Literal["none", "confirmed", "unconfirmed"]
    settings_mode_write: Literal["none", "acknowledged", "unconfirmed"]
    trace_directory_creation: Literal["none", "confirmed"]


class SchemaUnsupportedResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Ledger and accepted evidence are unchanged; trace preflight effects are separate."""

    schema: Literal["pinboard-mcp-schema-result/v1"]
    status: Literal["rejected"]
    code: Literal["SCHEMA_UNSUPPORTED"]
    message: NonEmptyText
    resource: RootPath
    repair: NonEmptyText
    schema_mismatch: SchemaMismatch
    trace_preflight_effects: TracePreflightEffects
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Empty


class _StorageRecoveryResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-storage-recovery/v1"]
    status: Literal["rejected"]
    code: Literal["SQLITE_READONLY", "SQLITE_WAL_RECOVERY_REQUIRED"]
    message: NonEmptyText
    database_path: RootPath
    operation: NonEmptyText
    repair: NonEmptyText
    trace_preflight_effects: TracePreflightEffects


class StorageRecoveryUnchanged(_StorageRecoveryResult, frozen=True):
    """A read-only callback or a failure before it ran, with trace effects reported separately."""

    target_ran: bool
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty


class StorageRecoveryUnconfirmed(_StorageRecoveryResult, frozen=True):
    """The callback can write and did not report whether earlier effects committed."""

    target_ran: Literal[True]
    state_changed: None
    effect: Literal["unconfirmed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Empty


type StorageRecoveryResult = StorageRecoveryUnchanged | StorageRecoveryUnconfirmed


class TracePreflightResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-execution-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.TracePreflightResultCode
    message: NonEmptyText
    resource: NonEmptyText
    repair: NonEmptyText
    schema_mismatch: SchemaMismatch | None
    target_ran: Literal[False]
    state_changed: bool | None
    effect: Literal["unchanged", "committed", "unconfirmed"]
    retry: Literal["correct-input", "retry-same-input"]
    changed_surfaces: tuple[Literal["work-root"], ...]
    settings_parent_creation: Literal["none", "unconfirmed"]
    settings_file_creation: Literal["none", "confirmed", "unconfirmed"]
    settings_mode_write: Literal["none", "acknowledged", "unconfirmed"]
    trace_directory_creation: Literal["none", "confirmed"]
    capture_probe_effect: Literal["none", "unconfirmed"]

    def __post_init__(self) -> None:
        confirmed = (
            self.settings_file_creation == "confirmed"
            or self.settings_mode_write == "acknowledged"
            or self.trace_directory_creation == "confirmed"
        )
        unconfirmed = (
            self.settings_parent_creation == "unconfirmed"
            or self.settings_file_creation == "unconfirmed"
            or self.settings_mode_write == "unconfirmed"
            or self.capture_probe_effect == "unconfirmed"
        )
        expected = {
            "unchanged": (False, ()),
            "committed": (True, ("work-root",)),
            "unconfirmed": (None, ("work-root",) if confirmed else ()),
        }
        if self.effect != ("unconfirmed" if unconfirmed else "committed" if confirmed else "unchanged"):
            raise ValueError("Trace preflight effect disagrees with its auxiliary effects.")
        if (self.state_changed, self.changed_surfaces) != expected[self.effect]:
            raise ValueError("Trace preflight effect and changed surfaces disagree.")


class ExecutorBusyResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-execution-result/v1"]
    status: Literal["busy"]
    code: diagnostic_codes.ExecutorBusyResultCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input"]
    changed_surfaces: Empty
    observed: Empty
    mismatches: Empty


type PrReviewResult = PrReviewSuccess | PrReviewRejected
type CorrectionContextResult = CorrectionContextReusable | CorrectionContextNotReusable | CorrectionContextRejected
type ReturnContextResult = ReturnContextReady | ReturnContextRejected


class WarningResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message: NonEmptyText
    recovery: NonEmptyText


class OrderRecovery(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    tool: Literal["pinboard_overview"]
    arguments: OverviewRequest
    meaning: Literal["current-state-only-not-caller-commit-proof"]


class OrderRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-order-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.OrderRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]
    recovery: OrderRecovery | None


class _OrderCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-order-result/v1"]
    order: tuple[ordering.OrderWorkItemId, ...]
    status: StatusT
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    warning: WarningT
    recovery: OrderRecovery


class OrderCommitted(_OrderCommitted[Literal["committed"], None], frozen=True):
    pass


class OrderCommittedWithWarning(_OrderCommitted[Literal["committed-with-warning"], WarningResult], frozen=True):
    """The order committed and its generated views need the warning's repair."""


class PlacedItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: ordering.OrderWorkItemId
    position: PositiveInt
    previous_item: ordering.OrderWorkItemId | None
    next_item: ordering.OrderWorkItemId | None


class _PlacementCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-order-placement-result/v1"]
    placements: Annotated[tuple[PlacedItem, ...], msgspec.Meta(min_length=1)]
    status: StatusT
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    warning: WarningT
    recovery: OrderRecovery


class PlacementCommitted(_PlacementCommitted[Literal["committed"], None], frozen=True):
    pass


class PlacementCommittedWithWarning(_PlacementCommitted[Literal["committed-with-warning"], WarningResult], frozen=True):
    pass


type OrderResult = (
    OrderCommitted | OrderCommittedWithWarning | PlacementCommitted | PlacementCommittedWithWarning | OrderRejected
)


class ParallelPreviewRejected(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-parallel-preview-result/v1"]
    code: diagnostic_codes.ParallelPreviewRejectedCode


class ParallelPreviewSuccess(query_models.ParallelPreviewView, frozen=True):
    status: Literal["ok"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


def _committed_transition_surfaces(kind: decision_models.ActionKind) -> tuple[tuple[str, ...], ...]:
    """Own the supported action/effect combinations at the MCP result boundary."""
    match kind:
        case (
            decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.DISPATCH
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.REPORT_BLOCKER
        ):
            return ()
        case (
            decision_models.ActionKind.ACCEPT_CHECKPOINT
            | decision_models.ActionKind.REFRESH_BASE
            | decision_models.ActionKind.SUBMIT_REVIEW
        ):
            return (
                ("accepted-artifact-reference", "ledger"),
                ("immutable-artifact", "accepted-artifact-reference", "ledger"),
            )
        case decision_models.ActionKind.COMPLETE:
            return (
                ("ledger",),
                ("accepted-artifact-reference", "ledger"),
                ("immutable-artifact", "accepted-artifact-reference", "ledger"),
            )
        case (
            decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.ACTIVATE
            | decision_models.ActionKind.BLOCK
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.CANCEL
            | decision_models.ActionKind.CONSOLIDATE
            | decision_models.ActionKind.CLOSE
            | decision_models.ActionKind.MERGE_PROPOSAL
            | decision_models.ActionKind.PAUSE
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.RECORD_AMENDMENT
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REBIND_ATTEMPT
            | decision_models.ActionKind.RESUME
            | decision_models.ActionKind.RETURN_FOR_CORRECTION
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVISE_ITEM
            | decision_models.ActionKind.START_PR_REVIEW
            | decision_models.ActionKind.REVIEW_PR_BRIEF
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.CLOSE_PR_REVIEW
        ):
            return (("ledger",),)
        case _ as unreachable:
            assert_never(unreachable)


class TransitionItemStatusUnavailable(
    msgspec.Struct, tag="unavailable", tag_field="status", frozen=True, forbid_unknown_fields=True
):
    item_id: NonEmptyText
    resource: NonEmptyText
    code: NonEmptyText
    message: NonEmptyText
    recovery: NonEmptyText


class LocalCleanupPlanView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    branch: NonEmptyText
    disposition: Literal["remove", "retain"]


class CommittedTransitionResult[StatusT: str, WarningT: WarningResult | None, ItemStatusT](
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    schema: Literal["pinboard-mcp-transition-result/v1"]
    status: StatusT
    action_id: ActionIdentity
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Annotated[
        tuple[Literal["immutable-artifact", "accepted-artifact-reference", "ledger"], ...],
        msgspec.Meta(min_length=1),
    ]
    continuation: NonEmptyText
    warning: WarningT
    item_status: ItemStatusT
    local_cleanup: LocalCleanupPlanView | msgspec.UnsetType

    def __post_init__(self) -> None:
        if self.changed_surfaces not in _committed_transition_surfaces(self.action_id.kind):
            raise ValueError("committed transition must pair a mutating action with its exact supported surfaces")
        if self.local_cleanup is not msgspec.UNSET and self.action_id.kind != decision_models.ActionKind.COMPLETE:
            raise ValueError("local cleanup requires a committed completion")


class TransitionCommitted(CommittedTransitionResult[Literal["committed"], None, query_models.ItemStatus], frozen=True):
    pass


class TransitionCommittedWithWarning(
    CommittedTransitionResult[Literal["committed-with-warning"], WarningResult, query_models.ItemStatus],
    frozen=True,
):
    """The transition committed and its generated views need the warning's repair."""


class TransitionCommittedStatusUnavailable(
    CommittedTransitionResult[Literal["committed-with-warning"], WarningResult, TransitionItemStatusUnavailable],
    frozen=True,
):
    pass


class TransitionRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-transition-result/v1"]
    status: Literal["rejected"]
    action_id: ActionIdentity
    code: DecisionFailureCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: RetryDisposition
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]
    continuation: NonEmptyText


class _TransitionFailedAfterPublication[CodeT, RetryT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-transition-result/v1"]
    status: Literal["failed-after-publication"]
    action_id: ActionIdentity
    code: CodeT
    message: NonEmptyText
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: RetryT
    changed_surfaces: ArtifactSurface
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=1)]
    mismatches: tuple[FailureMismatch, ...]
    continuation: NonEmptyText


class TransitionFailedAfterPublication(
    _TransitionFailedAfterPublication[NonEmptyText, Literal["do-not-retry"]], frozen=True
):
    pass


class TransitionBusyAfterPublication(
    _TransitionFailedAfterPublication[Literal["STORAGE_BUSY"], Literal["retry-same-input"]], frozen=True
):
    mismatches: Empty


class TransitionStorageBusy(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-transition-result/v1"]
    status: Literal["infrastructure-failure"]
    action_id: ActionIdentity
    code: Literal["STORAGE_BUSY"]
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: Empty
    continuation: NonEmptyText


class TransitionWriteUnconfirmed(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-transition-result/v1"]
    status: Literal["write-outcome-unconfirmed"]
    action_id: ActionIdentity
    code: NonEmptyText
    message: NonEmptyText
    state_changed: None
    effect: Literal["unconfirmed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Annotated[tuple[Literal["immutable-artifact"], ...], msgspec.Meta(max_length=1)]
    observed: tuple[FailureObservation, ...]
    mismatches: Empty
    continuation: NonEmptyText


class PreparationAuthorityConflict(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.PreparationLeaseStatus


class AttemptAuthorityConflict(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.AttemptLeaseStatus


class PreparationAuthorityStatusPresent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-preparation-authority-result/v1"]
    item_id: PathComponent
    status: Literal["present"]
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.PreparationLeaseStatus
    acquired_at: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    definition_revision: PositiveInt
    definition_digest: Sha256


class PreparationAuthorityStatusAbsent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-preparation-authority-result/v1"]
    item_id: PathComponent
    status: Literal["absent"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class _PreparationAuthorityCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-preparation-authority-result/v1"]
    item_id: PathComponent
    definition_revision: PositiveInt
    definition_digest: Sha256
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.PreparationLeaseStatus
    acquired_at: NonEmptyText
    status: StatusT
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    warning: WarningT


class PreparationAuthorityCommitted(_PreparationAuthorityCommitted[Literal["committed"], None], frozen=True):
    pass


class PreparationAuthorityCommittedWithWarning(
    _PreparationAuthorityCommitted[Literal["committed-with-warning"], WarningResult], frozen=True
):
    """The authority change committed and its generated views need the warning's repair."""


class PreparationAuthorityRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-preparation-authority-result/v1"]
    status: Literal["rejected"]
    item_id: PathComponent
    code: DecisionFailureCode
    message: NonEmptyText
    conflict: PreparationAuthorityConflict | None
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: RetryDisposition
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class AttemptAuthorityStatusPresent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-authority-result/v1"]
    attempt_id: PathComponent
    status: Literal["present"]
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.AttemptLeaseStatus
    acquired_at: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class AttemptAuthorityStatusAbsent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-authority-result/v1"]
    attempt_id: PathComponent
    status: Literal["absent"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class _AttemptAuthorityCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-authority-result/v1"]
    attempt_id: PathComponent
    item_id: PathComponent
    task_id: RuntimeIdentity
    host_id: RuntimeIdentity
    lease_id: RuntimeIdentity
    generation: PositiveInt
    expires_at: NonEmptyText
    authority_status: authority_models.AttemptLeaseStatus
    acquired_at: NonEmptyText
    status: StatusT
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    warning: WarningT


class AttemptAuthorityCommitted(_AttemptAuthorityCommitted[Literal["committed"], None], frozen=True):
    pass


class AttemptAuthorityCommittedWithWarning(
    _AttemptAuthorityCommitted[Literal["committed-with-warning"], WarningResult], frozen=True
):
    """The authority change committed and its generated views need the warning's repair."""


class AttemptAuthorityRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-attempt-authority-result/v1"]
    status: Literal["rejected"]
    attempt_id: PathComponent
    code: DecisionFailureCode
    message: NonEmptyText
    conflict: AttemptAuthorityConflict | None
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: RetryDisposition
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class ProposalCommitted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-proposal-result/v2"]
    status: Literal["committed"]
    proposal_id: proposal_models.ProposalIdentity
    position: PositiveInt
    item_state: Literal["ready"]
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    continuation: NonEmptyText
    warning: None


class ProposalCommittedWithWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-proposal-result/v2"]
    status: Literal["committed-with-warning"]
    proposal_id: proposal_models.ProposalIdentity
    position: PositiveInt
    item_state: Literal["ready"]
    committed_revision: PositiveInt
    history_id: PositiveInt
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    continuation: NonEmptyText
    warning: WarningResult


class ProposalRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-proposal-result/v2"]
    status: Literal["rejected"]
    code: diagnostic_codes.ProposalRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: Empty
    recovery: None


class ProposalDuplicate(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-proposal-result/v2"]
    status: Literal["rejected"]
    code: diagnostic_codes.ProposalDuplicateCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Empty
    observed: Empty
    mismatches: Empty
    recovery: NonEmptyText


class ArtifactReferenceResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: PositiveInt
    kind: Literal["brief"]
    key: work_brief_models.KebabId
    revision: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    size_bytes: PositiveInt
    accepted_revision: PositiveInt


class BriefCommitted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublicationSurfaces
    continuation: NonEmptyText
    warning: None


class BriefReferenceCommitted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ReferenceSurfaces
    continuation: NonEmptyText
    warning: None


class BriefArtifactCommitted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ArtifactSurface
    continuation: NonEmptyText
    warning: None


class BriefCommittedWithWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed-with-warning"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublicationSurfaces
    continuation: NonEmptyText
    warning: WarningResult


class BriefReferenceCommittedWithWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed-with-warning"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ReferenceSurfaces
    continuation: NonEmptyText
    warning: WarningResult


class BriefArtifactCommittedWithWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["committed-with-warning"]
    reference: ArtifactReferenceResult
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ArtifactSurface
    continuation: NonEmptyText
    warning: WarningResult


class BriefUnchanged(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["unchanged"]
    reference: ArtifactReferenceResult
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input"]
    changed_surfaces: Empty
    continuation: NonEmptyText
    warning: None


class BriefUnchangedWithWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["unchanged-with-warning"]
    reference: ArtifactReferenceResult
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input"]
    changed_surfaces: Empty
    continuation: NonEmptyText
    warning: WarningResult


class BriefRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.BriefRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty
    observed: Empty
    mismatches: Empty


class BriefArchitectureImpactObservation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: Literal["$.brief.checkpoint.architecture_impact.kind"]
    value: str


class BriefArchitectureImpactMismatch(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: Literal["$.brief.checkpoint.architecture_impact.kind"]
    expected: Literal["none | read-only | update-required"]
    observed: str


class CrossBoundaryStarterRequest(
    msgspec.Struct, tag="starter", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    boundary: Literal["cross-boundary"]


class BriefContractStarterEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: CrossBoundaryStarterRequest


class BriefContractStarterInvocation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Architecture-impact recovery reads the cross-boundary brief starter."""

    tool: Literal["pinboard_brief_contract"]
    arguments: BriefContractStarterEnvelope


class BriefArchitectureImpactRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.BriefArchitectureImpactRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: Empty
    observed: tuple[BriefArchitectureImpactObservation]
    mismatches: tuple[BriefArchitectureImpactMismatch]
    allowed_selections: tuple[Literal["none"], Literal["read-only"], Literal["update-required"]]
    recovery: BriefContractStarterInvocation


class _PublishedBriefRejection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["rejected"]
    code: diagnostic_codes.ActionUnavailableCode
    message: NonEmptyText
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ArtifactSurface
    observed: Annotated[tuple[FailureObservation, ...], msgspec.Meta(min_length=1)]
    mismatches: tuple[FailureMismatch, ...]


class BriefPublishedRejection(_PublishedBriefRejection, frozen=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]


class _PublishedBriefInfrastructureFailure[CodeT, RetryT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["failed-after-publication"]
    code: CodeT
    message: NonEmptyText
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: RetryT
    changed_surfaces: ArtifactSurface
    observed: Empty
    mismatches: Empty
    published_selector: NonEmptyText
    recovery: NonEmptyText


class BriefPublicationInfrastructureFailure(
    _PublishedBriefInfrastructureFailure[
        diagnostic_codes.PublicationInfrastructureFailureResultCode, Literal["do-not-retry"]
    ],
    frozen=True,
):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]


class BriefPublicationBusyAfterPublication(
    _PublishedBriefInfrastructureFailure[Literal["STORAGE_BUSY"], Literal["retry-same-input"]], frozen=True
):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]


class _InfrastructureUnchangedFailure(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["infrastructure-failure"]
    code: diagnostic_codes.PublicationInfrastructureUnchangedFailureResultCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input", "do-not-retry"]
    changed_surfaces: Empty
    observed: Empty
    mismatches: Empty
    published_selector: NonEmptyText
    recovery: NonEmptyText


class BriefPublicationInfrastructureUnchangedFailure(_InfrastructureUnchangedFailure, frozen=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]


class _ArtifactAcceptanceUnconfirmed(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["write-outcome-unconfirmed"]
    code: Literal["ARTIFACT_ACCEPTANCE_FAILED"]
    message: NonEmptyText
    state_changed: None
    effect: Literal["unconfirmed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: Annotated[tuple[Literal["immutable-artifact"], ...], msgspec.Meta(max_length=1)]
    observed: Empty
    mismatches: Empty
    published_selector: NonEmptyText
    recovery: NonEmptyText


class BriefPublicationAcceptanceUnconfirmed(_ArtifactAcceptanceUnconfirmed, frozen=True):
    schema: Literal["pinboard-mcp-brief-publication-result/v1"]


class DesignNoteAcceptanceUnconfirmed(_ArtifactAcceptanceUnconfirmed, frozen=True):
    schema: Literal["pinboard-design-note-result/v1"]


class CorrectedBriefPublicationTarget(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    tool: Literal["pinboard_brief_publish"]
    project_root: RootPath
    work_root: RootPath


class BriefReviewCorrection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    status_request: BriefReviewStatusRequest
    corrected_brief_publication: CorrectedBriefPublicationTarget
    negative_review_tool: Literal["pinboard_brief_review"]
    instruction: NonEmptyText


class _BriefDraftExport(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Draft export facts; each member below fixes the outcome its created disposition determines."""

    schema: Literal["pinboard-brief-draft-export-result/v1"]
    status: Literal["exported", "unchanged"]
    destination: RootPath
    created: bool
    draft_sha256: Sha256
    draft_byte_count: PositiveInt
    source_brief_artifact_ref_id: PositiveInt
    previous_artifact_revision: PositiveInt
    draft_artifact_revision: PositiveInt
    base_revision: work_brief_models.NonEmptyLine
    changed_authorities: tuple[work_brief_models.BriefDraftAuthorityChange, ...]
    state_changed: bool
    effect: Literal["committed", "unchanged"]
    retry: Literal["do-not-retry", "safe-to-repeat"]
    changed_surfaces: tuple[Literal["selected-output"], ...]


class BriefDraftExportSuccess(_BriefDraftExport, frozen=True):
    """The draft was written to its selected destination."""

    status: Literal["exported"]
    created: Literal[True]
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["selected-output"]]


class BriefDraftExportUnchanged(_BriefDraftExport, frozen=True):
    """The destination already held the identical draft bytes."""

    status: Literal["unchanged"]
    created: Literal[False]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class BriefDraftExportRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-brief-draft-export-result/v1"]
    status: Literal["rejected"]
    code: diagnostic_codes.BriefDraftExportRejectedCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "do-not-retry"]
    changed_surfaces: Empty


class BriefDraftExportPublishedFailure(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-brief-draft-export-result/v1"]
    status: Literal["committed-effect"]
    code: diagnostic_codes.BriefDraftExportPublishedFailureCode
    message: NonEmptyText
    destination: RootPath
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["selected-output"]]


class BriefReviewStatusResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]
    accepted_brief: ArtifactReferenceResult
    accepted_brief_sha256: Sha256
    checkpoint_sha256: Sha256
    reviewed_authority_set_sha256: Sha256
    item_id: work_brief_models.KebabId
    definition_revision: PositiveInt
    definition_digest: Sha256
    correction: BriefReviewCorrection
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class BriefReviewNoEvidence(BriefReviewStatusResult, frozen=True):
    status: Literal["no-needs-correction-evidence"]


class BriefReviewNeedsCorrection(BriefReviewStatusResult, frozen=True):
    status: Literal["needs-correction"]
    reference: ReviewEvidenceReference
    review: work_brief_models.WorkBriefReviewNeedsCorrection


class BriefReviewNoEvidenceWithDesignNote(BriefReviewNoEvidence, frozen=True):
    design_note: review_design_notes.ReviewDesignNoteContext


class BriefReviewNeedsCorrectionWithDesignNote(BriefReviewNeedsCorrection, frozen=True):
    design_note: review_design_notes.ReviewDesignNoteContext


class _BriefReviewCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]
    status: StatusT
    warning: WarningT
    reference: ReviewEvidenceReference
    correction: BriefReviewCorrection
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublishedSurfaces


class BriefReviewCommitted(_BriefReviewCommitted[Literal["committed"], None], frozen=True):
    pass


class BriefReviewCommittedWithWarning(
    _BriefReviewCommitted[Literal["committed-with-warning"], WarningResult], frozen=True
):
    """The review evidence committed and its generated views need the warning's repair."""


class BriefReviewUnchanged(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]
    status: Literal["unchanged"]
    warning: WarningResult | None
    reference: ReviewEvidenceReference
    correction: BriefReviewCorrection
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input"]
    changed_surfaces: Empty


class BriefReviewRejected(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]
    code: diagnostic_codes.BriefReviewRejectedCode
    retry: Literal["correct-input", "do-not-retry"]


class BriefReviewPublishedRejection(_PublishedBriefRejection, frozen=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]


class BriefReviewInfrastructureFailure(
    _PublishedBriefInfrastructureFailure[
        diagnostic_codes.PublicationInfrastructureFailureResultCode, Literal["do-not-retry"]
    ],
    frozen=True,
):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]


class BriefReviewBusyAfterPublication(
    _PublishedBriefInfrastructureFailure[Literal["STORAGE_BUSY"], Literal["retry-same-input"]], frozen=True
):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]


class BriefReviewInfrastructureUnchangedFailure(_InfrastructureUnchangedFailure, frozen=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]


class BriefReviewAcceptanceUnconfirmed(_ArtifactAcceptanceUnconfirmed, frozen=True):
    schema: Literal["pinboard-mcp-brief-review-result/v2"]


class PublishedJobReady(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A ready launch recipe; each concrete member fixes the outcome its publication surfaces determine."""

    status: Literal["ready"]
    prompt_reference: dispatch_models.PromptReferenceView
    native_launch: dispatch_models.NativeLaunchEnvelope
    launch_recovery: Annotated[
        dispatch_models.NativeInstruction,
        msgspec.Meta(
            description="Read before native launch or launch-response recovery; host activity is not observed by Pinboard."
        ),
    ]
    state_changed: bool
    effect: Literal["unchanged", "committed"]
    retry: Literal["safe-to-repeat", "do-not-retry"]
    changed_surfaces: tuple[JobPublicationSurface, ...]

    warning: WarningResult | None

    def __post_init__(self) -> None:
        surfaces = self.changed_surfaces
        reference = self.prompt_reference
        if reference.artifact_created and "immutable-artifact" not in surfaces:
            raise ValueError("A newly created prompt must expose its immutable artifact effect.")
        if reference.ledger_changed and ("accepted-artifact-reference" not in surfaces or "ledger" not in surfaces):
            raise ValueError("A newly accepted prompt must expose reference and ledger effects.")


class _DispatchReady(PublishedJobReady, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    attempt_id: PathComponent
    checkpoint_id: PathComponent


class DispatchReady(_DispatchReady, frozen=True):
    """Dispatch published or accepted its worker prompt."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: DispatchPublishedSurfaces


class DispatchReadyUnchanged(_DispatchReady, frozen=True):
    """The worker prompt was already accepted; dispatch changed nothing."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


class _ReplacementReadiness(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    status: Literal["replacement-ready"]
    attempt_id: PathComponent
    checkpoint_id: PathComponent
    candidate_revision: NonEmptyText
    proof_reference: ReviewEvidenceReference
    ready_review_reference: ReviewEvidenceReference
    next_step: NonEmptyText
    state_changed: bool
    effect: Literal["unchanged", "committed"]
    retry: Literal["safe-to-repeat", "do-not-retry"]
    changed_surfaces: tuple[JobPublicationSurface, ...]

    warning: WarningResult | None


class ReplacementReadinessReady(_ReplacementReadiness, frozen=True):
    """Readiness published or accepted its proof."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: DispatchPublishedSurfaces


class ReplacementReadinessUnchanged(_ReplacementReadiness, frozen=True):
    """The readiness proof was already accepted; nothing changed."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


class _ReviewJobReady(PublishedJobReady, frozen=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    candidate_recovery: CandidateRecoveryPresent
    owner_task_id: RuntimeIdentity
    brief_path: NonEmptyText
    brief_sha256: Sha256
    accepted_scope_revision: PositiveInt
    accepted_scope_digest: Sha256
    result_path: NonEmptyText
    result_sha256: Sha256
    prior_checkpoint_package: review_operations.PriorCheckpointPackageSelection
    review_round: review_operations.ReviewRound
    verification_packet: review_operations.ReviewVerificationPacket
    return_contract: NonEmptyText
    merge_readiness: query_models.UnreviewedMergeReadiness
    record_ready: ReviewInvocation[RecordReadyReviewStarter]

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.candidate_revision != self.candidate_recovery.candidate:
            raise ValueError("Review job and protected snapshot must identify the same candidate.")
        starter = self.record_ready.arguments.review
        if (
            starter.attempt_id,
            starter.candidate_revision,
            starter.candidate_snapshot_sha256,
            starter.accepted_brief_sha256,
            starter.result_sha256,
            starter.reviewer_prompt_sha256,
        ) != (
            self.attempt_id,
            self.candidate_revision,
            self.candidate_recovery.sha256,
            self.brief_sha256,
            self.result_sha256,
            self.prompt_reference.sha256,
        ):
            raise ValueError("Ready-record starter must retain the commissioned subject bindings.")


class ReviewJobReady(_ReviewJobReady, frozen=True):
    """The review job published or accepted its reviewer prompt."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublishedSurfaces


class ReviewJobReadyUnchanged(_ReviewJobReady, frozen=True):
    """The reviewer prompt was already accepted; the review job changed nothing."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


class _CandidateReviewRecorded(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    status: Literal["recorded"]
    attempt_id: PathComponent
    candidate_revision: NonEmptyText
    candidate_review: CandidateReviewPresent
    merge_readiness: query_models.ReadyReviewedMergeReadiness
    state_changed: bool
    effect: Literal["unchanged", "committed"]
    retry: Literal["safe-to-repeat", "do-not-retry"]
    changed_surfaces: tuple[JobPublicationSurface, ...]
    warning: WarningResult | None
    """The ordinary view warning when the committed record left generated views needing repair."""


class CandidateReviewRecorded(_CandidateReviewRecorded, frozen=True):
    """The ready review was accepted, and its artifact published when it was new."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: ReviewRecordSurfaces


class CandidateReviewRecordedUnchanged(_CandidateReviewRecorded, frozen=True):
    """The identical ready review was already recorded; only a committed record refreshes views."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


class DispatchInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    code: diagnostic_codes.DispatchInvalidCode


class ReviewJobInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    code: diagnostic_codes.ReviewJobInvalidCode


class JobRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["rejected"]
    attempt_id: PathComponent
    code: NonEmptyText
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: RetryDisposition
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class DispatchRejected(JobRejected, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    code: DispatchRejectedCode


class ReviewJobRejected(JobRejected, frozen=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    code: DecisionFailureCode


class JobInfrastructureFailure(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["infrastructure-failure"]
    attempt_id: PathComponent
    code: diagnostic_codes.PublicationInfrastructureUnchangedFailureResultCode
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["retry-same-input", "do-not-retry"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class DispatchInfrastructureFailure(JobInfrastructureFailure, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]


class ReviewJobInfrastructureFailure(JobInfrastructureFailure, frozen=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]


class _JobFailedAfterPublication[CodeT, RetryT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["failed-after-publication"]
    attempt_id: PathComponent
    code: CodeT
    message: NonEmptyText
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: RetryT
    changed_surfaces: PublishedSurfaces
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class DispatchFailedAfterPublication(
    _JobFailedAfterPublication[DispatchPublishedFailureCode, Literal["do-not-retry"]], frozen=True
):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    changed_surfaces: DispatchPublishedSurfaces


class DispatchBusyAfterPublication(
    _JobFailedAfterPublication[Literal["STORAGE_BUSY"], Literal["retry-same-input"]], frozen=True
):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    changed_surfaces: DispatchPublishedSurfaces


class ReviewJobFailedAfterPublication(
    _JobFailedAfterPublication[ReviewJobPublishedFailureCode, Literal["do-not-retry"]], frozen=True
):
    schema: Literal["pinboard-mcp-review-job-result/v3"]


class ReviewJobBusyAfterPublication(
    _JobFailedAfterPublication[Literal["STORAGE_BUSY"], Literal["retry-same-input"]], frozen=True
):
    schema: Literal["pinboard-mcp-review-job-result/v3"]


class _JobWriteUnconfirmed(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["write-outcome-unconfirmed"]
    attempt_id: PathComponent
    code: NonEmptyText
    message: NonEmptyText
    state_changed: None
    effect: Literal["unconfirmed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[JobPublicationSurface, ...]
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


class DispatchWriteUnconfirmed(_JobWriteUnconfirmed, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    code: Literal["ARTIFACT_ACCEPTANCE_FAILED"]
    changed_surfaces: Annotated[
        tuple[JobPublicationSurface, ...],
        msgspec.Meta(
            extra_json_schema={"enum": [[], *_PUBLISHED_SURFACE_SETS, ["ledger"], ["immutable-artifact", "ledger"]]}
        ),
    ]


class DispatchBindingWriteUnconfirmed(_JobWriteUnconfirmed, frozen=True):
    schema: Literal["pinboard-mcp-dispatch-result/v1"]
    code: Literal["DISPATCH_BINDING_FAILED"]
    changed_surfaces: Annotated[
        tuple[JobPublicationSurface, ...], msgspec.Meta(extra_json_schema={"enum": [[], *_PUBLISHED_SURFACE_SETS[1:]]})
    ]


class ReviewJobWriteUnconfirmed(_JobWriteUnconfirmed, frozen=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    code: Literal["ARTIFACT_ACCEPTANCE_FAILED"]
    changed_surfaces: Annotated[tuple[Literal["immutable-artifact"], ...], msgspec.Meta(max_length=1)]


type DispatchResult = (
    DispatchReady
    | DispatchReadyUnchanged
    | ReplacementReadinessReady
    | ReplacementReadinessUnchanged
    | DispatchInvalid
    | DispatchRejected
    | DispatchInfrastructureFailure
    | DispatchFailedAfterPublication
    | DispatchBusyAfterPublication
    | DispatchWriteUnconfirmed
    | DispatchBindingWriteUnconfirmed
)


class LandingDifferenceObserved(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    status: Literal["landing-difference-observed"]
    subject: work_brief_models.LandingDifferenceSubject
    target_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload
    equivalent: bool
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


class _LandingDifferenceCommissioned(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    status: Literal["landing-difference-commissioned"]
    subject: work_brief_models.LandingDifferenceSubject
    target_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload
    prompt_reference: dispatch_models.PromptReferenceView
    native_launch: dispatch_models.NativeLaunchEnvelope
    state_changed: bool
    effect: Literal["committed", "unchanged"]
    retry: Literal["do-not-retry", "safe-to-repeat"]
    changed_surfaces: tuple[JobPublicationSurface, ...]
    warning: WarningResult | None


class LandingDifferenceCommissioned(_LandingDifferenceCommissioned, frozen=True):
    """The landing reviewer prompt was published or accepted."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublishedSurfaces


class LandingDifferenceCommissionedUnchanged(_LandingDifferenceCommissioned, frozen=True):
    """The landing reviewer prompt was already accepted; nothing changed."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


class _LandingDifferenceRecorded(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-review-job-result/v3"]
    status: Literal["landing-difference-recorded"]
    artifact_ref_id: PositiveInt
    selector: NonEmptyText
    sha256: Sha256
    subject: work_brief_models.LandingDifferenceSubject
    target_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload
    state_changed: bool
    effect: Literal["committed", "unchanged"]
    retry: Literal["do-not-retry", "safe-to-repeat"]
    changed_surfaces: tuple[JobPublicationSurface, ...]
    warning: WarningResult | None


class LandingDifferenceRecorded(_LandingDifferenceRecorded, frozen=True):
    """The landing review was published or accepted."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: PublishedSurfaces


class LandingDifferenceRecordedUnchanged(_LandingDifferenceRecorded, frozen=True):
    """The identical landing review was already recorded; nothing changed."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty
    warning: None


type ReviewJobResult = (
    ReviewJobReady
    | ReviewJobReadyUnchanged
    | CandidateReviewRecorded
    | CandidateReviewRecordedUnchanged
    | LandingDifferenceObserved
    | LandingDifferenceCommissioned
    | LandingDifferenceCommissionedUnchanged
    | LandingDifferenceRecorded
    | LandingDifferenceRecordedUnchanged
    | ReviewJobInvalid
    | ReviewJobRejected
    | ReviewJobInfrastructureFailure
    | ReviewJobWriteUnconfirmed
    | ReviewJobFailedAfterPublication
    | ReviewJobBusyAfterPublication
)


class _CandidateRestore(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-candidate-restore-result/v1"]
    status: Literal["restored"]
    attempt_id: PathComponent
    candidate: NonEmptyText
    source_checkout: RootPath
    state_changed: bool
    effect: Literal["unchanged", "committed"]
    retry: Literal["safe-to-repeat", "do-not-retry"]
    changed_surfaces: Annotated[tuple[Literal["source-checkout"], ...], msgspec.Meta(max_length=1)]


class CandidateRestoreReady(_CandidateRestore, frozen=True):
    """Restoration changed the source checkout to the protected candidate."""

    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["source-checkout"]]


class CandidateRestoreUnchanged(_CandidateRestore, frozen=True):
    """The source checkout already held the protected candidate."""

    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class CandidateRestoreInvalid(_InvalidReadRequest, frozen=True):
    schema: Literal["pinboard-mcp-candidate-restore-result/v1"]
    code: diagnostic_codes.CandidateRestoreInvalidCode


class CandidateRestoreRejected(JobRejected, frozen=True):
    schema: Literal["pinboard-mcp-candidate-restore-result/v1"]
    code: DecisionFailureCode


class CandidateRestoreFailed(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-candidate-restore-result/v1"]
    status: Literal["failed-after-mutation"]
    attempt_id: PathComponent
    code: DecisionFailureCode
    message: NonEmptyText
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: tuple[Literal["source-checkout"]]
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


type CandidateRestoreResult = (
    CandidateRestoreReady
    | CandidateRestoreUnchanged
    | CandidateRestoreInvalid
    | CandidateRestoreRejected
    | CandidateRestoreFailed
)


class CandidateSubmittable(
    msgspec.Struct, tag="submittable", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """The observed working-tree identity sits on the accepted base and can be submitted for review."""


class CandidateCommitRequired(
    msgspec.Struct, tag="commit-required", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """HEAD differs from the accepted base: submit a clean HEAD commit instead of this identity."""

    head_revision: Annotated[str, msgspec.Meta(pattern=r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z")]
    next_step: CommitStep
    message: NonEmptyText


type CandidateSubmission = CandidateSubmittable | CandidateCommitRequired


class CandidateObserved(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-mcp-candidate-observation-result/v2"]
    status: Literal["observed"]
    attempt_id: PathComponent
    candidate: Annotated[str, msgspec.Meta(pattern=r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z")]
    source_checkout: RootPath
    branch: NonEmptyText
    accepted_base_revision: NonEmptyText
    preimage_revision: NonEmptyText
    diff_sha256: Sha256
    diff_size_bytes: NonNegativeInt
    omitted_untracked_paths: tuple[NonEmptyText, ...]
    submission: CandidateSubmission
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class CandidateObservationRejected(_UnchangedReadRejection, frozen=True):
    schema: Literal["pinboard-mcp-candidate-observation-result/v2"]
    code: diagnostic_codes.CandidateObservationRejectedCode
    retry: Literal["correct-input"]
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]


type CandidateObservationResult = CandidateObserved | CandidateObservationRejected

type ItemDefinitionResult = query_models.ItemDefinition | query_models.ItemDefinitionHistory | ItemDefinitionRejected
type BriefReviewResult = (
    BriefReviewNoEvidence
    | BriefReviewNeedsCorrection
    | BriefReviewNoEvidenceWithDesignNote
    | BriefReviewNeedsCorrectionWithDesignNote
    | BriefReviewCommitted
    | BriefReviewCommittedWithWarning
    | BriefReviewUnchanged
    | BriefReviewRejected
    | BriefReviewPublishedRejection
    | BriefReviewInfrastructureFailure
    | BriefReviewBusyAfterPublication
    | BriefReviewInfrastructureUnchangedFailure
    | BriefReviewAcceptanceUnconfirmed
)


type ItemStatusResult = (
    query_models.ItemStatus
    | query_models.BranchOwners
    | query_models.ItemIntegration
    | ItemStatusInvalid
    | ItemStatusUnavailable
    | ItemStatusInconsistent
    | BranchOwnerNotFound
    | ItemStatusReceiptDamaged
    | IntegrationTargetUnresolved
    | IntegrationCandidateUnavailable
    | IntegrationCandidateEvidenceInvalid
    | ItemStatusGitUnavailable
)
type OverviewResult = query_models.DiscoveryPage | OverviewRejected
type ParallelPreviewResult = ParallelPreviewSuccess | ParallelPreviewRejected
type ActionsResult = (
    ActionsSuccess
    | SubjectActionsSuccess
    | CompletionActionsSuccess
    | CloseActionsSuccess
    | ActionsInvalid
    | ActionUnavailable
    | ActionEvidenceDamaged
    | ActionCoverageUnavailable
    | ActionRouteClassificationRequired
    | AttemptLeaseRequired
)
type AttemptInspectionResult = (
    TerminalAttemptInspectionSuccess
    | NonterminalAttemptInspectionSuccess
    | AttemptInspectInvalid
    | AttemptNotFound
    | AttemptBriefInvalid
    | AttemptReceiptDamaged
    | AttemptActionUnavailable
)
type ArtifactVerificationResult = (
    ArtifactVerified | ArtifactVerificationInvalid | ArtifactReferenceMismatch | ArtifactBytesInvalid
)
type BriefLookupResult = ArtifactVerified | BriefLookupInvalid | BriefNotFound | ArtifactBytesInvalid
type ProposalResult = ProposalCommitted | ProposalCommittedWithWarning | ProposalRejected | ProposalDuplicate

type BriefPublicationResult = (
    BriefCommitted
    | BriefReferenceCommitted
    | BriefArtifactCommitted
    | BriefCommittedWithWarning
    | BriefReferenceCommittedWithWarning
    | BriefArtifactCommittedWithWarning
    | BriefUnchanged
    | BriefUnchangedWithWarning
    | BriefArchitectureImpactRejected
    | BriefRejected
    | BriefPublishedRejection
    | BriefPublicationInfrastructureFailure
    | BriefPublicationBusyAfterPublication
    | BriefPublicationInfrastructureUnchangedFailure
    | BriefPublicationAcceptanceUnconfirmed
)

type PreparationAuthorityResult = (
    PreparationAuthorityStatusPresent
    | PreparationAuthorityStatusAbsent
    | PreparationAuthorityCommitted
    | PreparationAuthorityCommittedWithWarning
    | PreparationAuthorityRejected
)

type AttemptAuthorityResult = (
    AttemptAuthorityStatusPresent
    | AttemptAuthorityStatusAbsent
    | AttemptAuthorityCommitted
    | AttemptAuthorityCommittedWithWarning
    | AttemptAuthorityRejected
)

type TransitionResult = (
    TransitionCommitted
    | TransitionCommittedWithWarning
    | TransitionCommittedStatusUnavailable
    | TransitionRejected
    | TransitionFailedAfterPublication
    | TransitionBusyAfterPublication
    | TransitionStorageBusy
    | TransitionWriteUnconfirmed
)

type EvidenceReadResult = EvidenceReadPage | EvidenceReadRejected
type FixtureReviewResult = FixtureReviewPage | FixtureReviewRejected


class CancellationPreviewRequest(
    msgspec.Struct, tag="preview", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: action_models.Identity


class CancellationConfirmRequest(
    msgspec.Struct, tag="confirm", tag_field="operation", frozen=True, forbid_unknown_fields=True
):
    project_root: RootPath
    work_root: RootPath
    item_id: action_models.Identity
    binding: cancellation_models.CancellationBinding
    human_confirmation: RecordText
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity

    def __post_init__(self) -> None:
        if not self.human_confirmation.strip():
            raise ValueError("human_confirmation must contain the human's own explicit confirmation")


class CancellationEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: CancellationPreviewRequest | CancellationConfirmRequest


class CancellationPreviewResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cancellation-preview-result/v1"]
    status: Literal["ok"]
    preview: cancellation_models.CancellationPreview
    binding: cancellation_models.CancellationBinding
    continuation: str
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: Empty


class CancellationRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cancellation-result/v1"]
    status: Literal["rejected"]
    code: Literal["TRANSITION_INPUT_INVALID", "ACTION_NOT_AVAILABLE"]
    message: str
    recovery: str
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "refresh-action"]
    changed_surfaces: Empty


class _CancellationCommitted[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cancellation-result/v1"]
    status: StatusT
    item_id: str
    outcome: Literal["dropped"]
    committed_revision: int
    history_id: int
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: LedgerSurface
    warning: WarningT


class CancellationCommitted(_CancellationCommitted[Literal["committed"], None], frozen=True):
    pass


class CancellationCommittedWithWarning(
    _CancellationCommitted[Literal["committed-with-warning"], WarningResult], frozen=True
):
    """The cancellation committed and its generated views need the warning's repair."""


type CancellationResult = (
    CancellationPreviewResult | CancellationRejected | CancellationCommitted | CancellationCommittedWithWarning
)


class ObligationCoveragePairRequest(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="pair", tag_field="operation"
):
    project_root: RootPath
    work_root: RootPath
    source_item: Identity
    replacement_item: Identity


class ObligationCoveragePlannedRequest(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="planned-replacement", tag_field="operation"
):
    project_root: RootPath
    work_root: RootPath
    item_id: Identity


class ObligationCoverageEnvelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: ObligationCoveragePairRequest | ObligationCoveragePlannedRequest


class ObligationCoverageSuccess(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-obligation-coverage-result/v1"]
    status: Literal["ok"]
    coverage: obligation_coverage.CoverageReport
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


class ObligationCoverageRejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-obligation-coverage-result/v1"]
    status: Literal["rejected"]
    code: DecisionFailureCode
    message: str
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input"]
    changed_surfaces: tuple[()]


type ObligationCoverageResult = ObligationCoverageSuccess | ObligationCoverageRejected
type BriefContractResult = WorkBriefContractResult | WorkBriefStarterContractResult | BriefContractRejected
type BriefSourcesResult = brief_source_models.BriefSourcePlanView | BriefSourceBatchResult | BriefSourcesRejected
type BriefSourcePlanOutputMcpResult = (
    BriefSourcePlanOutputResult | BriefSourcePlanOutputUnchanged | BriefSourcesRejected | BriefSourcesPublishedFailure
)
type BriefDraftExportResult = (
    BriefDraftExportSuccess | BriefDraftExportUnchanged | BriefDraftExportRejected | BriefDraftExportPublishedFailure
)
