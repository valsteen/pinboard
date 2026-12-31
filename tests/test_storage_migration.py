import contextlib
import hashlib
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.errors import (
    FileIOError,
    FileIOErrorCode,
)
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application.artifacts import NewArtifact
from pinboard.cli.entrypoint import main
from pinboard.domain import work_models
from tests.domain_support import expect_success
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import SQLITE_NOW, JsonObject


class StorageMigrationTests(unittest.TestCase):
    def run_cli(self, project: Path, *arguments: str) -> tuple[int, JsonObject]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(("--project-root", str(project), *arguments, "--json"))
        return code, json.loads(output.getvalue())

    def test_current_schema_routes_verify_exact_selected_root_without_effects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            selected = project / "external-board"
            args = ("--work-root", str(selected))
            self.assertEqual(0, self.run_cli(project, *args, "init")[0])
            database = selected / "state.sqlite3"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                self.assertEqual(0, connection.execute("SELECT count(*) FROM checkpoint_acceptances").fetchone()[0])
            old_plan = selected / "migration" / ("a" * 64 + ".json")
            old_plan.parent.mkdir()
            old_plan.write_text("Old plan bytes must never be opened.")
            backup = old_plan.with_suffix(".v22")
            backup.write_bytes(b"Predecessor recovery evidence")
            before = {path: path.read_bytes() for path in selected.rglob("*") if path.is_file()}

            code, preview = self.run_cli(project, *args, "migrate-schema")
            self.assertEqual(0, code, preview)
            self.assertEqual(
                ("current", "sqlite-v23", False), (preview["status"], preview["authority"], preview["state_changed"])
            )
            plan = preview["plan"]
            assert isinstance(plan, dict)
            self.assertEqual(str(database), plan["database_path"])
            self.assertEqual(hashlib.sha256(before[database]).hexdigest(), plan["source_sha256"])
            plan_id = str(preview["plan_id"])
            for verb in ("--apply", "--reverse"):
                with self.subTest(verb=verb):
                    code, selected_result = self.run_cli(project, *args, "migrate-schema", verb, plan_id)
                    self.assertEqual(0, code, selected_result)
                    self.assertEqual(
                        ("unchanged", [], False),
                        (
                            selected_result["status"],
                            selected_result["changed_surfaces"],
                            selected_result["state_changed"],
                        ),
                    )
                    self.assertIsNone(selected_result["plan"])
                    code, refusal = self.run_cli(project, *args, "migrate-schema", verb, old_plan.stem)
                    self.assertEqual(11, code, refusal)
                    self.assertEqual("SCHEMA_MIGRATION_INVALID", refusal["code"])
                    self.assertEqual([], refusal["changed_surfaces"])
            for options in (("--labels", "label.json"), ("--apply", plan_id, "--labels", "label.json")):
                code, refusal = self.run_cli(project, *args, "migrate-schema", *options)
                self.assertEqual(2, code, refusal)
                self.assertEqual("CLI_ARGUMENT_INVALID", refusal["code"])
            self.assertEqual(before, {path: path.read_bytes() for path in selected.rglob("*") if path.is_file()})
            self.assertFalse((project / ".pinboard").exists())

    def test_current_preview_refuses_uncheckpointed_image_without_touching_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            self.assertEqual(0, self.run_cli(project, "init")[0])
            path = project / ".pinboard" / "state.sqlite3"
            with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as writer:
                self.assertEqual("wal", writer.execute("PRAGMA journal_mode = WAL").fetchone()[0])
                writer.execute("UPDATE project_meta SET revision = revision + 1")
                before = {entry: entry.read_bytes() for entry in path.parent.iterdir() if entry.is_file()}
                code, refusal = self.run_cli(project, "migrate-schema")
                self.assertEqual(12, code, refusal)
                self.assertIn("while", str(refusal["message"]))
                self.assertIn("contains data", str(refusal["message"]))
                self.assertEqual("retry-same-input", refusal["retry"])
                self.assertEqual(before, {entry: entry.read_bytes() for entry in before})
            code, preview = self.run_cli(project, "migrate-schema")
            self.assertEqual(0, code, preview)
            self.assertEqual("current", preview["status"])

    def test_schema_preview_is_read_only_and_stale_apply_rejects_before_effects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            self.assertEqual(0, self.run_cli(project, "init")[0])
            database = project / ".pinboard" / "state.sqlite3"
            exclude = project / ".git" / "info" / "exclude"
            before_exclude = exclude.read_bytes()
            before_database = database.read_bytes()
            schema_plan = self.run_cli(project, "migrate-schema")[1]
            self.assertEqual(before_exclude, exclude.read_bytes())
            self.assertEqual(before_database, database.read_bytes())
            evidence = database.parent / "migration"
            self.assertFalse(evidence.exists())
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE project_meta SET revision = revision + 1")
            changed_database = database.read_bytes()
            code, stale = self.run_cli(project, "migrate-schema", "--apply", str(schema_plan["plan_id"]))
            self.assertEqual(11, code, stale)
            self.assertEqual([], stale["changed_surfaces"])
            self.assertEqual(before_exclude, exclude.read_bytes())
            self.assertEqual(changed_database, database.read_bytes())
            self.assertFalse(evidence.exists())

    def test_default_init_is_idempotent_and_does_not_inspect_other_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            other = project / ".codex" / "pinboard"
            other.mkdir(parents=True)
            retained = other / "state.sqlite3"
            retained.write_bytes(b"unrelated retained state")
            for _ in range(2):
                code, created = self.run_cli(project, "init")
                self.assertEqual(0, code, created)
                self.assertEqual(str(project / ".pinboard"), created["work_root"])
            exclude = project / ".git" / "info" / "exclude"
            self.assertEqual(1, exclude.read_text().splitlines().count("/.pinboard/"))
            self.assertEqual(b"unrelated retained state", retained.read_bytes())
            self.assertFalse(other.is_symlink())

    def test_real_explicit_roots_initialize_reopen_and_publish(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            project = base / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            (project / ".codex").mkdir()
            for selected in (project / ".codex" / "work", base / "external-work"):
                with self.subTest(selected=selected):
                    args = ("--work-root", str(selected))
                    code, created = self.run_cli(project, *args, "init")
                    self.assertEqual(0, code, created)
                    self.assertEqual(str(selected), created["work_root"])
                    roots = resolve_durable_roots(project, selected)
                    publication = ArtifactRepository(roots).prepare(
                        NewArtifact(work_models.ArtifactKind.EVIDENCE, "kept", 1, ".txt", b"immutable")
                    )
                    expect_success(
                        SQLiteWorkStore(roots.database_path).accept_artifact_reference(
                            publication, SQLITE_NOW, ownership=None
                        )
                    )
                    fresh = inspect_state(SQLiteWorkStore(roots.database_path))
                    self.assertEqual(b"immutable", ArtifactRepository(roots).read(fresh.artifact_references[0]))
                    self.assertEqual(0, self.run_cli(project, *args, "status")[0])
            self.assertFalse((project / ".pinboard").exists())

    def test_symlinked_work_roots_and_parents_resolve_canonically_and_publish_and_report_broken_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(["git", "init", "-b", "main", str(project)], check=True, capture_output=True)
            self.assertEqual(0, self.run_cli(project, "init")[0])
            current = resolve_durable_roots(project)
            publication = ArtifactRepository(current).prepare(
                NewArtifact(work_models.ArtifactKind.EVIDENCE, "kept", 1, ".txt", b"immutable")
            )
            expect_success(
                SQLiteWorkStore(current.database_path).accept_artifact_reference(
                    publication, SQLITE_NOW, ownership=None
                )
            )
            reference = inspect_state(SQLiteWorkStore(current.database_path)).artifact_references[0]
            alias = project / ".codex" / "pinboard"
            alias.parent.mkdir()
            alias.symlink_to("../.pinboard", target_is_directory=True)
            selected = resolve_durable_roots(project, alias)
            self.assertEqual(current.work_root, selected.work_root)
            self.assertEqual(0, self.run_cli(project, "--work-root", str(alias), "status")[0])
            self.assertEqual(0, self.run_cli(project, "--work-root", str(alias), "validate")[0])
            self.assertEqual(b"immutable", ArtifactRepository(selected).read(reference))
            second = ArtifactRepository(selected).prepare(
                NewArtifact(work_models.ArtifactKind.EVIDENCE, "new", 1, ".txt", b"new")
            )
            new = expect_success(
                SQLiteWorkStore(selected.database_path).accept_artifact_reference(second, SQLITE_NOW, ownership=None)
            )
            self.assertEqual(b"new", ArtifactRepository(current).read(new.reference))
            self.assertFalse((current.work_root / second.selector).exists())

            linked_parent = project / "linked-parent"
            linked_parent.symlink_to(alias.parent, target_is_directory=True)
            linked_roots = resolve_durable_roots(project, linked_parent / "work")
            self.assertEqual(alias.parent / "work", linked_roots.work_root)
            self.assertEqual(0, self.run_cli(project, "--work-root", str(linked_parent / "work"), "init")[0])

            missing_target = project / "missing-board"
            dangling_alias = project / "dangling-board"
            dangling_alias.symlink_to(missing_target, target_is_directory=True)
            with self.assertRaises(FileIOError) as broken:
                resolve_durable_roots(project, dangling_alias)
            self.assertEqual(FileIOErrorCode.DIRECTORY_VERIFY_FAILED, broken.exception.code)
            self.assertIn(str(dangling_alias), str(broken.exception))
            self.assertIn(str(missing_target), str(broken.exception))
            self.assertIn(
                f"Create {missing_target}, or fix or remove the link {dangling_alias}, then retry.",
                str(broken.exception),
            )

    def test_retired_root_migration_rejects_all_forms_without_effects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            for options in ((), ("--apply", "plan"), ("--reverse", "plan")):
                with self.subTest(options=options):
                    code, failure = self.run_cli(project, "migrate-work-root", *options)
                    self.assertEqual(2, code, failure)
                    self.assertFalse(failure["state_changed"])
                    self.assertEqual([], failure["changed_surfaces"])
            code, failure = self.run_cli(project, "tool-contract", "--operation", "migrate-work-root")
            self.assertEqual(11, code, failure)
            self.assertEqual([], failure["changed_surfaces"])
            self.assertEqual([], list(project.iterdir()))


if __name__ == "__main__":
    unittest.main()
