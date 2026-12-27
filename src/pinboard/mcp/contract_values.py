"""Shared fields and unchanged failure records for MCP contracts."""

from typing import Annotated, Literal

import msgspec

type NonEmptyText = Annotated[str, msgspec.Meta(min_length=1)]
type RootPath = Annotated[str, msgspec.Meta(min_length=1, pattern=r"\A[^\x00]+\z")]
type PositiveInt = Annotated[int, msgspec.Meta(ge=1)]
type JsonScalar = bool | int | float | str | None
type Empty = tuple[()]
type PathComponent = Annotated[
    str,
    msgspec.Meta(min_length=1, pattern=r"\A(?!\.{1,2}\z)[^/\r\n\x00]+\z"),
]


class FailureObservation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: NonEmptyText
    value: JsonScalar


class FailureMismatch(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    field: NonEmptyText
    expected: JsonScalar
    observed: JsonScalar


class UnchangedReadRejection(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: NonEmptyText
    status: Literal["rejected"]
    code: NonEmptyText
    message: NonEmptyText
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["correct-input", "do-not-retry", "refresh-action", "reacquire-authority"]
    changed_surfaces: Empty
    observed: tuple[FailureObservation, ...]
    mismatches: tuple[FailureMismatch, ...]
