import argparse
import ast
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from queue import Queue
from time import perf_counter
from typing import BinaryIO

import msgspec


class TestTarget(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class TestResult:
    succeeded: bool
    started: float
    finished: float
    output: str


TEST_ROOT = Path(__file__).parent
DEFAULT_JOBS = min(max(os.process_cpu_count() or 1, 1), 8)
MAX_METHODS_PER_TARGET = 3
# These tests manipulate sys.modules and assert what a CLI call loads.
ISOLATED_MODULES = frozenset({"test_architecture_dependencies"})

# Modules whose tests depend on operating-system behavior: file locks, SQLite contention, link and
# path resolution, signals, child processes, shell scripts, Git, or installed plugin entry points.
# CI runs only these on macOS and every module on Linux. Add a module when it exercises such a contract.
PLATFORM_CONTRACT_MODULES = frozenset(
    {
        "test_artifacts",
        "test_attempt_amendments",
        "test_board_views",
        "test_codex_hook",
        "test_contributor_traces",
        "test_design_notes",
        "test_diff_shape",
        "test_dispatch_route_correspondence",
        "test_git_config",
        "test_invocation_capture",
        "test_launcher",
        "test_native_checkpoint_effects",
        "test_planning_mcp",
        "test_plugin_packaging",
        "test_project_export",
        "test_root",
        "test_runner",
        "test_sqlite_concurrency",
        "test_sqlite_store",
        "test_storage_migration",
        "test_verification",
        "test_worktree_preparation",
    }
)


def _positive_jobs(value: str) -> int:
    jobs = int(value)
    if jobs < 1:
        raise argparse.ArgumentTypeError("jobs must be positive")
    return jobs


def _isolated_targets(path: Path) -> tuple[int, tuple[tuple[str, ...], ...]]:
    size = path.stat().st_size
    return size * size, ((),)


def _file_targets(test_root: Path, path: Path) -> tuple[int, tuple[tuple[str, ...], ...]]:
    size = path.stat().st_size
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return size * size, ((),)
    methods = tuple(
        f"{test_root.name}.{path.stem}.{node.name}.{member.name}"
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        for member in node.body
        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_")
    )
    method_count = max(len(methods), 1)
    priority = size * (size // method_count)
    if len(methods) <= MAX_METHODS_PER_TARGET or not (test_root / "__init__.py").is_file():
        return priority, ((),)
    chunk_count = (len(methods) + MAX_METHODS_PER_TARGET - 1) // MAX_METHODS_PER_TARGET
    chunk_size = (len(methods) + chunk_count - 1) // chunk_count
    targets = tuple(methods[index : index + chunk_size] for index in range(0, len(methods), chunk_size))
    return priority, targets


def _python_command(coverage: bool) -> list[str]:
    command = [sys.executable]
    if coverage:
        command.extend(("-m", "coverage", "run", "--parallel-mode"))
    return command


def _run_isolated(path: Path, coverage: bool) -> tuple[bool, str]:
    command = [
        *_python_command(coverage),
        "-m",
        "unittest",
        "discover",
        "-v",
        "-s",
        str(path.parent),
        "-t",
        str(path.parent.parent),
        "-p",
        path.name,
    ]
    result = subprocess.run(command, capture_output=True, check=False, cwd=path.parent.parent, text=True)
    return result.returncode == 0, result.stdout + result.stderr


def _serve_targets() -> int:
    # Named chunks need the same import path that unittest discover sets for whole modules.
    root = str(Path.cwd())
    if root not in sys.path:
        sys.path.insert(0, root)
    # Keep test output, including writes to the original stdout descriptor, off the result pipe.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as responses:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        for line in sys.stdin.buffer:
            target = msgspec.json.decode(line, type=TestTarget)
            path = Path(target.path)
            loader = unittest.TestLoader()
            if target.names:
                suite = loader.loadTestsFromNames(target.names)
            else:
                suite = loader.discover(str(path.parent), pattern=path.name, top_level_dir=str(path.parent.parent))
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            sys.stdout.flush()
            responses.write(msgspec.json.encode(result.wasSuccessful()) + b"\n")
            responses.flush()
    return 0


@dataclass(frozen=True)
class _Worker:
    process: subprocess.Popen[bytes]
    log: BinaryIO

    def run(self, path: Path, names: tuple[str, ...]) -> tuple[bool, str]:
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        start = self.log.tell()
        with suppress(BrokenPipeError):
            stdin.write(msgspec.json.encode(TestTarget(str(path), names)) + b"\n")
            stdin.flush()
        reply = stdout.readline()
        if reply and msgspec.json.decode(reply, type=bool):
            return True, ""
        output = os.pread(self.log.fileno(), self.log.tell() - start, start).decode("utf-8", errors="replace")
        if not reply:
            output += f"Test worker exited with status {self.process.wait()} before reporting a result.\n"
        return False, output


@contextmanager
def _start_worker(test_root: Path, coverage: bool) -> Generator[_Worker]:
    command = [*_python_command(coverage), str(Path(__file__).resolve()), "--worker"]
    with (
        tempfile.TemporaryFile() as log,
        subprocess.Popen(
            command, cwd=test_root.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log
        ) as process,
    ):
        assert process.stdin is not None
        try:
            yield _Worker(process, log)
        finally:
            with suppress(BrokenPipeError):
                process.stdin.close()
        # A worker that died while running a target has already reported that exit.
        if process.returncode is None and (status := process.wait()):
            log.seek(0)
            print(log.read().decode("utf-8", errors="replace"), end="")
            raise RuntimeError(f"Test worker exited with status {status}")


@dataclass
class _WorkerSlot:
    lifetime: ExitStack
    worker: _Worker | None

    def run(self, path: Path, names: tuple[str, ...], coverage: bool) -> tuple[bool, str]:
        if self.worker is None:
            self.worker = self.lifetime.enter_context(_start_worker(path.parent, coverage))
        result = self.worker.run(path, names)
        if self.worker.process.returncode is not None:
            self.lifetime.close()
            self.worker = None
        return result


def _run_target(path: Path, names: tuple[str, ...], coverage: bool, workers: Queue[_WorkerSlot]) -> TestResult:
    started = perf_counter()
    if path.stem in ISOLATED_MODULES:
        succeeded, output = _run_isolated(path, coverage)
    else:
        slot = workers.get()
        try:
            succeeded, output = slot.run(path, names, coverage)
        finally:
            workers.put(slot)
    return TestResult(succeeded, started, perf_counter(), output)


def run(test_root: Path, *, jobs: int, coverage: bool, modules: frozenset[str] | None) -> int:
    test_root = test_root.resolve()
    paths = sorted(test_root.glob("test_*.py"))
    if modules is not None:
        if missing := sorted(modules - {path.stem for path in paths}):
            print(f"Selected test modules are missing from {test_root}: {', '.join(missing)}")
            return 1
        paths = [path for path in paths if path.stem in modules]
    plans = {
        path: _isolated_targets(path) if path.stem in ISOLATED_MODULES else _file_targets(test_root, path)
        for path in paths
    }
    scheduled_paths = sorted(
        paths,
        key=lambda path: (plans[path][0], len(plans[path][1])),
        reverse=True,
    )
    failed = False
    results_by_path: dict[Path, list[TestResult]] = {path: [] for path in paths}
    with ExitStack() as stack:
        workers: Queue[_WorkerSlot] = Queue()
        shared_targets = sum(len(plan[1]) for path, plan in plans.items() if path.stem not in ISOLATED_MODULES)
        for _ in range(min(jobs, shared_targets)):
            workers.put(_WorkerSlot(stack.enter_context(ExitStack()), None))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=jobs))
        futures = {
            executor.submit(_run_target, path, names, coverage, workers): path
            for path in scheduled_paths
            for names in plans[path][1]
        }
        for future in as_completed(futures):
            path = futures[future]
            results = results_by_path[path]
            results.append(future.result())
            if len(results) < len(plans[path][1]):
                continue
            file_failed = any(not result.succeeded for result in results)
            failed |= file_failed
            elapsed = max(result.finished for result in results) - min(result.started for result in results)
            print(f"[{'FAIL' if file_failed else 'PASS'}] {path.name} ({elapsed:.2f}s)", flush=True)
            for result in results:
                if not result.succeeded and result.output:
                    print(result.output, end="" if result.output.endswith("\n") else "\n", flush=True)
    return int(failed)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=_positive_jobs, default=DEFAULT_JOBS)
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument(
        "--platform-contract", action="store_true", help="run only the modules in PLATFORM_CONTRACT_MODULES"
    )
    parser.add_argument("modules", nargs="*", metavar="module", help="test module names or test file paths")
    options = parser.parse_intermixed_args(arguments)
    if options.platform_contract and options.coverage:
        parser.error("--coverage measures the full suite; omit it with --platform-contract")
    if options.modules and (options.platform_contract or options.coverage):
        parser.error("test module selectors cannot be combined with --coverage or --platform-contract")

    modules = PLATFORM_CONTRACT_MODULES if options.platform_contract else None
    if options.modules:
        test_root = TEST_ROOT.resolve()
        available = {path.stem for path in test_root.glob("test_*.py")}
        selected: set[str] = set()
        for selector in options.modules:
            path = Path(selector)
            if path.suffix == ".py":
                resolved = (test_root / path if path.name == selector else path).resolve()
                name = resolved.stem if resolved.parent == test_root else ""
            else:
                name = selector.removeprefix(f"{test_root.name}.")
            if name not in available:
                parser.error(f"unknown test module or file: {selector}")
            selected.add(name)
        modules = frozenset(selected)
    coverage_statuses: list[int] = []
    if options.coverage:
        coverage_statuses.append(subprocess.run([sys.executable, "-m", "coverage", "erase"], check=False).returncode)
    test_status = run(TEST_ROOT, jobs=options.jobs, coverage=options.coverage, modules=modules)
    if options.coverage:
        coverage_statuses.extend(
            subprocess.run([sys.executable, "-m", "coverage", command], check=False).returncode
            for command in ("combine", "report")
        )
    return int(test_status != 0 or any(coverage_statuses))


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    if sys.argv[1:] == ["--worker"]:
        raise SystemExit(_serve_targets())
    raise SystemExit(main())
