"""Own SQLite connection setup, schema identity, and publication effects.

Database initialization owns its staging connection and transaction because it
must publish an unverified schema atomically. ``write_transaction`` scopes that
supplied staging or diagnostic connection: it begins, commits, or rolls back,
but never opens or closes the connection and never classifies typed results.
``read_operation`` similarly owns one deferred read transaction so every query
observes one SQLite snapshot, then rolls it back without permitting writes.
Runtime store writes instead own their complete connection and transaction
lifecycle in ``persistence.py``. This module never obtains time or invokes callbacks.

A read-only SQLite failure is re-raised with its database path, and every other storage error propagates unchanged:
both are SQLite effect-boundary exceptions.
"""

import os
import sqlite3
from collections.abc import Generator, Iterable
from contextlib import closing, contextmanager
from datetime import datetime
from functools import cache
from itertools import batched
from pathlib import Path
from typing import Final, Literal
from urllib.parse import quote

import msgspec

from pinboard.adapters.files.errors import FileIOError
from pinboard.adapters.files.file_io import DurableRoots, ensure_directory_chain
from pinboard.adapters.sqlite.errors import (
    SQLiteSchemaError,
    SQLiteWalRecoveryRequired,
    SQLiteWriteUnconfirmed,
    StorageError,
    StorageErrorCode,
)
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application import stored_state
from pinboard.application.ports import StaleWriteCode
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode

APPLICATION: Final = "pinboard"
SCHEMA_VERSION: Final = 23
SCHEMA_ID = "sqlite-v23"
BUSY_TIMEOUT_MS = 10_000
_PREDECESSOR_SCHEMA_DIRECTORY = Path(__file__).with_name("migration")


def decode_row[Record](row: sqlite3.Row, record_type: type[Record]) -> Record:
    """Convert one SQLite row into its exact typed boundary record."""

    try:
        return msgspec.convert(dict(row), type=record_type, strict=True)
    except msgspec.ValidationError as error:
        raise StorageError(StorageErrorCode.INVALID_STATE, f"Stored row is invalid: {error}") from error


class _ProjectRevisions(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: int
    queue_revision: int


def read_project_revisions(connection: sqlite3.Connection) -> _ProjectRevisions:
    return decode_row(
        connection.execute("SELECT revision, queue_revision FROM project_meta WHERE singleton = 1").fetchone(),
        _ProjectRevisions,
    )


def select_by_ids(
    connection: sqlite3.Connection, query: str, ids: Iterable[str | int | bytes]
) -> tuple[sqlite3.Row, ...]:
    """Read selected keys in bounded batches; query contains one ``{ids}`` slot."""

    selected = tuple(dict.fromkeys(ids))
    rows: list[sqlite3.Row] = []
    for group in batched(selected, 400, strict=False):
        for row in connection.execute(query.format(ids=", ".join("?" for _ in group)), group).fetchall():
            if not isinstance(row, sqlite3.Row):
                raise TypeError("SQLite connection must use sqlite3.Row as its row_factory.")
            rows.append(row)
    return tuple(rows)


def stale_write(message: str) -> DecisionFailure[StaleWriteCode]:
    return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, message, None)


def require_one_changed_row(cursor: sqlite3.Cursor, message: str) -> DecisionFailure[StaleWriteCode] | None:
    """Report a failed compare-and-set without changing transaction ownership."""

    if cursor.rowcount != 1:
        return stale_write(message)
    return None


def _build_database_uri(path: Path, mode: OpenMode, *, immutable: bool = False) -> str:
    immutable_query = "&immutable=1" if immutable else ""
    return f"file:{quote(str(path.absolute()), safe='/')}?mode={mode.value}{immutable_query}"


def header_uses_wal(prefix: bytes) -> bool:
    """Read the SQLite format's write and read version bytes."""
    return prefix[18:20] == b"\x02\x02"


def wal_file_with_data(path: Path) -> Path | None:
    """Observe WAL bytes without opening SQLite or inferring uncheckpointed frames."""
    wal = path.with_name(f"{path.name}-wal")
    try:
        return wal if wal.stat().st_size else None
    except FileNotFoundError:
        return None


