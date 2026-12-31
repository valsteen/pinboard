"""Installed work-root resolution, initialization, validation, and repair commands.

Root resolution falls back to an explicit project root only when Git reports no repository there; every other Git
root error is a Git effect-boundary exception and propagates.
"""

import os
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from pinboard.adapters.files.errors import ArtifactError, RootError, RootErrorCode, ViewRefreshErrorCode
from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.cli import cli_commands
from pinboard.cli.cli_output import write_json
from pinboard.cli.errors import CliEffectFailure, CliResult, InitializationAfterCommittedEffects, ViewRefreshFailure
from pinboard.cli.work_state_models import (
    Diagnostic,
    DiagnosticView,
    InitializationView,
    RootView,
    Severity,
    ValidationReport,
    ValidationView,
)
from pinboard.domain.identifiers import AttemptId
lazy from pinboard.adapters.artifact_repository import SnapshotArtifactReader
lazy from pinboard.adapters.files.root import resolve_checkout_roots
lazy from pinboard.adapters.sqlite.store import SQLiteWorkStore
lazy from pinboard.application import ports, stored_state, work_brief_models
lazy from pinboard.application.artifacts import ArtifactPayloadFailure
lazy from pinboard.cli import work_views
lazy from pinboard.cli.work_state import (
    initialize_work_state,
    read_state_for_validation,
    validate_loaded_work_state,
)


def require_project_root_directory(project_root: Path) -> None:
    """Reject a `--project-root` that is not an existing directory before any command or trace work uses it."""
    if project_root.is_dir():
        return
    problem = "is not a directory" if project_root.exists() else "does not exist"
    raise RootError(
        RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE,
        f"Project root '{project_root}' {problem}; the command did not run. Pass an existing checkout "
        "directory with --project-root, or omit it to use the current directory.",
    )


def resolve_roots(selection: cli_commands.RootSelection) -> cli_commands.ResolvedRoots:
    project_argument = selection.project_root
    if project_argument is not None:
        require_project_root_directory(project_argument)
    selected_checkout = Path.cwd() if project_argument is None else project_argument
    try:
        source_checkout, shared_repository = resolve_checkout_roots(selected_checkout)
    except RootError as error:
        if project_argument is None or error.code != RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE:
            raise
        source_checkout = project_argument.resolve()
        shared_repository = source_checkout
    work_argument = selection.work_root
    if work_argument is None:
        work = shared_repository / ".pinboard"
    else:
        work = work_argument.absolute()
        selected_spelling = selected_checkout.absolute()
        if work.is_relative_to(selected_spelling):
            work = selected_checkout.resolve() / work.relative_to(selected_spelling)
    return cli_commands.ResolvedRoots(source_checkout, shared_repository, work, work_argument is not None)


def resolve_durable_layout(roots: cli_commands.ResolvedRoots) -> DurableRoots:
    """Validate and name the configured durable layout for a stateful command."""

    return resolve_durable_roots(roots.shared_repository, roots.work)


def compose_store(durable: DurableRoots) -> SQLiteWorkStore:
    """Construct the configured store once for one installed invocation."""

    return SQLiteWorkStore(durable.database_path)


def _project_validation(report: ValidationReport) -> ValidationView:
    return ValidationView(
        valid=report.valid,
        diagnostics=tuple(
            DiagnosticView(
                code=value.code,
                severity=value.severity.value,
                path=str(value.path),
                message=value.message,
                hint=value.hint,
            )
            for value in report.diagnostics
        ),
    )


def show_roots(roots: cli_commands.ResolvedRoots, _command: cli_commands.RootCommand) -> int:
    write_json(RootView(str(roots.source_checkout), str(roots.shared_repository), str(roots.work)))
    return 0


def read_validation_report(
    work_root: Path,
    durable: DurableRoots,
    store: ports.ValidatedStateReader,
    *,
    now: datetime,
) -> tuple[ValidationReport, stored_state.StoredWorkState | None]:
    loaded_state = read_state_for_validation(durable.database_path, store)
    if isinstance(loaded_state, ValidationReport):
        return loaded_state, None
    current_state, payloads = loaded_state
    if isinstance(payloads, ArtifactPayloadFailure):
        return (
            ValidationReport((Diagnostic(payloads.code, Severity.ERROR, durable.database_path, payloads.message),)),
            current_state,
        )
    artifacts = SnapshotArtifactReader.from_references(current_state.artifact_references, payloads.available)
    brief_diagnostic: Diagnostic | None = None
    attempt_briefs: Mapping[AttemptId, bytes]
    try:
        brief_result = work_views.read_attempt_brief_views(current_state, artifacts)
    except ArtifactError as error:
        attempt_briefs = {}
        brief_diagnostic = Diagnostic(error.code.value, Severity.ERROR, work_root, str(error))
    else:
        if isinstance(brief_result, work_brief_models.WorkBriefFailure):
            attempt_briefs = {}
            brief_diagnostic = Diagnostic(
                brief_result.code.value,
                Severity.ERROR,
                work_root,
                brief_result.message,
            )
        else:
            attempt_briefs = brief_result
    validation_report = validate_loaded_work_state(
        work_root,
        current_state,
        attempt_briefs,
        work_views.read_loaded_board_history(durable, current_state, artifacts),
        payloads,
        now=now,
    )
    if brief_diagnostic is not None:
        validation_report = ValidationReport(
            (
                *validation_report.diagnostics,
                brief_diagnostic,
            )
        )
    return validation_report, current_state


