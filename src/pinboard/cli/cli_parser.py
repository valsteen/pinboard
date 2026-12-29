"""Installed human and maintenance grammar; decoding performs no effects."""

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn, override

import msgspec

from pinboard import __version__
from pinboard.cli import cli_commands
from pinboard.domain import work_models


class _RawCliArguments(argparse.Namespace):
    command_selection: type[cli_commands.CliCommand] | None
    selected_parser: argparse.ArgumentParser | None

    def __init__(self) -> None:
        super().__init__()
        self.command_selection = None
        self.selected_parser = None


@dataclass(frozen=True, slots=True)
class InstalledCommand:
    command_type: type[cli_commands.CliCommand]
    cli_usage: str

    @property
    def operation_id(self) -> str:
        return self.command_type.operation_id


AGENT_WORKFLOW_NOTICE = (
    "This CLI is for human and maintenance commands only. "
    "Coding agents should read the Pinboard skill (pinboard or pinboard-deliver) "
    "and use the connected pinboard MCP tools."
)
ROOT_OPTIONS_NOTICE = "Pass --project-root and --work-root before the subcommand."


def _command_epilog(*, rooted: bool) -> str:
    return f"{ROOT_OPTIONS_NOTICE} {AGENT_WORKFLOW_NOTICE}" if rooted else AGENT_WORKFLOW_NOTICE


class _PinboardArgumentParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        super().error(f"{message}\n{AGENT_WORKFLOW_NOTICE}")


def _add_command_parser(
    subparsers: argparse._SubParsersAction[_PinboardArgumentParser],
    name: str,
    *,
    summary: str,
    rooted: bool,
) -> _PinboardArgumentParser:
    return subparsers.add_parser(
        name,
        help=summary,
        description=summary,
        epilog=_command_epilog(rooted=rooted),
    )


def _select_command(parser: argparse.ArgumentParser, command_type: type[cli_commands.CliCommand]) -> None:
    parser.set_defaults(command_selection=command_type, selected_parser=parser)