def translate_database_error(error: sqlite3.Error, *, opening: bool = False, uncommitted: bool = False) -> StorageError:
    message = str(error).lower()
    if isinstance(error, sqlite3.IntegrityError):
        return StorageError(
            StorageErrorCode.INVARIANT_VIOLATION,
            "SQLite rejected a relational invariant while persisting a domain decision.",
        )
    primary_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return StorageError(
            StorageErrorCode.BUSY,
            "SQLite remained busy for the bounded wait.",
            retryable=uncommitted and primary_code == sqlite3.SQLITE_BUSY,
        )
    if primary_code == sqlite3.SQLITE_READONLY or (primary_code == 0 and "readonly" in message):
        return StorageError(StorageErrorCode.READ_ONLY, "SQLite requires write access to the ledger or its sidecars.")
    if any(
        value in message
        for value in ("disk i/o", "database or disk is full", "permission", "unable to open database file")
    ):
        return StorageError(StorageErrorCode.IO_ERROR, "SQLite could not durably access the work database.")
    if opening or isinstance(error, sqlite3.DatabaseError):
        return StorageError(StorageErrorCode.INVALID_STATE, "The current SQLite work state is malformed or corrupt.")
    return StorageError(StorageErrorCode.OPERATION_FAILED, "The SQLite storage operation failed.")


def rollback_write_failure(
    connection: sqlite3.Connection, error: sqlite3.Error, *, during_commit: bool
) -> StorageError:
    """Classify a write failure only after observing SQLite roll back the active transaction."""
    was_active = connection.in_transaction
    try:
        connection.rollback()
    except sqlite3.Error as rollback_error:
        return SQLiteWriteUnconfirmed(
            StorageErrorCode.OPERATION_FAILED,
            f"SQLite could not confirm rollback after a write failure: {rollback_error}. Inspect current state.",
        )
    if during_commit and (not was_active or connection.in_transaction):
        return SQLiteWriteUnconfirmed(
            StorageErrorCode.OPERATION_FAILED,
            f"SQLite could not establish whether the write committed: {error}. Inspect current state.",
        )
    return translate_database_error(error, uncommitted=was_active and not connection.in_transaction)


def _configure_connection(connection: sqlite3.Connection) -> None:
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    timeout = connection.execute("PRAGMA busy_timeout").fetchone()
    if timeout is None or timeout[0] != BUSY_TIMEOUT_MS:
        raise StorageError(StorageErrorCode.INVALID_STATE, "SQLite could not set the ledger busy timeout.")
    connection.execute("PRAGMA foreign_keys = ON")
    enabled = connection.execute("PRAGMA foreign_keys").fetchone()
    if enabled is None or enabled[0] != 1:
        raise StorageError(StorageErrorCode.INVALID_STATE, "SQLite foreign-key enforcement is unavailable.")


def _configure_writes(connection: sqlite3.Connection, *, journal: Literal["wal", "delete"]) -> None:
    observed = connection.execute("PRAGMA journal_mode").fetchone()
    if observed is None or observed[0] != journal:
        observed = connection.execute(f"PRAGMA journal_mode = {journal}").fetchone()
        if observed is None or observed[0] != journal:
            raise StorageError(StorageErrorCode.OPERATION_FAILED, f"SQLite could not select {journal} journal mode.")
    connection.execute("PRAGMA synchronous = FULL")
    synchronous = connection.execute("PRAGMA synchronous").fetchone()
    if synchronous is None or synchronous[0] != 2:
        raise StorageError(StorageErrorCode.INVALID_STATE, "SQLite could not configure FULL synchronous writes.")


def _read_pinboard_schema_version(connection: sqlite3.Connection) -> int:
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'project_meta'"
        ).fetchone()
        if table is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "The database has no current project metadata.")
        rows = connection.execute("SELECT application, schema_version FROM project_meta").fetchall()
    except sqlite3.Error as error:
        raise translate_database_error(error, opening=True, uncommitted=True) from error
    if len(rows) != 1:
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database must contain exactly one metadata row.")
    try:
        application, version = msgspec.convert(tuple(rows[0]), type=tuple[str, int], strict=True)
    except msgspec.ValidationError as error:
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database metadata types are invalid.") from error
    if application != APPLICATION:
        raise StorageError(
            StorageErrorCode.INVALID_STATE, f"The database belongs to application {application!r}, not {APPLICATION!r}."
        )
    return version


def _read_schema_signature(connection: sqlite3.Connection) -> tuple[tuple[str, str, str, str | None], ...]:
    rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    ).fetchall()
    try:
        return msgspec.convert(
            tuple(tuple(row) for row in rows),
            type=tuple[tuple[str, str, str, str | None], ...],
            strict=True,
        )
    except msgspec.ValidationError as error:
        raise StorageError(
            StorageErrorCode.INVALID_STATE, "The current SQLite schema metadata is malformed."
        ) from error


