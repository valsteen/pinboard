"""Antigravity native Stop event and output."""

import os
from pathlib import Path
from typing import Literal

import msgspec

from pinboard import stop_hook
from pinboard.hook_values import NativeIdentity, NativeText

_MAX_TRANSCRIPT_TAIL_BYTES = 256 * 1024


class AntigravityStop(msgspec.Struct, frozen=True, rename="camel"):
    cwd: NativeText
    hook_event_name: Literal["Stop"]
    conversation_id: NativeIdentity
    transcript_path: NativeText
    execution_num: int
    termination_reason: str
    fully_idle: bool
    continuation_active: bool | msgspec.UnsetType = msgspec.UNSET


class AntigravityStopOutput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    decision: Literal["continue"]
    reason: str


class TranscriptStep(msgspec.Struct, frozen=True):
    source: Literal["MODEL"]
    type: Literal["MODEL_RESPONSE", "PLANNER_RESPONSE"]
    status: Literal["DONE"]
    content: str
    tool_calls: tuple[msgspec.Raw, ...] | msgspec.UnsetType = msgspec.UNSET
    truncated_fields: tuple[str, ...] | msgspec.UnsetType = msgspec.UNSET


def _current_assistant_reply(event: AntigravityStop) -> str | None:
    """Read only the host-selected transcript tail and require its final step to be a complete reply."""
    try:
        path = Path(event.transcript_path).expanduser().resolve(strict=True)
        if (
            path.name not in {"transcript.jsonl", "transcript_full.jsonl"}
            or path.parts[-5:] != ("brain", event.conversation_id, ".system_generated", "logs", path.name)
            or not path.is_file()
        ):
            return None
        with path.open("rb") as transcript:
            size = transcript.seek(0, os.SEEK_END)
            offset = max(0, size - _MAX_TRANSCRIPT_TAIL_BYTES)
            transcript.seek(offset)
            tail = transcript.read(size - offset)
        if len(tail) != size - offset or not tail.endswith(b"\n"):
            return None
        _, newline, final_line = tail[:-1].rpartition(b"\n")
        if offset and not newline:
            return None
        final = msgspec.json.decode(final_line, type=TranscriptStep)
    except OSError, ValueError, RuntimeError:
        return None
    if isinstance(final.tool_calls, tuple) and final.tool_calls:
        return None
    if isinstance(final.truncated_fields, tuple) and "content" in final.truncated_fields:
        return None
    return final.content


def stop_main() -> int:
    event = stop_hook.read_stop_event(AntigravityStop)
    if (
        event is not None
        and event.fully_idle
        and event.execution_num == 0
        and event.continuation_active is not True
        and event.termination_reason == "NO_TOOL_CALL"
        and (reply := _current_assistant_reply(event)) is not None
        and (reason := stop_hook.evaluate_stop(Path(event.cwd), event.conversation_id, reply)) is not None
    ):
        print(msgspec.json.encode(AntigravityStopOutput("continue", reason)).decode())
    return 0
