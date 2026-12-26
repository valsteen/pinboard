"""Cleanup and unavailable-status projections for MCP lifecycle results."""

from typing import Literal

import msgspec

from pinboard.domain.history import RecordText


class TransitionItemStatusUnavailable(
    msgspec.Struct, tag="unavailable", tag_field="status", frozen=True, forbid_unknown_fields=True
):
    item_id: RecordText
    resource: RecordText
    code: RecordText
    message: RecordText
    recovery: RecordText


class LocalCleanupPlanView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    branch: RecordText
    disposition: Literal["remove", "retain"]
