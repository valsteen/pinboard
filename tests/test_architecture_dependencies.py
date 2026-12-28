import ast
import importlib
import io
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Generator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from functools import cache
from importlib.metadata import distribution
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import patch

SOURCE_ROOT = Path(__file__).parents[1] / "src" / "pinboard"
FORBIDDEN_DEPENDENCIES = {
    "domain": ("pinboard.adapters", "pinboard.application", "pinboard.cli", "pinboard.mcp"),
    "application": ("pinboard.adapters", "pinboard.cli", "pinboard.mcp"),
    "adapters": ("pinboard.cli", "pinboard.mcp"),
}
type _FileCacheKey = tuple[Path, int, int]


def _file_cache_key(path: Path) -> _FileCacheKey:
    resolved = path.resolve()
    metadata = resolved.stat()
    return resolved, metadata.st_mtime_ns, metadata.st_size


@cache
def _cached_ast(key: _FileCacheKey) -> ast.Module:
    return ast.parse(key[0].read_text(encoding="utf-8"), filename=str(key[0]))


def _parse_module(path: Path) -> ast.Module:
    return _cached_ast(_file_cache_key(path))


def _package(path: Path, source_root: Path) -> str:
    relative = path.relative_to(source_root)
    return ".".join(("pinboard", *relative.parent.parts))


@cache
def _cached_imports(key: _FileCacheKey, resolved_source_root: Path) -> tuple[str, ...]:
    return _imported_modules(_cached_ast(key), key[0], resolved_source_root)


def _imports(path: Path, source_root: Path = SOURCE_ROOT) -> tuple[str, ...]:
    return _cached_imports(_file_cache_key(path), source_root.resolve())


def _imported_modules(tree: ast.AST, path: Path, source_root: Path) -> tuple[str, ...]:
    modules: list[str] = []
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=names):
                modules.extend(name.name for name in names)
            case ast.ImportFrom(module=module, level=level):
                if level == 0:
                    imported = module
                else:
                    relative_name = "." * level + (module or "")
                    try:
                        imported = resolve_name(relative_name, _package(path, source_root))
                    except ImportError as error:
                        raise ValueError(f"{path}: invalid relative import {relative_name}") from error
                if imported is not None:
                    modules.append(imported)
                    modules.extend(f"{imported}.{name.name}" for name in node.names if name.name != "*")
            case _:
                continue
    return tuple(modules)


def _violations(source_root: Path) -> list[str]:
    violations: list[str] = []
    dependencies: dict[str, tuple[str, ...]] = {}
    for path in sorted(source_root.rglob("*.py")):
        layer = path.relative_to(source_root).parts[0]
        forbidden_prefixes = FORBIDDEN_DEPENDENCIES.get(layer, ())
        module = _package(path, source_root)
        if path.name != "__init__.py":
            module += f".{path.stem}"
        dependencies[module] = _imports(path, source_root)
        violations.extend(
            f"{path.relative_to(source_root)} imports {imported}"
            for imported in dependencies[module]
            if imported.startswith(forbidden_prefixes)
        )
    for owner in ("pinboard.application.history_archives", "pinboard.application.archive_compatibility_v1"):
        paths: list[tuple[str, ...]] = [(owner,)]
        visited: set[str] = set()
        while paths:
            chain = paths.pop()
            current = chain[-1]
            if current in visited:
                continue
            visited.add(current)
            for imported in dependencies.get(current, ()):
                if imported == "pinboard.application.work_brief_views":
                    violations.append(" -> ".join((*chain, imported)))
                elif imported in dependencies:
                    paths.append((*chain, imported))
    return violations


def _package_cycles(package: str, source_root: Path = SOURCE_ROOT) -> tuple[tuple[str, ...], ...]:
    package_root = source_root / package
    modules = {
        f"{_package(path, source_root)}.{path.stem}": path
        for path in package_root.rglob("*.py")
        if path.name != "__init__.py"
    }
    edges = {
        module: tuple(sorted(value for value in _imports(path, source_root) if value in modules))
        for module, path in modules.items()
    }
    cycles: set[tuple[str, ...]] = set()

    def visit(module: str, path: tuple[str, ...]) -> None:
        if module in path:
            cycle = (*path[path.index(module) :], module)
            rotations = tuple((*cycle[index:-1], *cycle[:index]) for index in range(len(cycle) - 1))
            cycles.add(min(rotations))
            return
        for dependency in edges[module]:
            visit(dependency, (*path, module))

    for module in sorted(modules):
        visit(module, ())
    return tuple(sorted(cycles))


