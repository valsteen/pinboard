"""Native hook text and identity shapes shared by every runtime's hook entries."""

from __future__ import annotations

from typing import Annotated

import msgspec

lazy from pinboard.domain.identifiers import TaskId

type NativeText = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\x00]+\z")]
type NativeIdentity = Annotated[
    str,
    msgspec.Meta(min_length=1, pattern=r"\A(?!\s)(?!\.{1,2}\z)[^/\r\n\x00]*[^\s/\r\n\x00]\z"),
]


def calling_task(session_id: str | None, agent_id: str | None) -> TaskId | None:
    """Use the worker identity when the native event identifies a worker."""
    identity = agent_id if agent_id is not None else session_id
    return None if identity is None else TaskId(identity)
