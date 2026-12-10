"""Encode the shared hold sentence as text and links for the offline HTML views."""

from collections.abc import Container
from typing import assert_never

import msgspec

from pinboard.application import unblockers
from pinboard.domain.identifiers import WorkItemId


class Text(msgspec.Struct, tag="text", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    text: str


class ItemLink(msgspec.Struct, tag="item", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    on_board: bool


type Part = Text | ItemLink


def sentence_parts(hold: unblockers.HoldDescription, live_items: Container[WorkItemId]) -> tuple[Part, ...]:
    parts: list[Part] = []
    for part in hold.parts:
        match part:
            case unblockers.SentenceText(text=text):
                parts.append(Text(text))
            case unblockers.SentenceItem(item_id=item_id):
                parts.append(ItemLink(item_id, item_id in live_items))
            case _ as unreachable:
                assert_never(unreachable)
    return tuple(parts)