@cache
def _build_expected_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(read_schema_bytes().decode("utf-8"))
        return _read_schema_signature(connection)
    except StorageError:
        raise
    except (sqlite3.Error, UnicodeError) as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "The installed SQLite schema is invalid.") from error
    finally:
        connection.close()


@cache
def _build_v6_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v6.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)
    except (OSError, sqlite3.Error, UnicodeError) as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "The installed v6 compatibility schema is invalid.") from error
    finally:
        connection.close()


@cache
def _build_v7_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v7.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)
    finally:
        connection.close()


def _verify_v7_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 7
        or _read_schema_signature(connection) != _build_v7_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v7 schema.")


@cache
def _build_v8_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v8.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v8_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 8
        or _read_schema_signature(connection) != _build_v8_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v8 schema.")


@cache
def _build_v9_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v9.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v9_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 9
        or _read_schema_signature(connection) != _build_v9_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v9 schema.")


@cache
def _build_v10_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v10.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v10_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 10
        or _read_schema_signature(connection) != _build_v10_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v10 schema.")


@cache
def _build_v11_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v11.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v11_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 11
        or _read_schema_signature(connection) != _build_v11_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v11 schema.")


@cache
def _build_v12_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v12.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v12_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 12
        or _read_schema_signature(connection) != _build_v12_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v12 schema.")


@cache
def _build_v13_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v13.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v13_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 13
        or _read_schema_signature(connection) != _build_v13_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v13 schema.")


@cache
def _build_v14_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v14.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v14_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 14
        or _read_schema_signature(connection) != _build_v14_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v14 schema.")


@cache
def _build_v15_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v15.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v15_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 15
        or _read_schema_signature(connection) != _build_v15_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v15 schema.")


@cache
def _build_v16_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v16.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v16_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 16
        or _read_schema_signature(connection) != _build_v16_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v16 schema.")


@cache
def _build_v17_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v17.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v17_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 17
        or _read_schema_signature(connection) != _build_v17_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v17 schema.")


@cache
def _build_v18_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v18.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v18_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 18
        or _read_schema_signature(connection) != _build_v18_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v18 schema.")


@cache
def _build_v19_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v19.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v19_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 19
        or _read_schema_signature(connection) != _build_v19_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v19 schema.")


@cache
def _build_v20_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v20.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v20_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 20
        or _read_schema_signature(connection) != _build_v20_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v20 schema.")


@cache
def _build_v21_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v21.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v21_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 21
        or _read_schema_signature(connection) != _build_v21_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v21 schema.")


@cache
def _build_v22_schema_signature() -> tuple[tuple[str, str, str, str | None], ...]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            (_PREDECESSOR_SCHEMA_DIRECTORY / "schema_compatibility_v22.sql").read_text(encoding="utf-8")
        )
        return _read_schema_signature(connection)


def _verify_v22_schema(connection: sqlite3.Connection) -> None:
    if (
        _read_pinboard_schema_version(connection) != 22
        or _read_schema_signature(connection) != _build_v22_schema_signature()
    ):
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v22 schema.")


def _verify_predecessor_schema(connection: sqlite3.Connection, version: int, database_file: str) -> None:  # noqa: C901, PLR0912 - exact supported predecessor schema versions
    if version == 22:
        _verify_v22_schema(connection)
    elif version == 21:
        _verify_v21_schema(connection)
    elif version == 20:
        _verify_v20_schema(connection)
    elif version == 19:
        _verify_v19_schema(connection)
    elif version == 18:
        _verify_v18_schema(connection)
    elif version == 17:
        _verify_v17_schema(connection)
    elif version == 16:
        _verify_v16_schema(connection)
    elif version == 15:
        _verify_v15_schema(connection)
    elif version == 14:
        _verify_v14_schema(connection)
    elif version == 13:
        _verify_v13_schema(connection)
    elif version == 12:
        _verify_v12_schema(connection)
    elif version == 11:
        _verify_v11_schema(connection)
    elif version == 10:
        _verify_v10_schema(connection)
    elif version == 9:
        _verify_v9_schema(connection)
    elif version == 8:
        _verify_v8_schema(connection)
    elif version == 7:
        _verify_v7_schema(connection)
    elif version != 6:
        raise SQLiteSchemaError(Path(database_file), version, SCHEMA_VERSION, False)
    elif _read_schema_signature(connection) != _build_v6_schema_signature():
        raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact v6 schema.")


