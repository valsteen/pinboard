"""Static discovery of the installed human and maintenance CLI only."""

from pathlib import Path
from typing import Literal, assert_never, get_args

import msgspec

from pinboard import __version__
from pinboard.cli import cli_commands, cli_parser
from pinboard.cli.cli_output import write_json
from pinboard.cli.errors import CommandFailure, CommandResult
from pinboard.domain.errors import (
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)

type MutationClass = Literal["read-only", "mutates-ledger", "repairs-derived-views"]
type DataScope = Literal["static", "focused", "current-project", "explicit-project-wide"]


class OperationIndexEntry(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    operation_id: str
    mutation_class: MutationClass
    data_scope: DataScope
    detail_selector: str


class ToolContractIndex(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cli-tool-contract/v1"]
    tool_version: str
    operations: tuple[OperationIndexEntry, ...]
    presentation_selectors: tuple[str, ...]


class OperationContract(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cli-tool-operation/v1"]
    operation_id: str
    cli_usage: str
    purpose: str
    mutation_class: MutationClass
    data_scope: DataScope
    permitted_roles: tuple[str, ...]
    required_authority: str
    subject_kind: str
    lifecycle_precondition: str
    input_schema: msgspec.Raw
    success_postcondition: str
    retry_semantics: str


class PresentationContract(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-cli-tool-presentation/v1"]
    presentation: Literal["root", "help", "version"]
    cli_usage: str
    success_postcondition: str


type ToolContractDetail = OperationContract | PresentationContract


def _unknown_selector(supplied: str) -> CommandFailure:
    return CommandFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        f"Unknown installed CLI operation: {supplied}",
        FailureDetails(
            observed=(FailureFact("operation", supplied),),
            mismatches=(FailureMismatch("operation", "selector returned by pinboard tool-contract --json", supplied),),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _encoded_schema(command_type: type[cli_commands.CliCommand]) -> msgspec.Raw:
    def schema_hook(value_type: type) -> dict[str, str]:
        if value_type is Path:
            return {"format": "path", "type": "string"}
        raise TypeError(f"unsupported command input type: {value_type!r}")

    return msgspec.Raw(msgspec.json.encode(msgspec.json.schema(command_type, schema_hook=schema_hook), order="sorted"))


def _operation_contract(command: cli_parser.InstalledCommand) -> OperationContract:  # noqa: C901, PLR0912, PLR0915 - exact installed semantic owner
    match command.command_type.operation_id:
        case "root":
            purpose = "Resolve the source checkout, shared repository, and Pinboard work root."
            mutation: MutationClass = "read-only"
            scope: DataScope = "focused"
            roles = ("observer",)
            authority = "none"
            subject = "repository-roots"
            precondition = "source-checkout-resolvable"
            postcondition = "Return the selected roots without opening project state."
            retry = "safe-to-repeat"
        case "tool-contract":
            purpose = "Discover the installed CLI grammar without opening project state."
            mutation = "read-only"
            scope = "static"
            roles = ("observer",)
            authority = "none"
            subject = "installed-cli"
            precondition = "none"
            postcondition = "Return the current CLI-only index or one exact selected detail."
            retry = "safe-to-repeat"
        case "code-catalog":
            purpose = "Look up installed failure and event codes with generic recovery guidance."
            mutation = "read-only"
            scope = "static"
            roles = ("observer",)
            authority = "none"
            subject = "installed-codes"
            precondition = "none"
            postcondition = "Return the installed code index or one exact code, without opening project state."
            retry = "safe-to-repeat"
        case "status":
            purpose = "Read bounded current work facts."
            mutation = "read-only"
            scope = "current-project"
            roles = ("observer",)
            authority = "none"
            subject = "ledger"
            precondition = "valid-ledger"
            postcondition = "Return current active identities and maintained state counts without changing state."
            retry = "safe-to-repeat"
        case "diagnose":
            purpose = "Read selected configuration, unfinished work, recent receipts, and full validation health."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("observer",)
            authority = "none"
            subject = "ledger"
            precondition = "source-checkout-resolvable"
            postcondition = "Return one project-wide diagnosis without changing authoritative state or generated views."
            retry = "safe-to-repeat"
        case "validate":
            purpose = "Validate authoritative work state and its replaceable projections."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("observer",)
            authority = "none"
            subject = "ledger"
            precondition = "source-checkout-resolvable"
            postcondition = "Return integrity and projection diagnostics without repairing state."
            retry = "safe-to-repeat"
        case "export":
            purpose = "Export one complete tool-neutral project package."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("observer",)
            authority = "none"
            subject = "ledger"
            precondition = "valid-ledger"
            postcondition = (
                "Return verified portable lifecycle, history, and immutable artifact evidence without changing state."
            )
            retry = "safe-to-repeat"
        case "init":
            purpose = "Create or verify an empty current Pinboard work state."
            mutation = "mutates-ledger"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "filesystem-access"
            subject = "work-root"
            precondition = "source-checkout-resolvable"
            postcondition = "Return work_root, resumed state, and optional next guidance; default initialization also owns its exact local Git exclusion."
            retry = "inspect-current-state-before-retry"
        case "migrate-schema":
            purpose = "Preview the exact next supported schema advancement, retained v6-to-v7 upgrade, or current-schema no-op; a v12 ledger with unlabelled holds is refused with the exact subjects to label."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "read-access-and-quiescent-ledger"
            subject = "ledger"
            precondition = "exact-supported-predecessor-or-current-schema-with-no-concurrent-users"
            postcondition = "Return one canonical plan and digest without changing files or Git metadata."
            retry = "safe-to-repeat"
        case "migrate-schema/apply":
            purpose = "Apply or resume only the named schema plan with its exact predecessor backup."
            mutation = "mutates-ledger"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "filesystem-access-and-quiescent-ledger"
            subject = "ledger"
            precondition = "matching-preview-or-persisted-plan-with-unchanged-authoritative-database"
            postcondition = "Retain verified predecessor bytes and atomically advance or restore the selected database."
            retry = "resume-only-the-same-plan-after-inspecting-effects"
        case "migrate-schema/labelled":
            purpose = "Preview the v12-to-v13 step with one hold label file bound to the exact source ledger."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "read-access-and-quiescent-ledger"
            subject = "ledger"
            precondition = "exact-v12-ledger-with-every-live-hold-labelled-or-derivable"
            postcondition = (
                "Return one canonical plan binding the ledger and label digests without changing files or Git metadata."
            )
            retry = "safe-to-repeat"
        case "migrate-schema/labelled-apply":
            purpose = "Apply or resume the named v12-to-v13 plan with the exact label file it was previewed with."
            mutation = "mutates-ledger"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "filesystem-access-and-quiescent-ledger"
            subject = "ledger"
            precondition = "matching-labelled-preview-or-persisted-plan-with-unchanged-authoritative-database"
            postcondition = (
                "Retain the exact v12 backup and label evidence and atomically advance to v13 with every hold named."
            )
            retry = "resume-only-the-same-plan-after-inspecting-effects"
        case "migrate-schema/reverse":
            purpose = "Preview exact predecessor restoration while the selected migrated postimage is unchanged."
            mutation = "read-only"
            scope = "explicit-project-wide"
            roles = ("local-caller",)
            authority = "read-access-to-ledger-plan-and-backup"
            subject = "ledger"
            precondition = "completed-forward-plan-with-unchanged-postimage"
            postcondition = "Return one bound reverse plan without changing files or Git metadata."
            retry = "safe-to-repeat"
        case "close":
            purpose = "Close unstarted work as done or absorbed work as superseded, including preserved paused or blocked attempts."
            mutation = "mutates-ledger"
            scope = "focused"
            roles = ("project",)
            authority = "direct-project-operation-with-task-host-attribution"
            subject = "item"
            precondition = "closable-item"
            postcondition = (
                "Commit exactly one legal close with invoking actor attribution and return its committed revision."
            )
            retry = "inspect-current-state-before-retry"
        case "views/rebuild":
            purpose = "Rebuild replaceable human-readable views from authoritative state."
            mutation = "repairs-derived-views"
            scope = "explicit-project-wide"
            roles = ("observer",)
            authority = "filesystem-access"
            subject = "ledger"
            precondition = "valid-ledger"
            postcondition = (
                "Make declared generated views match current authoritative state without changing that authority."
            )
            retry = "safe-to-repeat"
        case _ as unreachable:
            assert_never(unreachable)
    return OperationContract(
        "pinboard-cli-tool-operation/v1",
        command.operation_id,
        command.cli_usage,
        purpose,
        mutation,
        scope,
        roles,
        authority,
        subject,
        precondition,
        _encoded_schema(command.command_type),
        postcondition,
        retry,
    )


def installed_tool_contract() -> ToolContractIndex:
    commands = cli_parser.installed_commands()
    command_types = tuple(command.command_type for command in commands)
    if len(set(command_types)) != len(command_types) or set(command_types) != set(
        get_args(cli_commands.CliCommand.__value__)
    ):
        raise ValueError("installed parser must select every exact CLI command once")
    operations = tuple(_operation_contract(command) for command in commands)
    return ToolContractIndex(
        "pinboard-cli-tool-contract/v1",
        __version__,
        tuple(
            OperationIndexEntry(
                value.operation_id, value.mutation_class, value.data_scope, f"--operation {value.operation_id}"
            )
            for value in operations
        ),
        ("presentation/root", "presentation/help", "presentation/version"),
    )


def describe_operation(operation_id: str) -> CommandResult[ToolContractDetail]:
    match operation_id:
        case "presentation/root":
            return PresentationContract(
                "pinboard-cli-tool-presentation/v1",
                "root",
                "pinboard",
                "Reject with root usage and exit status 2 before project state.",
            )
        case "presentation/help":
            return PresentationContract(
                "pinboard-cli-tool-presentation/v1",
                "help",
                "pinboard --help",
                "Print installed help and exit successfully before project state.",
            )
        case "presentation/version":
            return PresentationContract(
                "pinboard-cli-tool-presentation/v1",
                "version",
                "pinboard --version",
                "Print installed version and exit successfully before project state.",
            )
        case _:
            selected = tuple(
                command for command in cli_parser.installed_commands() if command.operation_id == operation_id
            )
            if len(selected) != 1:
                return _unknown_selector(operation_id)
            return _operation_contract(selected[0])


def _installed_command(command: cli_commands.CliCommand) -> cli_parser.InstalledCommand:
    selected = tuple(value for value in cli_parser.installed_commands() if type(command) is value.command_type)
    if len(selected) != 1:
        raise ValueError(f"decoded command has no unique installed operation: {type(command).__name__}")
    return selected[0]


def operation_identity(command: cli_commands.CliCommand) -> str:
    return _installed_command(command).operation_id


def operation_mutation_class(command: cli_commands.CliCommand) -> MutationClass:
    """Return the declared mutation class that decides what a failed call may have changed."""
    return _operation_contract(_installed_command(command)).mutation_class


def select_tool_contract(
    command: cli_commands.ToolContractCommand,
) -> CommandResult[ToolContractIndex | ToolContractDetail]:
    return installed_tool_contract() if command.operation is None else describe_operation(command.operation)


def show_tool_contract(command: cli_commands.ToolContractCommand) -> CommandResult[int]:
    selected = select_tool_contract(command)
    if isinstance(selected, CommandFailure):
        return selected
    if command.json:
        write_json(selected)
    else:
        match selected:
            case ToolContractIndex():
                print(f"OK TOOL_CONTRACT operations={len(selected.operations)}")
                print("Use --json for the CLI-only index and a returned selector for exact execution facts.")
                print(cli_parser.AGENT_WORKFLOW_NOTICE)
            case PresentationContract():
                print(f"OK TOOL_CONTRACT_PRESENTATION presentation={selected.presentation}")
                print(f"postcondition={selected.success_postcondition}")
            case OperationContract():
                print(
                    f"OK TOOL_CONTRACT_DETAIL identity={selected.operation_id} mutation_class={selected.mutation_class}"
                )
                print(f"purpose={selected.purpose}")
                print(f"retry_semantics={selected.retry_semantics}")
            case _ as unreachable:
                assert_never(unreachable)
    return 0