def validate_state(
    _roots: cli_commands.ResolvedRoots,
    durable: DurableRoots,
    store: ports.ValidatedStateReader,
    command: cli_commands.ValidateCommand,
) -> int:
    validation_report, _ = read_validation_report(durable.work_root, durable, store, now=datetime.now(UTC))
    if command.json:
        write_json(_project_validation(validation_report))
    else:
        print(validation_report.render())
    return 0 if validation_report.valid else 10


def _read_user_config_and_recommend_body_after_prefix() -> str | None:
    codex_home = Path(os.environ["CODEX_HOME"]) if "CODEX_HOME" in os.environ else Path.home() / ".codex"
    user_config = codex_home / "config.toml"
    try:
        with user_config.open("rb") as stream:
            setting_present_in_user_config = "model_auto_compact_token_limit_scope" in tomllib.load(stream)
    except FileNotFoundError:
        setting_present_in_user_config = False
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    if setting_present_in_user_config:
        return None
    return (
        'OPTIONAL: For long Codex tasks, set the user default model_auto_compact_token_limit_scope = "body_after_prefix" '
        f"in {user_config} to count only context added after a compaction. A trusted project's .codex/config.toml "
        "can override this user default. Reference: https://learn.chatgpt.com/docs/config-file/config-reference"
    )


def _codex_setup_recommendations() -> str:
    approvals = (
        "OPTIONAL: Codex Auto-review can interrupt review and correction rounds. "
        'For unattended work, consider default_tools_approval_mode = "approve" for the Pinboard server. '
        "This covers all its tools including completion unless overridden. Human decisions still apply. "
        "Check your existing policy and exceptions before making changes. "
        "See https://github.com/valsteen/pinboard/blob/main/INSTALL.md#optionally-pre-approve-pinboard-tools"
    )
    compaction = _read_user_config_and_recommend_body_after_prefix()
    return approvals if compaction is None else f"{approvals}\n{compaction}"


def initialize_state(
    roots: cli_commands.ResolvedRoots,
    durable: DurableRoots,
    store: ports.GeneratedViewSetReader,
    command: cli_commands.InitializeCommand,
) -> CliResult[int]:
    operation_time = datetime.now(UTC)
    receipt = initialize_work_state(
        roots.shared_repository,
        durable,
        default_work_root=not roots.explicit_work_root,
        store=store,
        now=operation_time,
    )
    if isinstance(
        receipt,
        (
            work_brief_models.WorkBriefFailure,
            work_brief_models.ReviewEvidenceFailure,
            InitializationAfterCommittedEffects,
            CliEffectFailure,
        ),
    ):
        return receipt
    optional_next_skills = (
        ()
        if receipt.resumed
        else ("investigate-and-plan", "repository-readiness", "slop-cleanup", "maintaining-agent-guidance")
    )
    recommendation = (
        None
        if receipt.resumed or os.environ.get("PINBOARD_RUNTIME") in {"claude", "antigravity"}
        else _codex_setup_recommendations()
    )
    view = InitializationView(
        "pinboard-work-state-initialized/v1",
        str(receipt.work_root),
        receipt.resumed,
        optional_next_skills,
        recommendation,
    )
    if command.json:
        write_json(view)
        return 0
    print(f"OK WORK_STATE_INITIALIZED {view.work_root}")
    if view.optional_next_skills:
        print(
            "Optional next steps: $investigate-and-plan audits clues and plans architecture or open inquiries; "
            "$repository-readiness maps safe change paths; $slop-cleanup removes unsupported residue; "
            "$maintaining-agent-guidance places durable AI guidance."
        )
        if view.configuration_recommendation is not None:
            print(view.configuration_recommendation)
    return 0


def rebuild_views(
    durable: DurableRoots,
    store: ports.GeneratedViewSetReader,
    _command: cli_commands.RebuildViewsCommand,
) -> int | ViewRefreshFailure:
    operation_time = datetime.now(UTC)
    rebuild_result = work_views.rebuild(durable, store, operation_time)
    if rebuild_result.warning is not None:
        return CliEffectFailure(
            ViewRefreshErrorCode.VIEW_REFRESH_FAILED,
            f"{rebuild_result.warning.message} {rebuild_result.warning.repair} Some replaceable views may already have refreshed; the authoritative ledger is unchanged.",
        )
    print(f"OK VIEWS_REBUILT revision={rebuild_result.database_revision}")
    return 0
