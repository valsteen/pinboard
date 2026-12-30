"""Decode released v1 structured pauses without adding provenance to their evidence.

Keep this decoder while supported ledgers can contain v1 pause receipts.
"""

from typing import Annotated, Literal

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