def _sqlite_store_constructors(source_root: Path = SOURCE_ROOT) -> tuple[Path, ...]:
    constructors: list[Path] = []
    for path in sorted(source_root.rglob("*.py")):
        tree = _parse_module(path)
        constructors.extend(
            path.relative_to(source_root)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "SQLiteWorkStore"
        )
    return tuple(constructors)


def _sqlite_store_importers(source_root: Path = SOURCE_ROOT) -> tuple[Path, ...]:
    concrete_module = "pinboard.adapters.sqlite.store"
    return tuple(
        path.relative_to(source_root)
        for path in sorted(source_root.rglob("*.py"))
        if concrete_module in _imports(path, source_root)
    )


def _database_location_literals(source_root: Path = SOURCE_ROOT) -> tuple[Path, ...]:
    owners: list[Path] = []
    for path in sorted(source_root.rglob("*.py")):
        tree = _parse_module(path)
        owners.extend(
            path.relative_to(source_root)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == "state.sqlite3"
        )
    return tuple(owners)


@contextmanager
def _fresh_pinboard_modules() -> Generator[None]:
    saved = {
        name: module for name, module in list(sys.modules.items()) if name == "pinboard" or name.startswith("pinboard.")
    }
    for name in saved:
        sys.modules.pop(name, None)
    try:
        yield
    finally:
        for name in [key for key in sys.modules if key == "pinboard" or key.startswith("pinboard.")]:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


def _loaded_pinboard_modules(*prefixes: str) -> list[str]:
    return sorted(
        name for name in sys.modules if any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)
    )


def _create_minimal_git_checkout(checkout: Path, *, initialized_board: bool) -> None:
    (checkout / ".git" / "objects").mkdir(parents=True)
    (checkout / ".git" / "refs").mkdir()
    (checkout / ".git" / "info").mkdir()
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (checkout / ".git" / "info" / "exclude").write_text("/.pinboard/\n", encoding="utf-8")
    if initialized_board:
        (checkout / ".pinboard").mkdir()
        (checkout / ".pinboard" / "state.sqlite3").write_bytes(b"")