def _verify_current_schema(connection: sqlite3.Connection) -> None:
    version = _read_pinboard_schema_version(connection)
    if version != SCHEMA_VERSION:
        _, _, database_file = msgspec.convert(
            tuple(connection.execute("PRAGMA database_list").fetchone()), type=tuple[int, str, str], strict=True
        )
        _verify_predecessor_schema(connection, version, database_file)
        raise SQLiteSchemaError(Path(database_file), version, SCHEMA_VERSION, True)
    try:
        if _read_schema_signature(connection) != _build_expected_schema_signature():
            raise StorageError(StorageErrorCode.INVALID_STATE, "The database does not have the exact current schema.")
    except sqlite3.Error as error:
        raise translate_database_error(error, opening=True) from error


def verify_database_integrity(connection: sqlite3.Connection) -> None:
    """Run the explicit whole-database integrity checks."""

    try:
        quick_check = connection.execute("PRAGMA quick_check").fetchone()
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchone()
    except sqlite3.Error as error:
        raise translate_database_error(error, opening=True) from error
    if quick_check is None or quick_check[0] != "ok" or foreign_key_errors is not None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "SQLite reported invalid current work state.")


def read_schema_bytes() -> bytes:
    try:
        return Path(__file__).with_name("schema.sql").read_bytes()
    except OSError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "The installed SQLite schema could not be read.") from error


def _sync_directory(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        raise StorageError(StorageErrorCode.IO_ERROR, "Directory synchronization is unsupported on this platform.")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_database(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _sync_directory(path.parent)
    except OSError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "The initialized database could not be synchronized.") from error


def _staging_path(destination: Path) -> Path:
    return destination.with_name(f".{destination.name}.pinboard-stage")


def _journal_path(path: Path) -> Path:
    return path.with_name(f"{path.name}-journal")


def _cleanup_database_files(path: Path) -> bool:
    removed = False
    succeeded = True
    for candidate in (_journal_path(path), path):
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            succeeded = False
            continue
        try:
            candidate.unlink()
            removed = True
        except FileNotFoundError:
            pass
        except OSError:
            succeeded = False
    if removed:
        try:
            _sync_directory(path.parent)
        except OSError:
            succeeded = False
    return succeeded


def _prepare_database_publication(destination: Path) -> Path:
    staging = _staging_path(destination)
    if destination.exists():
        try:
            resumable = staging.exists() and destination.samefile(staging)
        except OSError as error:
            raise StorageError(
                StorageErrorCode.IO_ERROR, "SQLite publication residue could not be inspected."
            ) from error
        if not resumable:
            raise StorageError(
                StorageErrorCode.INVARIANT_VIOLATION,
                f"Database already exists: {destination}",
            )
        if not _cleanup_database_files(destination) or not _cleanup_database_files(staging):
            raise StorageError(StorageErrorCode.IO_ERROR, "SQLite publication residue could not be removed.")
    elif not _cleanup_database_files(staging):
        raise StorageError(StorageErrorCode.IO_ERROR, "SQLite staging residue could not be removed.")
    return staging


def reconcile_database_publication(destination: Path) -> None:
    staging = _staging_path(destination)
    try:
        staging.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "SQLite publication residue could not be inspected.") from error
    try:
        resumable = destination.samefile(staging)
    except OSError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "SQLite publication residue could not be inspected.") from error
    if not resumable:
        raise StorageError(
            StorageErrorCode.INVARIANT_VIOLATION,
            "SQLite publication residue conflicts with the current database.",
        )
    if not _cleanup_database_files(staging):
        raise StorageError(StorageErrorCode.IO_ERROR, "SQLite publication residue could not be removed.")


def _publish_database(staging: Path, destination: Path) -> None:
    published = False
    try:
        try:
            os.link(staging, destination, follow_symlinks=False)
        except FileExistsError as error:
            raise StorageError(
                StorageErrorCode.INVARIANT_VIOLATION,
                f"Database already exists: {destination}",
            ) from error
        except OSError as error:
            raise StorageError(StorageErrorCode.IO_ERROR, "The SQLite database could not be published.") from error
        published = True
        _sync_database(destination)
        if not _cleanup_database_files(staging):
            raise StorageError(StorageErrorCode.IO_ERROR, "SQLite staging cleanup could not be synchronized.")
    except StorageError:
        if not published or _cleanup_database_files(destination):
            _cleanup_database_files(staging)
        raise


