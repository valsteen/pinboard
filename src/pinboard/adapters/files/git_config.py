"""Translate Git configuration process results for Python setting owners."""

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkingDirectoryUnavailable:
    diagnostic: str
    process_failure: LaunchFailed | ProcessFailed
    directory: Path | None


@dataclass(frozen=True)
class LaunchFailed:
    diagnostic: str


@dataclass(frozen=True)
class ProcessFailed:
    returncode: int
    diagnostic: str


@dataclass(frozen=True)
class InvalidOutput:
    diagnostic: str


type Failure = WorkingDirectoryUnavailable | LaunchFailed | ProcessFailed | InvalidOutput


@dataclass(frozen=True)
class Entry:
    """One listed entry; `value` is None for a key written without `=`, which Git lists with no value."""

    key: str
    value: str | None


@dataclass(frozen=True)
class Entries:
    path: Path
    entries: tuple[Entry, ...]


@dataclass(frozen=True)
class ReadFailed:
    path: Path
    cause: Failure


@dataclass(frozen=True)
class WriteAcknowledged:
    """Git returned success; this does not certify durable storage."""

    path: Path
    key: str


@dataclass(frozen=True)
class WriteUnconfirmed:
    path: Path
    key: str
    cause: WorkingDirectoryUnavailable | LaunchFailed | ProcessFailed


def _run(
    path: Path, *arguments: str
) -> subprocess.CompletedProcess[bytes] | WorkingDirectoryUnavailable | LaunchFailed:
    directory = path.parent if path.parent.is_dir() else None
    selected_file = path.name if directory is not None else str(path)
    try:
        result = subprocess.run(
            ["git", "config", "--file", selected_file, *arguments],
            cwd=directory,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        result = LaunchFailed(str(error))
        if directory is not None and error.filename == str(directory):
            return WorkingDirectoryUnavailable(result.diagnostic, result, directory)
    if isinstance(result, LaunchFailed) or result.returncode != 0:
        # A process diagnostic alone cannot prove that its inherited cwd is unavailable.
        try:
            if directory is None:
                Path.cwd()
            else:
                directory.stat()
        except OSError as error:
            failure = (
                result
                if isinstance(result, LaunchFailed)
                else ProcessFailed(result.returncode, result.stderr.decode(errors="replace").strip())
            )
            return WorkingDirectoryUnavailable(
                f"{failure.diagnostic}; Git configuration working directory observation: {error}", failure, directory
            )
    return result


def _fields(output: bytes) -> tuple[str, ...] | None:
    if not output:
        return ()
    if not output.endswith(b"\0"):
        return None
    try:
        return tuple(part.decode("utf-8") for part in output[:-1].split(b"\0"))
    except UnicodeError:
        return None


def list_entries(path: Path) -> Entries | ReadFailed:
    result = _run(path, "--null", "--list")
    if isinstance(result, WorkingDirectoryUnavailable | LaunchFailed):
        return ReadFailed(path, result)
    if result.returncode != 0:
        return ReadFailed(path, ProcessFailed(result.returncode, result.stderr.decode(errors="replace").strip()))
    fields = _fields(result.stdout)
    if fields is None or any(not field.partition("\n")[0] for field in fields):
        return ReadFailed(path, InvalidOutput("Invalid Git configuration entry framing."))
    return Entries(path, tuple(_entry(field) for field in fields))


def _entry(field: str) -> Entry:
    """With --null, Git ends a valued key with a newline and prints a key written without `=` alone."""
    key, separator, value = field.partition("\n")
    return Entry(key, value if separator else None)


def add(path: Path, key: str, value: str) -> WriteAcknowledged | WriteUnconfirmed:
    result = _run(path, "--add", key, value)
    if isinstance(result, WorkingDirectoryUnavailable | LaunchFailed):
        return WriteUnconfirmed(path, key, result)
    if result.returncode != 0:
        return WriteUnconfirmed(
            path, key, ProcessFailed(result.returncode, result.stderr.decode(errors="replace").strip())
        )
    return WriteAcknowledged(path, key)
