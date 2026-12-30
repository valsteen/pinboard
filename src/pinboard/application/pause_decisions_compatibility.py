"""Freeze the original v1 receipt and the v2 stop vocabulary for supported ledgers."""

from enum import Enum
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.domain.history import RecordText

SCHEMA = "pinboard-pause-decisions/v1"

type Identity = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]


class PauseDecision(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision_id: Identity
    question: RecordText
    options: Annotated[tuple[RecordText, ...], msgspec.Meta(min_length=1)]
    recommendation: RecordText
    unblocks: RecordText
    deferral_cost: RecordText

    def __post_init__(self) -> None:
        if len(set(self.options)) != len(self.options):
            raise ValueError(f"Decision '{self.decision_id}' options must be unique.")
        if self.recommendation not in self.options:
            raise ValueError(f"Decision '{self.decision_id}' recommendation must name one option.")


class PauseDecisionsInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-pause-decisions/v1"]
    reason: RecordText
    decisions: Annotated[tuple[PauseDecision, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        identities = tuple(decision.decision_id for decision in self.decisions)
        if len(set(identities)) != len(identities):
            raise ValueError("Pause decision IDs must be unique.")


class PauseStopKind(Enum):
    """The released v2 stop vocabulary, independent of the current domain enum."""

    PRODUCT_TRADEOFF = "product-tradeoff"
    BRIEF_OR_CONTRACT_AMENDMENT = "brief-or-contract-amendment"
    SCOPE_EXPANSION = "scope-expansion"
    EXTERNAL_CEILING = "external-ceiling"

    def minimum_provenance(self) -> tuple[int, int]:
        """Return the released minimum numbers of authority locators and options."""
        match self:
            case PauseStopKind.PRODUCT_TRADEOFF:
                return 2, 2
            case PauseStopKind.BRIEF_OR_CONTRACT_AMENDMENT | PauseStopKind.SCOPE_EXPANSION:
                return 2, 1
            case PauseStopKind.EXTERNAL_CEILING:
                return 1, 1
            case _ as unreachable:
                assert_never(unreachable)