def _post_tool_use_stdin(cwd: Path, command: str) -> io.TextIOWrapper:
    payload = json.dumps(
        {
            "cwd": str(cwd),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
    ).encode("utf-8")
    return io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")


class ArchitectureDependencyTest(unittest.TestCase):
    def test_package_exposes_declared_process_entrypoints(self) -> None:
        metadata = tomllib.loads((SOURCE_ROOT.parents[1] / "pyproject.toml").read_text())
        installed = {
            entry.name: entry for entry in distribution("pinboard").entry_points if entry.group == "console_scripts"
        }
        self.assertEqual(metadata["project"]["scripts"], {name: entry.value for name, entry in installed.items()})
        for entry in installed.values():
            self.assertTrue(callable(entry.load()))

        def dependency_names(values: list[str]) -> set[str]:
            return {re.split(r"[<>=!~\[; ]", value, maxsplit=1)[0].lower().replace("_", "-") for value in values}

        self.assertIn("mcp", dependency_names(metadata["project"]["dependencies"]))
        self.assertNotIn("mcp", dependency_names(metadata["dependency-groups"]["dev"]))

    def test_outward_relative_import_cannot_bypass_dependency_direction(self) -> None:
        source_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "src" / "pinboard"
        module = source_root / "application" / "probe.py"
        module.parent.mkdir(parents=True)
        module.write_text("from ..adapters import sqlite\n", encoding="utf-8")

        self.assertIn("application/probe.py imports pinboard.adapters", _violations(source_root))

    def test_archive_identity_cannot_depend_on_views_even_through_a_relative_import(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "pinboard"
            app = source_root / "application"
            app.mkdir(parents=True)
            (app / "history_archives.py").write_text("from .. import helper\n")
            (source_root / "helper.py").write_text("from .application.work_brief_views import brief_limits\n")
            (app / "archive_compatibility_v1.py").write_text("from pinboard.application import work_brief_views\n")
            self.assertCountEqual(
                _violations(source_root),
                [
                    "pinboard.application.history_archives -> pinboard.helper -> pinboard.application.work_brief_views",
                    "pinboard.application.archive_compatibility_v1 -> pinboard.application.work_brief_views",
                ],
            )

    def test_relative_import_beyond_package_root_is_rejected(self) -> None:
        source_root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "src" / "pinboard"
        module = source_root / "application" / "probe.py"
        module.parent.mkdir(parents=True)
        module.write_text("from ...adapters import sqlite\n", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "invalid relative import"):
            _imports(module, source_root)

    def test_production_layers_preserve_inward_dependency_direction(self) -> None:
        self.assertEqual([], _violations(SOURCE_ROOT))

    def test_cli_composition_is_acyclic_and_the_entrypoint_only_routes(self) -> None:
        self.assertEqual([], sorted((SOURCE_ROOT / "interfaces").rglob("*.py")))
        self.assertEqual((), _package_cycles("cli"))
        allowed_non_cli = (
            "pinboard.adapters.files.errors",
            "pinboard.adapters.sqlite.errors",
            "pinboard.domain.errors",
        )
        cli_imports = _imports(SOURCE_ROOT / "cli" / "entrypoint.py")
        outward = {
            value
            for value in cli_imports
            if value.startswith(("pinboard.adapters", "pinboard.application", "pinboard.domain"))
        }
        self.assertEqual(
            set(),
            {
                value
                for value in outward
                if not any(value == allowed or value.startswith(f"{allowed}.") for allowed in allowed_non_cli)
            },
        )

    def test_cli_and_mcp_are_independent_sibling_boundaries(self) -> None:
        cli_imports = tuple(
            imported
            for path in (SOURCE_ROOT / "cli").rglob("*.py")
            for imported in _imports(path)
            if imported.startswith("pinboard.mcp")
        )
        mcp_imports = tuple(
            imported
            for path in (SOURCE_ROOT / "mcp").rglob("*.py")
            for imported in _imports(path)
            if imported.startswith("pinboard.cli")
        )
        self.assertEqual((), cli_imports)
        self.assertEqual((), mcp_imports)
        self.assertEqual((), _package_cycles("mcp"))

    def test_only_migrate_schema_route_imports_migration_packages(self) -> None:
        packages = tuple(
            SOURCE_ROOT / package for package in ("adapters/sqlite/migration", "application/migration", "cli/migration")
        )
        prefixes = tuple(f"{_package(package / '__init__.py', SOURCE_ROOT)}." for package in packages)
        entrypoint = SOURCE_ROOT / "cli/entrypoint.py"
        importers = {
            path.relative_to(SOURCE_ROOT)
            for path in SOURCE_ROOT.rglob("*.py")
            if not any(path.is_relative_to(package) for package in packages)
            if any(f"{imported}.".startswith(prefixes) for imported in _imports(path))
        }
        self.assertEqual({entrypoint.relative_to(SOURCE_ROOT)}, importers)

        tree = _parse_module(entrypoint)
        lazy_imports = [
            node
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.is_lazy == 1 and node.module == "pinboard.cli.migration"
        ]
        self.assertEqual(1, len(lazy_imports), "expected a top-level PEP 810 lazy import of pinboard.cli.migration")
        self.assertEqual(["schema_migration"], [alias.name for alias in lazy_imports[0].names])
        without_lazy_migration = ast.Module(
            body=[node for node in tree.body if node is not lazy_imports[0]],
            type_ignores=list(tree.type_ignores),
        )
        self.assertIn(lazy_imports[0], _parse_module(entrypoint).body)
        self.assertEqual(
            (),
            tuple(
                imported
                for imported in _imported_modules(without_lazy_migration, entrypoint, SOURCE_ROOT)
                if f"{imported}.".startswith(prefixes)
            ),
        )

        from pinboard.cli import entrypoint as cli_entrypoint  # noqa: PLC0415

        lazy_route_modules = (
            "pinboard.cli.code_catalog",
            "pinboard.cli.project_export",
            "pinboard.cli.transitions",
            "pinboard.cli.work_inspection",
            "pinboard.cli.migration",
            "pinboard.cli.migration.schema_migration",
            "pinboard.application.migration.schema_migration",
            "pinboard.adapters.sqlite.migration.schema_migration",
        )
        saved_modules = {
            name: sys.modules.pop(name) for name in list(sys.modules) if name.startswith(lazy_route_modules)
        }
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, cli_entrypoint.main(["tool-contract", "--json"]))
            loaded = [name for name in sys.modules if name.startswith(lazy_route_modules)]
            self.assertEqual([], loaded)
        finally:
            sys.modules.update(saved_modules)

    def test_sqlite_location_and_store_composition_have_one_explicit_owner(self) -> None:
        self.assertEqual((Path("adapters/files/file_io.py"),), _database_location_literals())
        self.assertEqual((Path("cli/work_state_commands.py"), Path("mcp/common.py")), _sqlite_store_importers())
        self.assertEqual((Path("cli/work_state_commands.py"), Path("mcp/common.py")), _sqlite_store_constructors())

    def test_post_tool_use_hook_fast_paths_avoid_eager_layer_imports(self) -> None:
        temp_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sync_checkout = temp_root / "sync-checkout"
        _create_minimal_git_checkout(sync_checkout, initialized_board=True)
        non_matching_forbidden = (
            "pinboard.adapters",
            "pinboard.application",
            "pinboard.domain",
            "pinboard.mcp",
        )
        sync_forbidden = (
            "pinboard.adapters.sqlite",
            "pinboard.adapters.review_operations",
            "pinboard.adapters.files.views",
            "pinboard.adapters.generated_views",
            "pinboard.application.queries",
            "pinboard.application.query_models",
            "pinboard.application.stored_state",
            "pinboard.application.merge_readiness",
            "pinboard.mcp",
        )
        with chdir(temp_root):
            with _fresh_pinboard_modules():
                importlib.import_module("pinboard.hook_reminders")
                self.assertEqual([], _loaded_pinboard_modules(*non_matching_forbidden))

            for command in ("echo ok", "git status --short"):
                with self.subTest(command=command), _fresh_pinboard_modules():
                    hook_reminders = importlib.import_module("pinboard.hook_reminders")
                    stdout = io.StringIO()
                    stderr = io.StringIO()
                    with (
                        patch.object(sys, "argv", ["pinboard-claude-post-tool-use"]),
                        patch.object(sys, "stdin", _post_tool_use_stdin(sync_checkout, command)),
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        code = hook_reminders.post_tool_use_main()
                    self.assertEqual((0, "", ""), (code, stdout.getvalue(), stderr.getvalue()))
                    self.assertEqual([], _loaded_pinboard_modules(*non_matching_forbidden))

            with _fresh_pinboard_modules():
                hook_reminders = importlib.import_module("pinboard.hook_reminders")
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch.object(sys, "argv", ["pinboard-claude-post-tool-use"]),
                    patch.object(sys, "stdin", _post_tool_use_stdin(sync_checkout, "git merge origin/main")),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    code = hook_reminders.post_tool_use_main()
                self.assertEqual((0, ""), (code, stderr.getvalue()))
                rendered = json.loads(stdout.getvalue())
                self.assertIn("Visible Git commands: merge.", rendered["hookSpecificOutput"]["additionalContext"])
                self.assertEqual([], _loaded_pinboard_modules(*sync_forbidden))

    def test_cli_fast_paths_avoid_eager_store_and_model_imports(self) -> None:
        temp_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli_checkout = temp_root / "cli-checkout"
        _create_minimal_git_checkout(cli_checkout, initialized_board=True)
        missing_root = temp_root / "missing-checkout"
        forbidden = (
            "pinboard.adapters.sqlite.store",
            "pinboard.application.ports",
            "pinboard.application.stored_state",
            "pinboard.application.query_models",
            "pinboard.application.work_brief_models",
            "pinboard.domain.decision_models",
            "pinboard.adapters.files.views",
            "pinboard.adapters.generated_views",
            "pinboard.cli.work_views",
        )
        cases: tuple[tuple[str, list[str], bool, int], ...] = (
            ("version", ["--version"], True, 0),
            ("help", ["--help"], True, 0),
            ("parse-rejection-text", ["--unknown-flag"], True, 2),
            ("parse-rejection-json", ["--unknown-flag", "--json"], False, 2),
            ("root", ["root"], False, 0),
            ("missing-project-root", ["--project-root", str(missing_root), "root"], False, 2),
            ("missing-project-root-json", ["--project-root", str(missing_root), "root", "--json"], False, 2),
        )
        base_env = {key: value for key, value in os.environ.items() if key != "PINBOARD_LAUNCHER_PATH"}
        with chdir(cli_checkout):
            for captured in (False, True):
                for label, argv, raises_system_exit, expected_code in cases:
                    env = dict(base_env)
                    if captured:
                        env["PINBOARD_LAUNCHER_PATH"] = "/plugin/scripts/pinboard"
                    with (
                        self.subTest(captured=captured, case=label),
                        patch.dict(os.environ, env, clear=True),
                        _fresh_pinboard_modules(),
                    ):
                        cli_entrypoint = importlib.import_module("pinboard.cli.entrypoint")
                        stdout = io.StringIO()
                        stderr = io.StringIO()
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            if raises_system_exit:
                                with self.assertRaises(SystemExit) as exited:
                                    cli_entrypoint.main(argv)
                                self.assertEqual(expected_code, exited.exception.code)
                            else:
                                self.assertEqual(expected_code, cli_entrypoint.main(argv))
                        self.assertEqual([], _loaded_pinboard_modules(*forbidden))


if __name__ == "__main__":
    unittest.main()