def initialize_database(roots: DurableRoots, now: datetime) -> None:
    try:
        ensure_directory_chain(roots)
    except FileIOError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, str(error)) from error
    path = roots.database_path
    staging = _prepare_database_publication(path)

    try:
        connection = sqlite3.connect(staging, timeout=BUSY_TIMEOUT_MS / 1_000, isolation_level=None)
        try:
            _configure_connection(connection)
            # Publish a fully initialized standalone inode at the final name.
            _configure_writes(connection, journal="delete")
            connection.executescript(read_schema_bytes().decode("utf-8"))
            with write_transaction(connection):
                timestamp = now.isoformat()
                connection.execute(
                    """
                    INSERT INTO project_meta (
                        singleton, application, schema_version, revision, queue_revision, host_epoch, created_at, updated_at
                    ) VALUES (1, ?, ?, 0, 0, 1, ?, ?)
                    """,
                    (APPLICATION, SCHEMA_VERSION, timestamp, timestamp),
                )
                connection.executemany(
                    "INSERT INTO work_item_state_counts (state, item_count) VALUES (?, 0)",
                    tuple((state.value,) for state in stored_state.StoredWorkItemState),
                )
            _verify_current_schema(connection)
            verify_database_integrity(connection)
        finally:
            connection.close()
        _sync_database(staging)
    except StorageError as error:
        _cleanup_database_files(staging)
        if error.code == StorageErrorCode.READ_ONLY:
            raise error.with_database_path(path) from error
        raise
    except (OSError, UnicodeError) as error:
        _cleanup_database_files(staging)
        raise StorageError(StorageErrorCode.IO_ERROR, "The SQLite database could not be initialized.") from error
    except sqlite3.Error as error:
        _cleanup_database_files(staging)
        raise translate_database_error(error).with_database_path(path) from error
    _publish_database(staging, path)


def _open_verified_database(
    path: Path,
    mode: OpenMode,
    *,
    configure_writes: bool,
    immutable: bool = False,
) -> sqlite3.Connection:
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            _build_database_uri(path, mode, immutable=immutable),
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1_000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        _configure_connection(connection)
        _verify_current_schema(connection)
        if configure_writes:
            _configure_writes(connection, journal="wal")
        return connection
    except StorageError as error:
        if connection is not None:
            connection.close()
        if error.code == StorageErrorCode.READ_ONLY:
            raise error.with_database_path(path) from error
        raise
    except sqlite3.Error as error:
        if connection is not None:
            connection.close()
        raise translate_database_error(error, opening=True, uncommitted=True).with_database_path(path) from error


def open_database(path: Path, mode: OpenMode) -> sqlite3.Connection:
    try:
        with path.open("rb") as database_file:
            before_probe = os.fstat(database_file.fileno())
            wal_mode = header_uses_wal(database_file.read(20))
            # Check the published schema before a normal WAL open can create sidecars.
            try:
                _open_verified_database(path, OpenMode.READ_ONLY, configure_writes=False, immutable=wal_mode).close()
            except SQLiteSchemaError as error:
                # An interrupted supported migration can commit its schema to WAL before checkpointing.
                if wal_mode and error.migration_supported and (wal := wal_file_with_data(path)) is not None:
                    raise SQLiteWalRecoveryRequired(path, wal) from error
                raise
            except StorageError as error:
                if (
                    wal_mode
                    and error.code == StorageErrorCode.INVALID_STATE
                    and os.fstat(database_file.fileno()).st_mtime_ns != before_probe.st_mtime_ns
                ):
                    raise StorageError(
                        StorageErrorCode.BUSY,
                        "The main file changed during the side-effect-free schema check.",
                        retryable=True,
                    ) from error
                raise
    except OSError as error:
        raise StorageError(StorageErrorCode.IO_ERROR, "SQLite could not read the work database header.") from error
    return _open_verified_database(path, mode, configure_writes=mode == OpenMode.READ_WRITE)


@contextmanager
def read_operation(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    try:
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            connection.rollback()
    except StorageError:
        raise
    except sqlite3.Error as error:
        raise translate_database_error(error, opening=True) from error


@contextmanager
def write_transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as error:
        raise translate_database_error(error, uncommitted=True) from error
    try:
        yield connection
    except sqlite3.Error as error:
        raise rollback_write_failure(connection, error, during_commit=False) from error
    except Exception:
        connection.rollback()
        raise
    try:
        connection.commit()
    except sqlite3.Error as error:
        raise rollback_write_failure(connection, error, during_commit=True) from error
