"""Present the current-only schema check through the migration routes."""

from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.database import SCHEMA_ID
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.adapters.sqlite.migration.schema_procedure import CurrentSchemaPlan, preview_current_schema
from pinboard.cli import cli_commands
from pinboard.cli.cli_output import write_json
from pinboard.cli.errors import CommandFailure, CommandResult
from pinboard.domain.errors import (
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)


class _SchemaMigrationView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-schema-migration/v2"]
    plan_id: str
    database_path: str
    authority: Literal["sqlite-v23"]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]
    warning: None


class CurrentSchemaPreview(_SchemaMigrationView, frozen=True, tag="current", tag_field="status"):
    plan: CurrentSchemaPlan


class UnchangedSchemaSelection(_SchemaMigrationView, frozen=True, tag="unchanged", tag_field="status"):
    plan: None


def migrate_schema(
    roots: DurableRoots,
    command: cli_commands.MigrateSchemaPreviewCommand
    | cli_commands.MigrateSchemaApplyCommand
    | cli_commands.MigrateSchemaReverseCommand,
) -> CommandResult[int]:
    try:
        plan = preview_current_schema(roots.database_path)
    except StorageError as error:
        if not error.invariant_violation:
            raise
        return CommandFailure(
            DecisionFailureCode.SCHEMA_MIGRATION_INVALID,
            str(error),
            FailureDetails(
                observed=(FailureFact("database_path", str(roots.database_path)),),
                mismatches=(),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    plan_id = plan.selection_id()
    match command:
        case cli_commands.MigrateSchemaPreviewCommand():
            result: CurrentSchemaPreview | UnchangedSchemaSelection = CurrentSchemaPreview(
                "pinboard-schema-migration/v2",
                plan_id,
                plan.database_path,
                SCHEMA_ID,
                False,
                "unchanged",
                "safe-to-repeat",
                (),
                None,
                plan,
            )
        case (
            cli_commands.MigrateSchemaApplyCommand(apply=selection)
            | cli_commands.MigrateSchemaReverseCommand(reverse=selection)
        ):
            if selection != plan_id:
                return CommandFailure(
                    DecisionFailureCode.SCHEMA_MIGRATION_INVALID,
                    "The selection does not match the current ledger. Request a fresh schema preview with the same roots.",
                    FailureDetails(
                        observed=(
                            FailureFact("database_path", plan.database_path),
                            FailureFact("plan_id", selection),
                        ),
                        mismatches=(),
                        retry=RetryDisposition.CORRECT_INPUT,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            result = UnchangedSchemaSelection(
                "pinboard-schema-migration/v2",
                plan_id,
                plan.database_path,
                SCHEMA_ID,
                False,
                "unchanged",
                "safe-to-repeat",
                (),
                None,
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)
    write_json(result)
    return 0
