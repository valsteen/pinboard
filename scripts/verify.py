"""Run development checks with independent results and per-run temporary logs.

Commands may build packages, run tests, contact existing package registries and
write their usual reports. This module is outside the installed application.
"""

import argparse
import ast
import os
import shlex
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from importlib.util import resolve_name
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TextIO, assert_never

from markdown_it import MarkdownIt
from scripts import (
    check_bare_wildcards,
    check_contract_post_init,
    check_file_size_budget,
    check_persisted_schemas,
    ruff_diagnostics,
)
from scripts.check_raising_arms import check_production_tree

GUIDE_PARAGRAPH_WORD_LIMIT = 300
GUIDE_FILENAMES = ("ARCHITECTURE.md", "CONTRIBUTING.md", "DESIGN_PRINCIPLES.md", "GUIDE.md", "INSTALL.md", "README.md")
AGENTS_MD_FILENAME = "AGENTS.md"
AGENTS_MD_BYTE_LIMIT = 14_000
RUFF_CHECK = ("uv", "run", "--locked", "ruff", "check", ".")
RUFF_CHECK_JSON = (*RUFF_CHECK[:-1], "--output-format=json", RUFF_CHECK[-1])


class Group(Enum):
    REPO = "verify-repo"
    TYPES = "verify-types"
    TESTS = "verify-tests"
    PACKAGE = "verify-package"
    PLATFORM = "verify-platform"


# verify-platform repeats a subset of verify-tests for macOS CI, so the full local run leaves it out.
ALL_GROUPS = (Group.REPO, Group.TYPES, Group.TESTS, Group.PACKAGE)

# These paths have build, install or plugin packaging consumers outside the Python import graph.
PACKAGE_INPUTS = frozenset(
    {
        ".python-version",
        "LICENSE",
        "README.md",
        "hooks.json",
        "mcp-claude.json",
        "mcp-codex.json",
        "mcp_config.json",
        "package-lock.json",
        "package.json",
        "pyproject.toml",
        "uv.lock",
        "scripts/pinboard",
        "scripts/prepare-worktree",
        "scripts/validate-metadata.py",
    }
)
PACKAGE_DIRECTORIES = frozenset(
    {".agents", ".antigravity-plugin", ".claude-plugin", ".codex-plugin", "assets", "hooks"}
)
ENVIRONMENT_INPUTS = frozenset({".python-version", "pyproject.toml", "uv.lock"})
PRODUCTION_ROOT = PurePosixPath("src/pinboard")
RENDER_ROOT = PurePosixPath("docs/how_it_works")
PYTHON_ROOTS = (PRODUCTION_ROOT, RENDER_ROOT, PurePosixPath("evals"), PurePosixPath("scripts"), PurePosixPath("tests"))


class LocalGroupAction(Enum):
    SELECT = "select"
    SKIP = "skip"
    EXPLICIT_ONLY = "explicit-only"


@dataclass(frozen=True)
class LocalGroupDecision:
    group: Group
    action: LocalGroupAction
    reason: str


@dataclass(frozen=True)
class LocalTests:
    modules: tuple[str, ...]

    @property
    def value(self) -> str:
        return "local-tests"


type Check = Group | LocalTests


@dataclass(frozen=True)
class GroupResult:
    group: Check
    log: Path
    returncode: int
    diagnostic: str


def write_command_output(output: str, log: TextIO, stream: bool) -> None:
    log.write(output)
    log.flush()
    if stream:
        print(output, end="", flush=True)


def append_ruff_repair_cards(root: Path, log: TextIO, stream: bool) -> None:
    """Use a failed Ruff check's codes for guidance, leaving native diagnostics in the log."""
    try:
        lint = subprocess.run(RUFF_CHECK_JSON, cwd=root, capture_output=True, text=True, errors="replace", check=False)
    except OSError:
        return
    if cards := ruff_diagnostics.render_repair_cards(lint.stdout):
        write_command_output(cards, log, stream)


def run_command(command: Sequence[str], root: Path, log: TextIO, stream: bool) -> int:
    write_command_output(f"$ {shlex.join(command)}\n", log, stream)
    with subprocess.Popen(
        command,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    ) as process:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                write_command_output(line, log, stream)
            status = process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise
    if status and command == RUFF_CHECK:
        append_ruff_repair_cards(root, log, stream)
    return status


def run_commands(commands: Sequence[Sequence[str]], root: Path, log: TextIO, stream: bool) -> int:
    for command in commands:
        if status := run_command(command, root, log, stream):
            return status
    return 0


