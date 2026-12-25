"""Run development checks with independent results and per-run temporary logs.

Commands may build packages, run tests, contact existing package registries and
write their usual reports. This module is outside the installed application.
"""

import argparse
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise
from pathlib import Path
from typing import TextIO, assert_never

from markdown_it import MarkdownIt
from scripts import check_contract_post_init, check_file_size_budget, check_persisted_schemas
from scripts.check_raising_arms import check_production_tree

GUIDE_PARAGRAPH_WORD_LIMIT = 300
GUIDE_FILENAMES = ("ARCHITECTURE.md", "CONTRIBUTING.md", "DESIGN_PRINCIPLES.md", "GUIDE.md", "INSTALL.md", "README.md")
AGENTS_MD_FILENAME = "AGENTS.md"
AGENTS_MD_BYTE_LIMIT = 14_000


class Group(Enum):
    REPO = "verify-repo"
    TYPES = "verify-types"
    TESTS = "verify-tests"
    PACKAGE = "verify-package"
    PLATFORM = "verify-platform"


# verify-platform repeats a subset of verify-tests for macOS CI, so the full local run leaves it out.
ALL_GROUPS = (Group.REPO, Group.TYPES, Group.TESTS, Group.PACKAGE)


@dataclass(frozen=True)
class GroupResult:
    group: Group
    log: Path
    returncode: int
    diagnostic: str


def run_command(command: Sequence[str], root: Path, log: TextIO, stream: bool) -> int:
    heading = f"$ {shlex.join(command)}\n"
    log.write(heading)
    log.flush()
    if stream:
        print(heading, end="", flush=True)
    with subprocess.Popen(
        command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    ) as process:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                log.write(line)
                log.flush()
                if stream:
                    print(line, end="", flush=True)
            return process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise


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


def run_tests(selection: str, root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
    command = ["uv", "run", "--locked", "python", "-m", "tests.runner", selection]
    if jobs is not None:
        command.extend(("--jobs", str(jobs)))
    return run_command(command, root, log, stream)


def verify_group(group: Group, root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
    match group:
        case Group.REPO:
            paragraph_status = check_guide_paragraphs(root, log, stream)
            agents_size_status = check_agents_md_size(root, log, stream)
            arm_status = report_static_check(check_production_tree(root), log, stream)
            post_init_status = report_static_check(check_contract_post_init.check_production_tree(root), log, stream)
            persisted_schema_status = report_static_check(
                check_persisted_schemas.check_production_tree(root), log, stream
            )
            file_size_status = report_static_check(check_file_size_budget.check_repository(root), log, stream)
            status = run_commands(
                (
                    ("uv", "run", "--locked", "python", "-m", "docs.how_it_works.render", "--check"),
                    ("uv", "run", "--locked", "ruff", "format", "--check", "."),
                    ("uv", "run", "--locked", "ruff", "check", "."),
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
                or post_init_status
                or persisted_schema_status
                or file_size_status
            )
        case Group.TYPES:
            return run_command(("scripts/check-types",), root, log, stream)
        case Group.TESTS:
            return run_tests("--coverage", root, log, stream, jobs)
        case Group.PLATFORM:
            return run_tests("--platform-contract", root, log, stream, jobs)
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


def run_group(group: Group, root: Path, log_path: Path, stream: bool, jobs: int | None) -> GroupResult:
    try:
        with log_path.open("w", encoding="utf-8") as log:
            status = verify_group(group, root, log, stream, jobs)
        return GroupResult(group, log_path, status, "")
    except OSError as error:
        return GroupResult(group, log_path, 1, f"Verification could not complete: {error}")


def run(groups: Sequence[Group], root: Path, sequential: bool, jobs: int | None) -> int:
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


def positive_jobs(value: str) -> int:
    jobs = int(value)
    if jobs < 1:
        raise argparse.ArgumentTypeError("jobs must be positive")
    return jobs


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "group", nargs="?", choices=["verify-all", *(group.value for group in Group)], default="verify-all"
    )
    parser.add_argument("--sequential", action="store_true", help="stream group output in order")
    parser.add_argument("--jobs", type=positive_jobs, help="pass the worker count to tests.runner")
    options = parser.parse_args(arguments)
    groups = ALL_GROUPS if options.group == "verify-all" else (Group(options.group),)
    return run(groups, Path(__file__).resolve().parent.parent, options.sequential or len(groups) == 1, options.jobs)


if __name__ == "__main__":
    raise SystemExit(main())
