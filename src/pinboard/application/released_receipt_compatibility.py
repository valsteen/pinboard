"""Read released proposal and history values no longer produced by current actions.

Historical proposal, defer, reopen and completion inputs support validation, views and export of existing
SQLite receipts. Remove a decoder when supported ledgers no longer use its input.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Annotated, Literal

import msgspec

from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import WorkItemId


class HistoricalActionKind(Enum):
    ACCEPT_PROPOSAL = "accept-proposal"
    MARK_READY = "mark-ready"
    RETURN_PROPOSAL = "return-proposal"
    DEFER = "defer"
    REOPEN = "reopen"


def decode_released_action_kind(value: str) -> decision_models.ActionKind | HistoricalActionKind:
    try:
        return decision_models.ActionKind(value)
    except ValueError:
        return HistoricalActionKind(value)


@dataclass(frozen=True, slots=True)
class HistoricalAcceptedProposalDisposition:
    target: WorkItemId
    disposed_at: datetime
    kind: work_models.ProposalDispositionKind = field(init=False, default=work_models.ProposalDispositionKind.ACCEPTED)


@dataclass(frozen=True, slots=True)
class HistoricalReturnedProposalDisposition:
    reason: str
    disposed_at: datetime
    kind: work_models.ProposalDispositionKind = field(init=False, default=work_models.ProposalDispositionKind.RETURNED)


type StoredProposalDisposition = (
    work_models.ProposalDisposition | HistoricalAcceptedProposalDisposition | HistoricalReturnedProposalDisposition
)


type _PositiveInt = Annotated[int, msgspec.Meta(ge=1)]
type _Sha256 = Annotated[str, msgspec.Meta(pattern=r"\A[0-9a-f]{64}\z")]
type _NonEmptyLine = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A\S(?:[^\n]*\S)?\z")]


class HistoricalCoveredCompletionPackageInputPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of covered-completion package input decoupled from live action models."""

    history_id: _PositiveInt
    package_sha256: _Sha256
    disposition: Literal["reused", "revalidated"]
    evidence: _NonEmptyLine


class HistoricalCoveredCompletionInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Exact original covered completion facts read from SQLite receipts."""

    schema: Literal["pinboard-covered-completion/v1"]
    candidate: _NonEmptyLine
    evidence: _NonEmptyLine
    reviewer_task_id: _NonEmptyLine
    result_sha256: _Sha256
    review_sha256: _Sha256
    packages: Annotated[tuple[HistoricalCoveredCompletionPackageInputPayload, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.packages)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("packages must be unique and strictly ascending by history_id")


class HistoricalReviewedCompletionInputV2(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Originally recorded reviewer attribution and package facts for v2 SQLite receipts."""

    schema: Literal["pinboard-reviewed-completion/v2"]
    candidate: _NonEmptyLine
    evidence: _NonEmptyLine
    reviewer_task_id: _NonEmptyLine
    result_sha256: _Sha256
    review_sha256: _Sha256
    packages: tuple[HistoricalCoveredCompletionPackageInputPayload, ...]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.packages)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("packages must be unique and strictly ascending by history_id")