def guide_paragraphs(parser: MarkdownIt, markdown: str) -> Iterator[tuple[int, int]]:
    """Yield the starting line and whitespace-delimited word count of guide prose blocks."""
    for opening, inline in pairwise(parser.parse(markdown)):
        if opening.type == "paragraph_open":
            assert opening.map is not None and inline.type == "inline"
            yield opening.map[0] + 1, len(inline.content.split())


def check_guide_paragraphs(root: Path, log: TextIO, stream: bool) -> int:
    parser = MarkdownIt("commonmark").enable("table")
    failed = False
    for filename in GUIDE_FILENAMES:
        for line, count in guide_paragraphs(parser, (root / filename).read_text(encoding="utf-8")):
            if count <= GUIDE_PARAGRAPH_WORD_LIMIT:
                continue
            message = (
                f"{filename}:{line}: paragraph has {count} words (limit {GUIDE_PARAGRAPH_WORD_LIMIT}). "
                "Split it into shorter paragraphs."
            )
            log.write(f"{message}\n")
            if stream:
                print(message, flush=True)
            failed = True
    return int(failed)


def check_agents_md_size(root: Path, log: TextIO, stream: bool) -> int:
    size = len((root / AGENTS_MD_FILENAME).read_bytes())
    if size <= AGENTS_MD_BYTE_LIMIT:
        return 0
    message = (
        f"{AGENTS_MD_FILENAME}: {size} UTF-8 bytes (limit {AGENTS_MD_BYTE_LIMIT}). "
        "Trim AGENTS.md to stay within auto-load limits."
    )
    log.write(f"{message}\n")
    if stream:
        print(message, flush=True)
    return 1


def report_static_check(messages: tuple[str, ...], log: TextIO, stream: bool) -> int:
    for message in messages:
        log.write(f"{message}\n")
        if stream:
            print(message, flush=True)
    return int(bool(messages))


