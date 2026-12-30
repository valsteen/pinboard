"""Codex native Stop event and output."""

from pathlib import Path
from typing import Literal

import msgspec

from pinboard import stop_hook
from pinboard.hook_values import NativeText


class CodexStop(msgspec.Struct, frozen=True):
    """Project a Codex Stop event onto required fields; ignore unrelated host extensions."""

    cwd: NativeText
    stop_hook_active: bool
    last_assistant_message: str | None
    session_id: NativeText | msgspec.UnsetType | None = msgspec.UNSET
    hook_event_name: Literal["Stop"] | msgspec.UnsetType = msgspec.UNSET


class CodexStopOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision: Literal["block"]
    reason: str


def stop_main() -> int:
    event = stop_hook.read_stop_event(CodexStop)
    if event is not None and not event.stop_hook_active:
        session_id = None if event.session_id is msgspec.UNSET else event.session_id
        if (reason := stop_hook.evaluate_stop(Path(event.cwd), session_id, event.last_assistant_message)) is not None:
            print(msgspec.json.encode(CodexStopOutput("block", reason)).decode())
    return 0
