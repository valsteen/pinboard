"""Strict native consolidation leaves and their correlated presentation contracts."""

from typing import Literal

import msgspec

from pinboard.application import consolidation_models as models
from pinboard.domain.errors import DecisionFailureCode
from pinboard.domain.history import RecordText
from pinboard.domain.identifiers import RuntimeIdentity
from pinboard.mcp import contracts


class PreviewRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="preview", tag_field="operation"):
    project_root: contracts.RootPath
    work_root: contracts.RootPath
    selection: models.Selection
    actor_task_id: RuntimeIdentity


class ConfirmRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="confirm", tag_field="operation"):
    project_root: contracts.RootPath
    work_root: contracts.RootPath
    selection: models.Selection
    binding: models.Binding
    human_confirmation: RecordText
    actor_task_id: RuntimeIdentity
    actor_host_id: RuntimeIdentity

    def __post_init__(self) -> None:
        if not self.human_confirmation.strip():
            raise ValueError("human_confirmation must contain the human's separate explicit confirmation")


class Envelope(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    request: PreviewRequest | ConfirmRequest


class PreviewResult(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-consolidation-preview-result/v3"]
    status: Literal["ok"]
    preview: models.Preview
    binding: models.Binding
    continuation: str
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: contracts.Empty


class Rejected(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-consolidation-result/v2"]
    status: Literal["rejected"]
    code: DecisionFailureCode
    message: str
    recovery: str
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "refresh-action"]
    changed_surfaces: contracts.Empty


class _Committed[StatusT, WarningT](msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-consolidation-result/v2"]
    status: StatusT
    campaign_id: str
    superseded_sources: tuple[str, ...]
    committed_revision: int
    history_id: int
    state_changed: Literal[True]
    effect: Literal["committed"]
    retry: Literal["do-not-retry"]
    changed_surfaces: contracts.LedgerSurface
    warning: WarningT


class Committed(_Committed[Literal["committed"], None], frozen=True):
    pass


class CommittedWithWarning(_Committed[Literal["committed-with-warning"], contracts.WarningResult], frozen=True):
    """The consolidation committed and its generated views need the warning's repair."""


type Result = PreviewResult | Rejected | Committed | CommittedWithWarning
