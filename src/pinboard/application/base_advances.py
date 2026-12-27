"""Accepted base identities and the versioned evidence for an attempt rebind."""

from dataclasses import dataclass
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import ArtifactRefId, HistoryId

REBIND_RECEIPT_SCHEMA = "pinboard-rebind-attempt/v1"
EARLY_REBIND_RECEIPT_SCHEMA = "pinboard-rebind-attempt/v2"
REFRESH_RECEIPT_SCHEMA = "pinboard-refresh-base/v1"
type BaseRevision = Annotated[str, msgspec.Meta(min_length=1)]


class BaseAdvance(msgspec.Struct, tag="base-advance", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    source: Literal["refresh-base", "rebind-attempt", "merge-delta"]
    previous_base_revision: BaseRevision
    accepted_base_revision: BaseRevision


class HistoricalBaseReconciliation(
    msgspec.Struct, tag="historical-base-reconciliation", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """A committed historical action whose receipt does not identify the base pair."""

    source: Literal["refresh-base", "rebind-attempt"]
    history_id: HistoryId


type ReviewBaseContext = BaseAdvance | HistoricalBaseReconciliation


class RebindReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Keep the brief spellings and any independently established commit identities."""

    schema: Literal["pinboard-rebind-attempt/v1"]
    brief_artifact_ref_id: Annotated[ArtifactRefId, msgspec.Meta(ge=1)]
    previous_base_revision: BaseRevision
    accepted_base_revision: BaseRevision
    commit_ids: work_models.BaseCommitIds | None


class EarlyRebindReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Continue an early landing while keeping the original review base and exact follow-up preimage."""

    schema: Literal["pinboard-rebind-attempt/v2"]
    brief_artifact_ref_id: Annotated[ArtifactRefId, msgspec.Meta(ge=1)]
    branch: BaseRevision
    accepted_base_revision: BaseRevision
    early_continuation: work_models.ObservedEarlyContinuation


@dataclass(frozen=True, slots=True)
class SameRebindBase:
    commit_id: work_models.GitCommitId


@dataclass(frozen=True, slots=True)
class UncertainRebindBase:
    """The receipt does not establish a commit pair."""


type RebindBaseEvidence = BaseAdvance | SameRebindBase | UncertainRebindBase


class RefreshBaseReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-refresh-base/v1"]
    candidate: Annotated[str, msgspec.Meta(min_length=1)]
    snapshot_artifact_ref_id: Annotated[ArtifactRefId, msgspec.Meta(ge=1)]
    snapshot_schema: Annotated[str, msgspec.Meta(min_length=1)]
    previous_base_revision: BaseRevision
    accepted_base_revision: BaseRevision


def encode_rebind_receipt(change: decision_models.RebindAttemptChange) -> tuple[str, work_models.CanonicalJson]:
    if change.early_continuation is not None:
        early = EarlyRebindReceipt(
            EARLY_REBIND_RECEIPT_SCHEMA,
            change.brief_artifact_ref_id,
            change.branch,
            change.base_revision,
            change.early_continuation,
        )
        return early.schema, work_models.CanonicalJson(msgspec.json.encode(early, order="sorted"))
    commits = change.base_commits
    receipt = RebindReceipt(
        REBIND_RECEIPT_SCHEMA,
        change.brief_artifact_ref_id,
        change.prior_base_revision,
        change.base_revision,
        None if commits is None else work_models.BaseCommitIds(commits.previous_commit_id, commits.accepted_commit_id),
    )
    return receipt.schema, work_models.CanonicalJson(msgspec.json.encode(receipt, order="sorted"))


def decode_rebind_receipt(payload: work_models.CanonicalJson) -> RebindReceipt:
    """Decode canonical current receipt bytes at the stored-JSON boundary."""
    receipt = msgspec.json.decode(bytes(payload), type=RebindReceipt, strict=True)
    if msgspec.json.encode(receipt, order="sorted") != bytes(payload):
        raise msgspec.ValidationError("The rebind receipt is not canonical.")
    commits = receipt.commit_ids
    if commits is not None and commits.previous is not None and len(commits.previous) != len(commits.accepted):
        raise msgspec.ValidationError("The rebind receipt's full commit IDs have different widths.")
    return receipt


def early_commission_marker(binding: work_models.ObservedEarlyContinuation) -> bytes:
    """Bind the reviewer prompt's scope to the verified early patch and follow-up comparison."""
    landing = binding.landing
    return (
        f"Early landing {landing.pre_landing_revision}..{landing.landed_revision}, "
        f"binary patch SHA-256 {binding.diff_sha256}, follow-up preimage {landing.followup_preimage}.\n"
    ).encode()


def decode_early_rebind_receipt(payload: work_models.CanonicalJson) -> EarlyRebindReceipt:
    """Decode the versioned early landing proof and its unchanged trusted base."""
    receipt = msgspec.json.decode(bytes(payload), type=EarlyRebindReceipt, strict=True)
    full_base = full_base_commit(receipt.accepted_base_revision)
    if full_base is not None and full_base != receipt.early_continuation.trusted_base_commit:
        raise msgspec.ValidationError("The early continuation identifies a different trusted base commit.")
    if msgspec.json.encode(receipt, order="sorted") != bytes(payload):
        raise msgspec.ValidationError("The early continuation receipt is not canonical.")
    return receipt


def decode_refresh_receipt(payload: work_models.CanonicalJson) -> RefreshBaseReceipt:
    """Decode canonical current receipt bytes at the stored-JSON boundary."""
    receipt = msgspec.json.decode(bytes(payload), type=RefreshBaseReceipt, strict=True)
    if msgspec.json.encode(receipt, order="sorted") != bytes(payload):
        raise msgspec.ValidationError("The base refresh receipt is not canonical.")
    if receipt.previous_base_revision == receipt.accepted_base_revision:
        raise msgspec.ValidationError("The base refresh receipt does not advance the base.")
    return receipt


def committed_base_evidence(
    input_schema: str, payload: work_models.CanonicalJson, history_id: HistoryId
) -> ReviewBaseContext | None:
    """Project verified movement or the need for a conservative audit after a rebind."""
    if input_schema == REFRESH_RECEIPT_SCHEMA:
        refresh = decode_refresh_receipt(payload)
        return refresh_base_advance(refresh)
    if input_schema == REBIND_RECEIPT_SCHEMA:
        match classify_rebind_base(decode_rebind_receipt(payload)):
            case BaseAdvance() as advance:
                return advance
            case SameRebindBase():
                return None
            case UncertainRebindBase():
                return HistoricalBaseReconciliation("rebind-attempt", history_id)
            case _ as unreachable:
                assert_never(unreachable)
    return None


def classify_rebind_base(rebind: RebindReceipt) -> RebindBaseEvidence:
    """Distinguish movement, a proven same commit, and incomplete identity evidence."""
    commits = rebind.commit_ids
    if commits is None or commits.previous is None:
        return UncertainRebindBase()
    if commits.previous == commits.accepted:
        return SameRebindBase(commits.accepted)
    return BaseAdvance("rebind-attempt", commits.previous, commits.accepted)


def full_base_commit(spelling: str) -> work_models.GitCommitId | None:
    """A full Git object ID is fixed even in a checkout that lacks its object."""
    try:
        commit: work_models.GitCommitId = msgspec.convert(spelling.lower(), type=work_models.GitCommitId)
        return commit
    except msgspec.ValidationError:
        return None


def refresh_base_advance(refresh: RefreshBaseReceipt) -> BaseAdvance | None:
    previous = full_base_commit(refresh.previous_base_revision)
    accepted = full_base_commit(refresh.accepted_base_revision)
    if previous is None or accepted is None or len(previous) != len(accepted) or previous == accepted:
        return None
    return BaseAdvance("refresh-base", previous, accepted)
