"""Claude native Stop event and output."""

from pathlib import Path
from typing import Literal

import msgspec

from pinboard import stop_hook
from pinboard.hook_values import NativeIdentity, NativeText


class ClaudeStop(msgspec.Struct, frozen=True):
    cwd: NativeText
    hook_event_name: Literal["Stop"]
    session_id: NativeIdentity
    stop_hook_active: bool
    last_assistant_message: str | None


class ClaudeStopOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision: Literal["block"]
    reason: str


def stop_main() -> int:
    event = stop_hook.read_stop_event(ClaudeStop)
    if (
        event is not None
        and not event.stop_hook_active
        and (reason := stop_hook.evaluate_stop(Path(event.cwd), event.session_id, event.last_assistant_message))
        is not None
    ):
        print(msgspec.json.encode(ClaudeStopOutput("block", reason)).decode())
    return 0