def run_tests(selection: Sequence[str], root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
    command = ["uv", "run", "--locked", "python", "-m", "tests.runner", *selection]
    if jobs is not None:
        command.extend(("--jobs", str(jobs)))
    return run_command(command, root, log, stream)


def verify_group(group: Group, root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
    match group:
        case Group.REPO:
            paragraph_status = check_guide_paragraphs(root, log, stream)
            agents_size_status = check_agents_md_size(root, log, stream)
            arm_status = report_static_check(check_production_tree(root), log, stream)
            wildcard_status = report_static_check(check_bare_wildcards.check_production_tree(root), log, stream)
            post_init_status = report_static_check(check_contract_post_init.check_production_tree(root), log, stream)
            persisted_schema_status = report_static_check(
                check_persisted_schemas.check_production_tree(root), log, stream
            )
            file_size_status = report_static_check(check_file_size_budget.check_repository(root), log, stream)
            status = run_commands(
                (
                    ("uv", "run", "--locked", "python", "-m", "docs.how_it_works.render", "--check"),
                    ("uv", "run", "--locked", "ruff", "format", "--check", "."),
                    RUFF_CHECK,
                    ("uv", "run", "--locked", "python", "scripts/validate-metadata.py"),
                    (
                        "npx",
                        "--yes",
                        "@anthropic-ai/claude-code",
                        "plugin",
                        "validate",
                        ".claude-plugin/plugin.json",
                        "--strict",
                    ),
                    ("npx", "--yes", "@anthropic-ai/claude-code", "plugin", "validate", ".", "--strict"),
                    ("npm", "run", "duplication:ci"),
                ),
                root,
                log,
                stream,
            )
            return (
                status
                or paragraph_status
                or agents_size_status
                or arm_status
                or wildcard_status
                or post_init_status
                or persisted_schema_status
                or file_size_status
            )
        case Group.TYPES:
            return run_command(("scripts/check-types",), root, log, stream)
        case Group.TESTS:
            return run_tests(("--coverage",), root, log, stream, jobs)
        case Group.PLATFORM:
            return run_tests(("--platform-contract",), root, log, stream, jobs)
        case Group.PACKAGE:
            with tempfile.TemporaryDirectory(prefix="pinboard-wheel-smoke-") as directory:
                build_directory = Path(directory) / "dist"
                smoke_repository = Path(directory) / "repository"
                smoke_repository.mkdir()
                if status := run_command(
                    ("uv", "build", "--no-sources", "--out-dir", str(build_directory)), root, log, stream
                ):
                    return status
                wheel_options = ("--with", *(str(path) for path in sorted(build_directory.glob("*.whl"))))
                isolated = ("uv", "run", "--isolated", "--no-project", *wheel_options)
                if status := run_commands(
                    (
                        (*isolated, "pinboard", "--version"),
                        (*isolated, "pinboard", "--help"),
                        (*isolated, "python", "-m", "pinboard", "--version"),
                        ("git", "-C", str(smoke_repository), "init"),
                        (*isolated, "pinboard", "--project-root", str(smoke_repository), "init"),
                    ),
                    root,
                    log,
                    stream,
                ):
                    return status
                if not (smoke_repository / ".pinboard/state.sqlite3").is_file():
                    log.write(f"Wheel smoke failed: {smoke_repository}/.pinboard/state.sqlite3 is missing\n")
                    return 1
                return run_command(
                    ("git", "-C", str(smoke_repository), "check-ignore", "-q", ".pinboard/state.sqlite3"),
                    root,
                    log,
                    stream,
                )
        case _ as unreachable:
            assert_never(unreachable)


def run_group(group: Check, root: Path, log_path: Path, stream: bool, jobs: int | None) -> GroupResult:
    try:
        with log_path.open("w", encoding="utf-8") as log:
            if isinstance(group, LocalTests):
                status = run_tests(group.modules, root, log, stream, jobs)
            else:
                status = verify_group(group, root, log, stream, jobs)
        return GroupResult(group, log_path, status, "")
    except OSError as error:
        return GroupResult(group, log_path, 1, f"Verification could not complete: {error}")


def run(groups: Sequence[Check], root: Path, sequential: bool, jobs: int | None) -> int:
    try:
        log_root = Path(tempfile.mkdtemp(prefix="pinboard-verify-"))
    except OSError as error:
        print(f"Verification could not create temporary logs: {error}", file=sys.stderr)
        return 1
    for group in groups:
        print(f"[RUN] {group.value} — log: {log_root / (group.value + '.log')}", flush=True)
    if sequential:
        results = [run_group(group, root, log_root / f"{group.value}.log", True, jobs) for group in groups]
    else:
        with ThreadPoolExecutor(max_workers=len(groups)) as executor:
            futures = [
                executor.submit(run_group, group, root, log_root / f"{group.value}.log", False, jobs)
                for group in groups
            ]
            results = [future.result() for future in futures]
    failed = False
    print("\nVerification results:", flush=True)
    for result in results:
        failed |= result.returncode != 0
        print(
            f"[{'FAIL' if result.returncode else 'PASS'}] {result.group.value} "
            f"(exit {result.returncode}) — log: {result.log}",
            flush=True,
        )
        if result.diagnostic:
            print(result.diagnostic, flush=True)
        if result.returncode and not sequential:
            try:
                with result.log.open(encoding="utf-8") as log:
                    for line in log:
                        print(line, end="", flush=True)
            except OSError as error:
                print(f"Cannot read verification log {result.log}: {error}", flush=True)
    return int(failed)


def changed_paths(root: Path, base_ref: str) -> frozenset[PurePosixPath] | str:
    if not base_ref:
        return "comparison ref is empty"
    # Three-dot diff supplies the committed changes since the merge base. Status adds both
    # working changes and index changes, even when one reverses the other.
    commands = (
        ("diff", "--name-only", "-z", "--no-renames", "--end-of-options", f"{base_ref}...HEAD", "--"),
        ("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"),
    )
    paths: set[PurePosixPath] = set()
    for arguments in commands:
        command = ("git", "--no-optional-locks", *arguments)
        try:
            result = subprocess.run(command, cwd=root, capture_output=True, check=False)
        except OSError as error:
            return f"{shlex.join(command)}: {error}"
        if result.returncode:
            return f"{shlex.join(command)} (exit {result.returncode}): {os.fsdecode(result.stderr).strip()}"
        records = os.fsdecode(result.stdout).split("\0")
        if records[-1] or (arguments[0] == "status" and any(len(row) < 4 or row[2] != " " for row in records[:-1])):
            return f"{shlex.join(command)}: malformed NUL-delimited paths"
        offset = 3 if arguments[0] == "status" else 0
        paths.update(PurePosixPath(row[offset:]) for row in records[:-1])
    return frozenset(paths)


def module_name(path: PurePosixPath) -> str:
    if path.is_relative_to("src"):
        path = path.relative_to("src")
    module = path.parent if path.name == "__init__.py" else path.with_suffix("")
    return ".".join(module.parts)


def project_imports(tree: ast.AST, package: str) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = resolve_name("." * node.level + base, package)
            yield base
            yield from (f"{base}.{alias.name}" for alias in node.names)


def test_dependents(root: Path, changed: frozenset[PurePosixPath]) -> dict[PurePosixPath, set[str]] | str:
    paths = [
        PurePosixPath(path.relative_to(root))
        for directory in PYTHON_ROOTS
        for path in (root / directory).glob("*.py" if str(directory) in {"scripts", "tests"} else "**/*.py")
    ]
    modules = {module_name(path): path for path in paths}
    reverse: dict[str, set[str]] = defaultdict(set)
    for name, path in modules.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        try:
            source = (root / path).read_bytes()
            tree = ast.parse(source, filename=str(path))
            for dependency in project_imports(tree, package):
                if dependency in modules:
                    reverse[dependency].add(name)
        except (OSError, SyntaxError, UnicodeError, ImportError) as error:
            return f"could not resolve imports in {str(path)!r} ({error})"

    tests = {
        name: name.removeprefix("tests.")
        for name, path in modules.items()
        if path.parent == PurePosixPath("tests") and path.name.startswith("test_")
    }
    results: dict[PurePosixPath, set[str]] = {}
    for path in changed:
        seed = module_name(path)
        pending = [seed]
        visited = {seed}
        while pending:
            for dependent in reverse[pending.pop()] - visited:
                pending.append(dependent)
                visited.add(dependent)
        results[path] = {tests[name] for name in visited & tests.keys()}
    return results


def is_package_input(path: PurePosixPath) -> bool:
    return (
        str(path) in PACKAGE_INPUTS
        or path.parts[0] in PACKAGE_DIRECTORIES
        or (path.is_relative_to(PRODUCTION_ROOT) and path.suffix != ".py")
    )


def named_test_consumers(path: PurePosixPath) -> set[str]:
    modules: set[str] = set()
    if is_package_input(path):
        modules.add("test_plugin_packaging")
    if str(path) in ENVIRONMENT_INPUTS | {"scripts/pinboard"}:
        modules.add("test_launcher")
    if str(path) in ENVIRONMENT_INPUTS | {"package.json", "package-lock.json", "scripts/prepare-worktree"}:
        modules.add("test_worktree_preparation")
    if (
        path.parts[0] == "skills"
        or path.is_relative_to(PRODUCTION_ROOT / "instructions")
        or str(path)
        in {
            "docs/pinboard-guidance-classification.json",
            "scripts/generate-instructions.py",
            "scripts/instruction_catalog.py",
        }
    ):
        modules.add("test_instruction_catalog")
    if path.is_relative_to(RENDER_ROOT) or str(path) == "HOW_IT_WORKS.md":
        modules.add("test_how_it_works")
    if path.is_relative_to(PRODUCTION_ROOT / "adapters/sqlite") and path.suffix == ".sql":
        modules.update(("test_predecessor_corpus", "test_storage_migration"))
        if path.name == "schema.sql":
            modules.add("test_sqlite_store")
    if str(path) == "scripts/persisted_schemas_manifest.json":
        modules.add("test_persisted_schema_freeze")
    if str(path) in {".jscpd.json", ".jscpd-exceptions.json"}:
        modules.add("test_duplication_policy")
    if str(path) in {"scripts/check-types", "scripts/file_size_budget_baseline.json"}:
        modules.add("test_verification")
    return modules


def is_python_input(path: PurePosixPath) -> bool:
    return path.suffix == ".py" and any(path.is_relative_to(directory) for directory in PYTHON_ROOTS)


def is_shared_test_input(path: PurePosixPath) -> bool:
    return path.parts[0] == "tests" and (
        path.parent != PurePosixPath("tests") or path.suffix != ".py" or not path.name.startswith("test_")
    )


def widening_reason(root: Path, path: PurePosixPath, has_named_consumer: bool) -> str | None:
    label = repr(str(path))
    if is_shared_test_input(path):
        return f"shared test input {label}"
    if is_python_input(path):
        if not (root / path).is_file():
            return f"removed Python input {label}"
        if path.name == "__init__.py":
            return f"shared package initializer {label}"
    elif not (has_named_consumer or str(path) in (*GUIDE_FILENAMES, AGENTS_MD_FILENAME)):
        return f"unmapped input {label}"
    return None


def local_tests(root: Path, paths: Sequence[PurePosixPath]) -> tuple[LocalTests | None, str]:
    modules: set[str] = set()
    python: dict[PurePosixPath, set[str]] = {}
    for path in paths:
        named = named_test_consumers(path)
        if (reason := widening_reason(root, path, bool(named))) is not None:
            return LocalTests(()), reason
        modules.update(named)
        if is_python_input(path):
            python[path] = named
            if path.is_relative_to(PRODUCTION_ROOT):
                modules.add("test_architecture_dependencies")
    if python:
        dependents = test_dependents(root, frozenset(python))
        if isinstance(dependents, str):
            return LocalTests(()), dependents
        for path, named in python.items():
            affected = dependents[path]
            if not (affected or named):
                return LocalTests(()), f"no test dependency mapped for {str(path)!r}"
            modules.update(affected)
    if modules:
        return LocalTests(tuple(sorted(modules))), "affected test modules"
    return None, "no test consumers for the changed paths"


def local_group_decision(group: Group, paths: Sequence[PurePosixPath], full_suite: bool) -> LocalGroupDecision:
    match group:
        case Group.REPO:
            if paths:
                return LocalGroupDecision(group, LocalGroupAction.SELECT, "repository checks apply to changed paths")
            return LocalGroupDecision(group, LocalGroupAction.SKIP, "no changed paths")
        case Group.TYPES:
            if any(
                is_python_input(path) or str(path) in ENVIRONMENT_INPUTS | {"scripts/check-types"} for path in paths
            ):
                return LocalGroupDecision(
                    group, LocalGroupAction.SELECT, "Python or type-check environment inputs changed"
                )
            if full_suite:
                return LocalGroupDecision(
                    group, LocalGroupAction.SELECT, "local verification widened for the changed inputs"
                )
            return LocalGroupDecision(group, LocalGroupAction.SKIP, "no Python or type-check environment changes")
        case Group.TESTS:
            return LocalGroupDecision(group, LocalGroupAction.EXPLICIT_ONLY, "full coverage is run in CI or on request")
        case Group.PACKAGE:
            if any(is_package_input(path) for path in paths):
                return LocalGroupDecision(group, LocalGroupAction.SELECT, "packaging inputs changed")
            return LocalGroupDecision(group, LocalGroupAction.SKIP, "no packaging inputs changed")
        case Group.PLATFORM:
            return LocalGroupDecision(
                group, LocalGroupAction.EXPLICIT_ONLY, "CI platform subset is selected separately"
            )
        case _ as unreachable:
            assert_never(unreachable)


def verify_changed(root: Path, base_ref: str, sequential: bool, jobs: int | None) -> int:
    changed = changed_paths(root, base_ref)
    if isinstance(changed, str):
        print(f"Cannot determine changed paths for {base_ref!r}: {changed}", file=sys.stderr)
        return 1

    paths = sorted(changed)
    print(f"Changed paths since the merge base with {base_ref!r}, including index and working tree:", flush=True)
    for path in paths:
        print(f"  {str(path)!r}", flush=True)
    if not paths:
        print("  (none)", flush=True)

    tests, reason = local_tests(root, paths)
    full_suite = tests is not None and not tests.modules
    decisions = sorted(
        (local_group_decision(group, paths, full_suite) for group in Group),
        key=lambda decision: decision.action is LocalGroupAction.EXPLICIT_ONLY,
    )
    checks: list[Check] = []
    for decision in decisions:
        selected = decision.action is LocalGroupAction.SELECT
        print(f"[{'SELECT' if selected else 'SKIP'}] {decision.group.value} — {decision.reason}", flush=True)
        if selected:
            checks.append(decision.group)
    if tests is None:
        print(f"[SKIP] local-tests — {reason}", flush=True)
    else:
        selection = ", ".join(tests.modules) if tests.modules else "full suite"
        print(f"[SELECT] {tests.value} — {reason}; {selection}; coverage off", flush=True)
        checks.append(tests)
    return run(checks, root, sequential or len(checks) == 1, jobs) if checks else 0


def positive_jobs(value: str) -> int:
    jobs = int(value)
    if jobs < 1:
        raise argparse.ArgumentTypeError("jobs must be positive")
    return jobs


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "group",
        nargs="?",
        choices=["verify-all", "verify-changed", *(group.value for group in Group)],
        default="verify-all",
    )
    parser.add_argument("base_ref", nargs="?", help="Git comparison ref for verify-changed (default: origin/main)")
    parser.add_argument("--sequential", action="store_true", help="stream group output in order")
    parser.add_argument("--jobs", type=positive_jobs, help="pass the worker count to tests.runner")
    options = parser.parse_intermixed_args(arguments)
    root = Path(__file__).resolve().parent.parent
    if options.group == "verify-changed":
        base_ref = "origin/main" if options.base_ref is None else options.base_ref
        return verify_changed(root, base_ref, options.sequential, options.jobs)
    if options.base_ref is not None:
        parser.error("base_ref is only supported by verify-changed")
    groups = ALL_GROUPS if options.group == "verify-all" else (Group(options.group),)
    return run(groups, root, options.sequential or len(groups) == 1, options.jobs)


if __name__ == "__main__":
    raise SystemExit(main())
