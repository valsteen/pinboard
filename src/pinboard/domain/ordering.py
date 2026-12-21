"""Decide a complete replacement or relative placement in the current live order."""

from dataclasses import dataclass
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import WorkItemId

type OrderWorkItemId = Annotated[WorkItemId, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]


class OrderRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-live-order/v1"]
    expected_order: tuple[OrderWorkItemId, ...]
    requested_order: tuple[OrderWorkItemId, ...]

    def __post_init__(self) -> None:
        for values in (self.expected_order, self.requested_order):
            if len(set(values)) != len(values):
                raise ValueError("Order entries must be unique.")


@dataclass(frozen=True, slots=True)
class ReplaceOrder:
    expected: tuple[WorkItemId, ...]
    requested: tuple[WorkItemId, ...]


@dataclass(frozen=True, slots=True)
class OrderChange:
    before: tuple[WorkItemId, ...]
    after: tuple[WorkItemId, ...]

    @property
    def changed_positions(self) -> tuple[tuple[int, WorkItemId], ...]:
        return tuple(
            (position, item)
            for position, (before, item) in enumerate(zip(self.before, self.after, strict=True), 1)
            if before != item
        )


# A live order that changed since the caller read it is unavailable; a malformed permutation is invalid input.
type OrderDecisionCode = Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID]


def decide_order(
    current: tuple[WorkItemId, ...], expected: tuple[WorkItemId, ...], requested: tuple[WorkItemId, ...]
) -> DecisionResult[OrderChange, OrderDecisionCode]:
    if current != expected:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "The expected live order is stale; read the current overview before requesting another order.",
            None,
        )
    if len(requested) != len(current) or set(requested) != set(current):
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "The requested order must contain every current live item exactly once.",
            None,
        )
    return OrderChange(current, requested)


@dataclass(frozen=True, slots=True)
class Before:
    item_id: WorkItemId
    anchor: WorkItemId


@dataclass(frozen=True, slots=True)
class After:
    item_id: WorkItemId
    anchor: WorkItemId


@dataclass(frozen=True, slots=True)
class Top:
    item_id: WorkItemId


@dataclass(frozen=True, slots=True)
class Bottom:
    item_id: WorkItemId


type Move = Before | After | Top | Bottom


@dataclass(frozen=True, slots=True)
class RelativePlacement:
    moves: tuple[Move, ...]


def decide_placement(
    current: tuple[WorkItemId, ...], placement: RelativePlacement
) -> DecisionResult[OrderChange, OrderDecisionCode]:
    """Place moves in gaps of the unmodified items, in request order within each gap."""
    live = set(current)
    moved = {move.item_id for move in placement.moves}
    if not moved or len(moved) != len(placement.moves):
        return DecisionFailure(DecisionFailureCode.TRANSITION_INPUT_INVALID, "Supply one move per distinct item.", None)
    if missing := moved - live:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Moved items are no longer live: {', '.join(sorted(missing))}.",
            None,
        )
    anchors = {move.anchor for move in placement.moves if isinstance(move, (Before, After))}
    if overlap := anchors & moved:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Anchors cannot also move: {', '.join(sorted(overlap))}.",
            None,
        )
    if missing := anchors - live:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Anchors are no longer live: {', '.join(sorted(missing))}.", None
        )

    remaining = tuple(item for item in current if item not in moved)
    by_item = {item: index for index, item in enumerate(remaining)}
    gaps: list[list[WorkItemId]] = [[] for _ in range(len(remaining) + 1)]
    for move in placement.moves:
        match move:
            case Before(anchor=anchor):
                gap = by_item[anchor]
            case After(anchor=anchor):
                gap = by_item[anchor] + 1
            case Top():
                gap = 0
            case Bottom():
                gap = len(remaining)
            case _ as unreachable:
                assert_never(unreachable)
        gaps[gap].append(move.item_id)

    after: list[WorkItemId] = []
    for items, anchor in zip(gaps[:-1], remaining, strict=True):
        after.extend(items)
        after.append(anchor)
    after.extend(gaps[-1])
    return OrderChange(current, tuple(after))


class BeforeInput(msgspec.Struct, tag="before", tag_field="target", frozen=True, forbid_unknown_fields=True):
    item_id: OrderWorkItemId
    anchor: OrderWorkItemId


class AfterInput(msgspec.Struct, tag="after", tag_field="target", frozen=True, forbid_unknown_fields=True):
    item_id: OrderWorkItemId
    anchor: OrderWorkItemId


class TopInput(msgspec.Struct, tag="top", tag_field="target", frozen=True, forbid_unknown_fields=True):
    item_id: OrderWorkItemId


class BottomInput(msgspec.Struct, tag="bottom", tag_field="target", frozen=True, forbid_unknown_fields=True):
    item_id: OrderWorkItemId


type MoveInput = BeforeInput | AfterInput | TopInput | BottomInput


class PlaceOrderRequest(
    msgspec.Struct, tag="pinboard-live-order-place/v1", tag_field="schema", frozen=True, forbid_unknown_fields=True
):
    moves: Annotated[tuple[MoveInput, ...], msgspec.Meta(min_length=1)]


class PlaceOrderReceipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-live-order-placement-receipt/v1"]
    placement: PlaceOrderRequest
    resulting_order: tuple[OrderWorkItemId, ...]


def placement_from_request(request: PlaceOrderRequest) -> RelativePlacement:
    moves: list[Move] = []
    for move in request.moves:
        match move:
            case BeforeInput(item_id=item_id, anchor=anchor):
                moves.append(Before(item_id, anchor))
            case AfterInput(item_id=item_id, anchor=anchor):
                moves.append(After(item_id, anchor))
            case TopInput(item_id=item_id):
                moves.append(Top(item_id))
            case BottomInput(item_id=item_id):
                moves.append(Bottom(item_id))
            case _ as unreachable:
                assert_never(unreachable)
    return RelativePlacement(tuple(moves))
