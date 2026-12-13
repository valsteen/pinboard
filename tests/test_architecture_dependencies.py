import ast
import io
import re
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from importlib.metadata import distribution
from importlib.util import resolve_name
from pathlib import Path

SOURCE_ROOT = Path(__file__).parents[1] / "src" / "pinboard"
FORBIDDEN_DEPENDENCIES = {
    "domain": ("pinboard.adapters", "pinboard.application", "pinboard.cli", "pinboard.mcp"),
    "application": ("pinboard.adapters", "pinboard.cli", "pinboard.mcp"),
    "adapters": ("pinboard.cli", "pinboard.mcp"),
}


def _package(path: Path, source_root: Path) -> str:
    relative = path.relative_to(source_root)
    return ".".join(("pinboard", *relative.parent.parts))


def _imports(path: Path, source_root: Path = SOURCE_ROOT) -> tuple[str, ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _imported_modules(tree, path, source_root)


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
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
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
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        owners.extend(
            path.relative_to(source_root)
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == "state.sqlite3"
        )
    return tuple(owners)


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

        tree = ast.parse(entrypoint.read_text(encoding="utf-8"), filename=str(entrypoint))
        lazy_imports = [
            node
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.is_lazy == 1 and node.module == "pinboard.cli.migration"
        ]
        self.assertEqual(1, len(lazy_imports), "expected a top-level PEP 810 lazy import of pinboard.cli.migration")
        self.assertEqual(["schema_migration"], [alias.name for alias in lazy_imports[0].names])
        tree.body.remove(lazy_imports[0])
        self.assertEqual(
            (),
            tuple(
                imported
                for imported in _imported_modules(tree, entrypoint, SOURCE_ROOT)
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


if __name__ == "__main__":
    unittest.main()
