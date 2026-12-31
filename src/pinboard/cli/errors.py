from dataclasses import dataclass
from pathlib import Path
from typing import Literal, override

from pinboard.adapters.files.errors import (
    ArtifactError,
    ArtifactErrorCode,
    FileIOError,
    FileIOErrorCode,
    ViewRefreshErrorCode,
)
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.errors import SQLiteReadOnlyError, SQLiteSchemaError, StorageError
from pinboard.application.errors import (
    ReviewEvidenceFailure as ReviewEvidenceFailure,
)
from pinboard.application.errors import (
    WorkBriefFailure as WorkBriefFailure,
)
from pinboard.cli import cli_commands
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailureCode,
    DescribedCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)


class CliErrorCode(DescribedCode):
    ARGUMENT_INVALID = ("CLI_ARGUMENT_INVALID", "The CLI request failed validation for this operation.")
    IO_ERROR = ("CLI_IO_ERROR", "The CLI could not write its result to the selected output stream.")
    FILESYSTEM_ERROR = (
        "CLI_FILESYSTEM_ERROR",
        "A CLI operation failed with an operating-system error that Pinboard does not otherwise classify; "
        "a read-only operation changed nothing, and a mutating operation's effect is unknown until inspected.",
    )


def storage_failure_details(
    error: StorageError,
    operation: str,
    roots: cli_commands.ResolvedRoots | None,
    effect: EffectDisposition,
    changed_surfaces: tuple[ChangedSurface, ...],
    prior_observations: tuple[FailureFact, ...],
) -> FailureDetails:
    observations = prior_observations
    if isinstance(error, SQLiteSchemaError):
        observations += (
            FailureFact("database_path", str(error.database_path)),
            FailureFact("operation", operation),
            FailureFact("observed_schema", f"sqlite-v{error.observed}"),
            FailureFact("required_schema", f"sqlite-v{error.required}"),
            FailureFact("migration_supported", error.migration_supported),
        )
    elif roots is not None and not isinstance(error, SQLiteReadOnlyError):
        observations += (
            FailureFact("database_path", str(DurableRoots(roots.work.parent, (roots.work.name,)).database_path)),
            FailureFact("operation", operation),
            FailureFact(
                "storage_recovery",
                "Wait for the competing database operation before retrying the same request."
                if error.retryable and effect == EffectDisposition.UNCHANGED
                else "Report the named database and exact storage condition to the human for diagnosis. Preserve authoritative state and inspect committed effects before another mutation; do not edit SQLite to bypass the failure.",
            ),
        )
    if isinstance(error, SQLiteReadOnlyError):
        if roots is None:
            raise AssertionError("A SQLite read-only failure requires resolved project roots.") from error
        permission_work_root = (
            ".pinboard"
            if not roots.explicit_work_root and roots.source_checkout == roots.shared_repository
            else str(roots.work)
        )
        observations = (
            *observations,
            FailureFact("database_path", str(error.database_path)),
            FailureFact("operation", operation),
            FailureFact("sqlite_error_code", error.code.value),
            FailureFact(
                "permission_recovery",
                "For routine Pinboard commands, select a Codex permission profile extending ':workspace' whose "
                f"narrow filesystem write rule grants access to '{permission_work_root}', the effective work root for "
                "this command. A normal checkout uses the relative '.pinboard' rule; a linked worktree uses "
                "only the resolved absolute shared-repository '.pinboard' directory; an explicit '--work-root' "
                "uses that exact directory. Remove legacy 'sandbox_mode' and 'sandbox_workspace_write' settings "
                "because they override permission profiles. For fresh default initialization, approve the exact "
                "'pinboard init' command once so it can also update '.git/info/exclude'; do not grant persistent "
                "'.git' access.",
            ),
        )
    return FailureDetails(
        observed=observations,
        mismatches=(),
        retry=(
            RetryDisposition.DO_NOT_RETRY
            if effect == EffectDisposition.COMMITTED or not error.retryable
            else RetryDisposition.RETRY_SAME_INPUT
        ),
        effect=effect,
        changed_surfaces=changed_surfaces,
        alternatives=(),
    )


@dataclass(frozen=True, slots=True)
class CommandFailure:
    code: DecisionFailureCode
    message: str
    details: FailureDetails | None

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type CommandResult[T] = T | CommandFailure


@dataclass(frozen=True, slots=True)
class CliEffectFailure[Code: ArtifactErrorCode | FileIOErrorCode | ViewRefreshErrorCode]:
    code: Code
    message: str

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type ExportMediaFailure = CliEffectFailure[Literal[ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION]]
type ViewRefreshFailure = CliEffectFailure[ViewRefreshErrorCode]
type InitializationCause = (
    StorageError | ArtifactError | FileIOError | WorkBriefFailure | ReviewEvidenceFailure | ViewRefreshFailure
)


@dataclass(frozen=True, slots=True)
class InitializationAfterCommittedEffects:
    """Initialization failed after this invocation durably changed named surfaces."""

    git_exclude_path: Path | None
    database_path: Path | None
    cause: InitializationCause


def initialization_failure_details(
    error: InitializationAfterCommittedEffects,
    operation: str,
    roots: cli_commands.ResolvedRoots | None,
) -> FailureDetails:
    """Describe exactly the initialization surfaces committed before failure."""

    changed_surfaces = (
        *((ChangedSurface.REPOSITORY_GIT_EXCLUDE,) if error.git_exclude_path is not None else ()),
        *((ChangedSurface.LEDGER,) if error.database_path is not None else ()),
    )
    observations = (
        FailureFact(
            "next_step",
            "Inspect the named committed initialization surfaces and current stored state, then resolve the reported cause with the human. Do not replay initialization merely to recover a response; repair replaceable views with the existing views rebuild command when that is the named failure.",
        ),
        *(
            (
                FailureFact("git_exclude_path", str(error.git_exclude_path)),
                FailureFact("git_exclude_entry", "/.pinboard/"),
            )
            if error.git_exclude_path is not None
            else ()
        ),
        *(
            (FailureFact("database_path", str(error.database_path)),)
            if error.database_path is not None and not isinstance(error.cause, SQLiteReadOnlyError)
            else ()
        ),
    )
    if isinstance(error.cause, StorageError):
        return storage_failure_details(
            error.cause,
            operation,
            roots,
            EffectDisposition.COMMITTED,
            changed_surfaces,
            observations,
        )
    return FailureDetails(
        observed=observations,
        mismatches=(),
        retry=RetryDisposition.DO_NOT_RETRY,
        effect=EffectDisposition.COMMITTED,
        changed_surfaces=changed_surfaces,
        alternatives=(),
    )


type CliFailure = (
    CommandFailure
    | WorkBriefFailure
    | ReviewEvidenceFailure
    | InitializationAfterCommittedEffects
    | ExportMediaFailure
    | ViewRefreshFailure
)
type CliResult[T] = T | CliFailure
