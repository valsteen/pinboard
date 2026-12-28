"""SQLite-boundary failures that preserve transaction and storage diagnostics."""

from pathlib import Path

from pinboard.application.errors import WorkStoreError
from pinboard.domain.errors import DescribedCode


class StorageErrorCode(DescribedCode):
    BUSY = ("STORAGE_BUSY", "The ledger storage operation could not obtain its execution or storage turn.")
    INVARIANT_VIOLATION = (
        "STORAGE_INVARIANT_VIOLATION",
        "Stored facts violate a ledger invariant; ordinary transition processing cannot continue.",
    )
    INVALID_STATE = ("WORK_STATE_INVALID", "The saved ledger fails structural or relational validation.")
    SCHEMA_UNSUPPORTED = (
        "SCHEMA_UNSUPPORTED",
        "The stored ledger schema uses a schema or layout this installation does not support.",
    )
    WAL_RECOVERY_REQUIRED = (
        "SQLITE_WAL_RECOVERY_REQUIRED",
        "The live ledger schema cannot be verified without recovering the WAL.",
    )
    IO_ERROR = ("STORAGE_IO_ERROR", "The ledger read or write encountered a filesystem I/O failure.")
    READ_ONLY = (
        "SQLITE_READONLY",
        "The selected SQLite ledger could not be written with current filesystem permissions.",
    )
    OPERATION_FAILED = (
        "STORAGE_OPERATION_FAILED",
        "A ledger operation failed without a more specific classified storage cause.",
    )


class StorageError(WorkStoreError):
    code: StorageErrorCode
    retryable: bool
    invariant_violation: bool

    def __init__(self, code: StorageErrorCode, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.retryable = retryable
        self.invariant_violation = code in (StorageErrorCode.INVARIANT_VIOLATION, StorageErrorCode.INVALID_STATE)
        super().__init__(f"{code.value}: {message}")

    def with_database_path(self, database_path: Path) -> StorageError:
        if self.code == StorageErrorCode.READ_ONLY:
            return SQLiteReadOnlyError(database_path)
        return self


class SQLiteReadOnlyError(StorageError):
    database_path: Path

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        super().__init__(
            StorageErrorCode.READ_ONLY,
            f"SQLite needs write access to the Pinboard database at {database_path} or its sidecars; request access only to "
            f"{database_path.parent} and inspect current Pinboard state before retrying.",
            retryable=False,
        )


class SQLiteWriteUnconfirmed(StorageError):
    """A runtime write whose transaction outcome SQLite could not establish."""

    write_unconfirmed = True


class SQLiteWalRecoveryRequired(StorageError):
    """The side-effect-free open cannot establish the live schema from the main file."""

    database_path: Path
    recovery: str

    def __init__(self, database_path: Path, wal_path: Path) -> None:
        self.database_path = database_path
        self.recovery = (
            f"Stop all Pinboard processes using {database_path} and preserve the database and its sidecars "
            "together. Follow 'Recover a quiescent WAL before preview' in INSTALL.md to have SQLite "
            "checkpoint and close the ledger. Verify current state before resuming the interrupted operation."
        )
        super().__init__(
            StorageErrorCode.WAL_RECOVERY_REQUIRED,
            f"The main file does not establish the live schema while {wal_path} contains data. {self.recovery}",
        )


class SQLiteSchemaError(StorageError):
    """Exact connection schema facts; the receiving operation owns prior-effect accounting."""

    database_path: Path
    observed: int
    required: int
    migration_supported: bool

    def __init__(self, database_path: Path, observed: int, required: int, migration_supported: bool) -> None:
        self.database_path = database_path
        self.observed = observed
        self.required = required
        self.migration_supported = migration_supported
        super().__init__(
            StorageErrorCode.SCHEMA_UNSUPPORTED,
            f"Pinboard database {database_path} uses sqlite-v{observed}; this installation requires sqlite-v{required}. "
            + (
                "After explicit migration authorization and stopping every Pinboard process using this ledger, request a 'pinboard migrate-schema' preview with the same project and work roots."
                if migration_supported
                else "No supported migration is available for this schema; preserve the database and report these exact identities to the human."
            ),
        )