def _add_root_selection(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project-root", type=Path, help="Select the exact source checkout.")
    parser.add_argument("--work-root", type=Path)


def build_parser() -> argparse.ArgumentParser:
    parser = _PinboardArgumentParser(
        prog="pinboard",
        description="Inspect and maintain one pinboard (human and maintenance CLI).",
        epilog=AGENT_WORKFLOW_NOTICE,
    )
    parser.add_argument("--version", action="version", version=__version__)
    _add_root_selection(parser)
    commands = parser.add_subparsers(required=True, parser_class=_PinboardArgumentParser)
    root = _add_command_parser(
        commands,
        "root",
        summary="Resolve source checkout, shared repository, and work roots.",
        rooted=True,
    )
    _select_command(root, cli_commands.RootCommand)
    validate = _add_command_parser(
        commands,
        "validate",
        summary="Validate work state without modifying it.",
        rooted=True,
    )
    validate.add_argument("--json", action="store_true")
    _select_command(validate, cli_commands.ValidateCommand)
    status = _add_command_parser(
        commands,
        "status",
        summary="Show bounded current work facts.",
        rooted=True,
    )
    status.add_argument("--json", action="store_true")
    _select_command(status, cli_commands.StatusCommand)
    diagnose = _add_command_parser(
        commands,
        "diagnose",
        summary="Read selected roots, unfinished work, recent receipts, and full validation health.",
        rooted=True,
    )
    diagnose.add_argument("--json", action="store_true", required=True)
    _select_command(diagnose, cli_commands.DiagnoseCommand)
    close = _add_command_parser(
        commands,
        "close",
        summary="Record a terminal decision for live work without an accepted attempt.",
        rooted=True,
    )
    close.add_argument("item_id")
    close.add_argument(
        "--outcome", choices=tuple(outcome.value for outcome in work_models.DirectCloseOutcome), required=True
    )
    close.add_argument("--reason", required=True)
    close.add_argument("--task-id", required=True)
    close.add_argument("--host-id", required=True)
    close.add_argument("--json", action="store_true")
    _select_command(close, cli_commands.CloseCommand)
    tool_contract = _add_command_parser(
        commands,
        "tool-contract",
        summary="Discover installed CLI grammar without project state.",
        rooted=False,
    )
    tool_contract.add_argument("--operation", help="One operation selector returned by the installed index.")
    tool_contract.add_argument("--json", action="store_true")
    _select_command(tool_contract, cli_commands.ToolContractCommand)
    code_catalog = _add_command_parser(
        commands,
        "code-catalog",
        summary="Look up installed failure and event codes without project state.",
        rooted=False,
    )
    code_catalog.add_argument("--code", help="One exact code returned by the installed catalog.")
    code_catalog.add_argument("--json", action="store_true", required=True)
    _select_command(code_catalog, cli_commands.CodeCatalogCommand)
    export = _add_command_parser(
        commands,
        "export",
        summary="Export one complete tool-neutral project package.",
        rooted=True,
    )
    export.add_argument("--json", action="store_true", required=True)
    _select_command(export, cli_commands.ExportCommand)
    initialize = _add_command_parser(
        commands,
        "init",
        summary="Create an empty current SQLite work state.",
        rooted=True,
    )
    initialize.add_argument("--json", action="store_true")
    _select_command(initialize, cli_commands.InitializeCommand)
    migrate_schema = _add_command_parser(
        commands,
        "migrate-schema",
        summary="Advance a verified predecessor ledger explicitly; retained v6 plans still produce v7.",
        rooted=True,
    )
    migrate_schema.add_argument("--json", action="store_true")
    schema_action = migrate_schema.add_mutually_exclusive_group()
    schema_action.add_argument("--apply", metavar="PLAN_ID")
    schema_action.add_argument("--reverse", metavar="FORWARD_PLAN_ID")
    migrate_schema.add_argument("--labels", metavar="LABEL_FILE")
    _select_command(migrate_schema, cli_commands.MigrateSchemaPreviewCommand)
    views = _add_command_parser(
        commands,
        "views",
        summary="Repair generated human-readable views.",
        rooted=True,
    )
    views_commands = views.add_subparsers(required=True, parser_class=_PinboardArgumentParser)
    rebuild = _add_command_parser(
        views_commands,
        "rebuild",
        summary="Rebuild generated Markdown and HTML views from current work state.",
        rooted=True,
    )
    _select_command(rebuild, cli_commands.RebuildViewsCommand)
    return parser


def parse_invocation(argv: Sequence[str] | None = None) -> cli_commands.CliInvocation:
    parser = build_parser()
    raw = parser.parse_args(argv, namespace=_RawCliArguments())
    selected_parser = raw.selected_parser
    command_type = raw.command_selection
    if selected_parser is None or command_type is None:
        parser.error("the selected command has no decoder")
    untyped_values = vars(raw).copy()
    untyped_values.pop("command_selection")
    untyped_values.pop("selected_parser")
    if command_type is cli_commands.MigrateSchemaPreviewCommand:
        apply = untyped_values.pop("apply")
        reverse = untyped_values.pop("reverse")
        labels = untyped_values.pop("labels")
        if labels is not None and reverse is not None:
            selected_parser.error("--labels selects the v12 preview or apply step; a reverse plan takes no labels")
        command_type = (
            cli_commands.MigrateSchemaLabelledApplyCommand
            if apply is not None and labels is not None
            else cli_commands.MigrateSchemaApplyCommand
            if apply is not None
            else cli_commands.MigrateSchemaReverseCommand
            if reverse is not None
            else cli_commands.MigrateSchemaLabelledPreviewCommand
            if labels is not None
            else cli_commands.MigrateSchemaPreviewCommand
        )
        if apply is not None:
            untyped_values["apply"] = apply
        if reverse is not None:
            untyped_values["reverse"] = reverse
        if labels is not None:
            untyped_values["labels"] = labels
    try:
        roots = msgspec.convert(
            {
                "project_root": untyped_values.pop("project_root", None),
                "work_root": untyped_values.pop("work_root", None),
            },
            type=cli_commands.RootSelection,
            strict=True,
        )
        command = msgspec.convert(untyped_values, type=command_type, strict=True)
    except msgspec.ValidationError as error:
        selected_parser.error(str(error))
    return cli_commands.CliInvocation(roots, command)


def installed_commands() -> tuple[InstalledCommand, ...]:
    discovered: list[InstalledCommand] = []
    root_parser = argparse.ArgumentParser(prog="pinboard", add_help=False)
    _add_root_selection(root_parser)
    root_usage = " ".join(root_parser.format_usage().removeprefix("usage: ").split())

    def visit(parser: argparse.ArgumentParser) -> None:
        command_type = parser.get_default("command_selection")
        if command_type is not None:
            leaf_usage = " ".join(parser.format_usage().removeprefix("usage: ").split())
            usage = root_usage + leaf_usage.removeprefix("pinboard")
            if command_type is cli_commands.MigrateSchemaPreviewCommand:
                preview_usage = usage.removesuffix(
                    " [--apply PLAN_ID | --reverse FORWARD_PLAN_ID] [--labels LABEL_FILE]"
                )
                variants: tuple[tuple[type[cli_commands.CliCommand], str], ...] = (
                    (cli_commands.MigrateSchemaPreviewCommand, preview_usage),
                    (cli_commands.MigrateSchemaApplyCommand, preview_usage + " --apply PLAN_ID"),
                    (cli_commands.MigrateSchemaReverseCommand, preview_usage + " --reverse FORWARD_PLAN_ID"),
                    (cli_commands.MigrateSchemaLabelledPreviewCommand, preview_usage + " --labels LABEL_FILE"),
                    (
                        cli_commands.MigrateSchemaLabelledApplyCommand,
                        preview_usage + " --apply PLAN_ID --labels LABEL_FILE",
                    ),
                )
            else:
                variants = ((command_type, usage),)
            discovered.extend(InstalledCommand(variant, variant_usage) for variant, variant_usage in variants)
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for choice in action.choices.items():
                    if isinstance(choice[1], argparse.ArgumentParser):
                        visit(choice[1])

    visit(build_parser())
    return tuple(discovered)
