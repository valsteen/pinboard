"""Installed human-maintenance CLI behavior and exact recovery diagnostics."""

import argparse
import contextlib
import io
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from msgspec.structs import replace as replace_struct

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import persistence as sqlite_persistence
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.database import SCHEMA_VERSION, initialize_database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import stored_state, work_brief_models
from pinboard.application.artifacts import ArtifactPayloadFailure, NewArtifact, VerifiedArtifactContents
from pinboard.application.work_briefs import (
    canonical_work_brief_bytes,
)
from pinboard.cli import cli_parser, work_state_commands
from pinboard.cli.entrypoint import main
from pinboard.domain import authority_models, work_models
from pinboard.domain.identifiers import HostId, LeaseId, TaskId, WorkItemId
from tests.artifact_support import write_revision
from tests.domain_support import expect_success
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import (
    SQLITE_NOW,
    JsonObject,
    JsonValue,
    complete_sqlite_state,
    initialize_store,
)
from tests.work_brief_support import (
    work_a_brief,
)


class CliTest(unittest.TestCase):
    def test_cli_persisted_state_invariant_keeps_traceback(self) -> None:
        invariant = StorageError(StorageErrorCode.INVARIANT_VIOLATION, "stored state is inconsistent")
        with (
            patch("pinboard.cli.work_state_commands.resolve_roots", side_effect=invariant),
            self.assertRaises(StorageError) as raised,
        ):
            self.run_cli("status", "--json")
        self.assertIs(invariant, raised.exception)

    def assert_repository_care_pointer(self, output: str, *, present: bool) -> None:
        expected_count = 1 if present else 0
        for skill in (
            "$investigate-and-plan",
            "$repository-readiness",
            "$slop-cleanup",
            "$maintaining-agent-guidance",
        ):
            self.assertEqual(expected_count, output.count(skill), skill)

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main(arguments)
        return result, stdout.getvalue(), stderr.getvalue()

    def run_json_cli(self, *arguments: str) -> JsonObject:
        result, stdout, stderr = self.run_cli(*arguments, "--json")
        self.assertEqual(0, result, stderr)
        value = json.loads(stdout)
        if not isinstance(value, dict):
            self.fail("CLI JSON result must be an object")
        return value

    def run_git(self, cwd: Path, *arguments: str) -> None:
        subprocess.run(["git", *arguments], cwd=cwd, check=True, text=True, capture_output=True)

    def json_list(self, value: JsonValue) -> list[JsonValue]:
        if not isinstance(value, list):
            self.fail("JSON value must be a list")
        return value

    def json_object(self, value: JsonValue) -> JsonObject:
        if not isinstance(value, dict):
            self.fail("JSON value must be an object")
        return value

    def initialized_state(
        self,
        state: stored_state.StoredWorkState | None = None,
        accepted_brief: work_brief_models.WorkBrief | None = None,
    ) -> tuple[Path, Path, SQLiteWorkStore]:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        if state is not None:
            reference = state.artifact_references[0]
            if reference.selector.endswith(".opaque"):
                value = work_a_brief(project) if accepted_brief is None else accepted_brief
                attempt = state.lifecycle.attempts[0]
                value = replace_struct(
                    value,
                    accepted_scope=work_brief_models.AcceptedScope(
                        attempt.accepted_scope_revision,
                        attempt.accepted_scope_digest,
                    ),
                )
                published = write_revision(
                    roots,
                    NewArtifact(
                        work_models.ArtifactKind.BRIEF, value.attempt_id, 1, ".json", canonical_work_brief_bytes(value)
                    ),
                )
                reference = replace(
                    reference,
                    key=published.key,
                    revision=published.revision,
                    selector=published.selector,
                    content_sha256=published.content_sha256,
                    size_bytes=published.size_bytes,
                )
                state = replace(state, artifact_references=(reference, *state.artifact_references[1:]))
            initialize_store(store, state)
        return project, roots.work_root, store

    def prepared_state(self, expires_at: datetime) -> stored_state.StoredWorkState:
        state = complete_sqlite_state()
        definition = next(
            value for value in state.lifecycle.definition_revisions if value.item_id == WorkItemId("work-c")
        )
        return replace(
            state,
            authority=replace(
                state.authority,
                preparation_counters=(stored_state.PreparationLeaseCounter(WorkItemId("work-c"), 1),),
                preparation_generations=(
                    stored_state.PreparationLeaseGeneration(
                        WorkItemId("work-c"),
                        1,
                        LeaseId("preparation-c"),
                        TaskId("preparer-c"),
                        HostId("studio"),
                    ),
                ),
                preparation_leases=(
                    stored_state.StoredPreparationLease(
                        WorkItemId("work-c"),
                        1,
                        definition.revision,
                        definition.digest,
                        SQLITE_NOW,
                        expires_at,
                        authority_models.PreparationLeaseStatus.ACTIVE,
                    ),
                ),
            ),
        )

    def test_fresh_init_has_one_structured_json_receipt(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = project / ".codex" / "work"
        work.parent.mkdir(exist_ok=True)

        created = self.run_json_cli(
            "--project-root",
            str(project),
            "--work-root",
            str(work),
            "init",
        )

        self.assertEqual("pinboard-work-state-initialized/v1", created["schema"])
        self.assertEqual(str(work), created["work_root"])
        self.assertFalse(created["resumed"])
        self.assertTrue((work / "state.sqlite3").is_file())
        self.assertTrue((work / "views" / "board.md").is_file())
        self.assertFalse((work / "artifacts").exists())
        self.assertEqual(
            ["investigate-and-plan", "repository-readiness", "slop-cleanup", "maintaining-agent-guidance"],
            created["optional_next_skills"],
        )

    def assert_readonly_human_closure(
        self,
        common: tuple[str, ...],
        work: Path,
        store: SQLiteWorkStore,
        permission_work_root: str,
    ) -> None:
        before = inspect_state(store)
        original_open_database = sqlite_store.open_database

        def open_query_only_database(path: Path, mode: OpenMode) -> sqlite3.Connection:
            connection = original_open_database(path, mode)
            if mode == OpenMode.READ_WRITE:
                connection.execute("PRAGMA query_only = ON")
            return connection

        with (
            patch.object(sqlite_persistence, "open_database", side_effect=open_query_only_database),
            patch("pinboard.cli.transitions.datetime") as clock,
        ):
            clock.now.return_value = SQLITE_NOW
            result, stdout, stderr = self.run_cli(
                *common,
                "close",
                "intake-work",
                "--outcome",
                "done",
                "--reason",
                "The accepted intake is complete.",
                "--task-id",
                "project-task",
                "--host-id",
                "studio",
                "--json",
            )

        self.assertEqual(12, result)
        self.assertEqual("", stderr)
        failure = self.json_object(json.loads(stdout))
        self.assertEqual("rejected", failure["status"])
        self.assertEqual("SQLITE_READONLY", failure["code"])
        self.assertFalse(failure["state_changed"])
        self.assertEqual([], failure["changed_surfaces"])
        self.assertEqual("do-not-retry", failure["retry"])
        self.assertEqual(
            {
                "database_path": str(work / "state.sqlite3"),
                "operation": "close",
                "sqlite_error_code": "SQLITE_READONLY",
                "permission_recovery": (
                    "For routine Pinboard commands, select a Codex permission profile extending ':workspace' whose "
                    f"narrow filesystem write rule grants access to '{permission_work_root}', the effective work root "
                    "for this command. A normal checkout uses the relative '.pinboard' rule; a linked worktree "
                    "uses only the resolved absolute shared-repository '.pinboard' directory; an explicit "
                    "'--work-root' uses that exact directory. Remove legacy 'sandbox_mode' and "
                    "'sandbox_workspace_write' settings because they override permission profiles. For fresh default "
                    "initialization, approve the exact 'pinboard init' command once so it can also update "
                    "'.git/info/exclude'; do not grant persistent '.git' access."
                ),
            },
            {
                str(observation["field"]): observation["value"]
                for value in self.json_list(failure["observed"])
                if (observation := self.json_object(value))
            },
        )
        self.assertEqual(before, inspect_state(store))

    def test_readonly_mutation_at_default_root_reports_relative_permission_and_unchanged_ledger(self) -> None:
        project, work, store = self.initialized_state(complete_sqlite_state())

        self.assert_readonly_human_closure(("--project-root", str(project)), work, store, ".pinboard")

    def test_readonly_mutation_at_explicit_work_root_reports_exact_permission_and_unchanged_ledger(self) -> None:
        project, default_work, _store = self.initialized_state(complete_sqlite_state())
        work = project / ".codex" / "custom-pinboard"
        work.parent.mkdir()
        default_work.rename(work)

        self.assert_readonly_human_closure(
            ("--project-root", str(project), "--work-root", str(work)),
            work,
            SQLiteWorkStore(work / "state.sqlite3"),
            str(work),
        )

    def test_readonly_mutation_from_linked_worktree_reports_exact_shared_permission(self) -> None:
        repository, work, store = self.initialized_state(complete_sqlite_state())
        linked = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "linked"
        self.run_git(repository, "init", "-b", "main")
        (repository / "tracked.txt").write_text("initial\n", encoding="utf-8")
        self.run_git(repository, "add", "tracked.txt")
        self.run_git(
            repository,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
        )
        self.run_git(repository, "worktree", "add", "-b", "linked", str(linked))

        self.assert_readonly_human_closure(("--project-root", str(linked)), work, store, str(work))

    def test_first_init_recommends_body_after_prefix_once_when_user_setting_is_absent(self) -> None:
        for label, config_contents in (("missing-config", None), ("other-setting", 'model = "gpt-5"\n')):
            with self.subTest(label=label):
                project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                work = project / ".codex" / "work"
                work.parent.mkdir(exist_ok=True)
                codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                config = codex_home / "config.toml"
                if config_contents is not None:
                    config.write_text(config_contents, encoding="utf-8")
                common = ("--project-root", str(project), "--work-root", str(work), "init")
                with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                    first_result, first_stdout, first_stderr = self.run_cli(*common)
                    second_result, second_stdout, second_stderr = self.run_cli(*common)

                self.assertEqual(0, first_result, first_stderr)
                self.assertEqual(0, second_result, second_stderr)
                self.assertEqual(1, first_stdout.count("model_auto_compact_token_limit_scope"))
                self.assertEqual(1, first_stdout.count("default_tools_approval_mode"))
                self.assertNotIn("default_tools_approval_mode", second_stdout)
                self.assertIn(str(config), first_stdout)
                self.assertNotIn("model_auto_compact_token_limit_scope", second_stdout)
                self.assert_repository_care_pointer(first_stdout, present=True)
                self.assert_repository_care_pointer(second_stdout, present=False)
                if config_contents is None:
                    self.assertFalse(config.exists())
                else:
                    self.assertEqual(config_contents, config.read_text(encoding="utf-8"))

    def test_first_init_always_offers_codex_approval_guidance_in_json(self) -> None:
        compact = 'model_auto_compact_token_limit_scope = "total"\n'
        server = '[plugins."pinboard@pinboard".mcp_servers.pinboard]\n'
        for label, contents, suggest_compaction in (
            ("only-compaction", compact, False),
            ("only-server", server + 'default_tools_approval_mode = "approve"', True),
            ("explicit-prompt", compact + server + 'default_tools_approval_mode = "prompt"', False),
            (
                "tool-only",
                compact + server + 'tools.pinboard_close.approval_mode = "prompt"',
                False,
            ),
            ("invalid", "[", False),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                config = root / "config.toml"
                config.write_text(contents, encoding="utf-8")
                with patch.dict(os.environ, {"CODEX_HOME": str(root)}):
                    result, stdout, stderr = self.run_cli(
                        "--project-root", str(root), "--work-root", str(root / "work"), "init", "--json"
                    )
                self.assertEqual(0, result, stderr)
                advice = json.loads(stdout)["configuration_recommendation"]
                self.assertIn("default_tools_approval_mode", advice)
                self.assertEqual(suggest_compaction, "model_auto_compact_token_limit_scope" in advice)
                self.assertEqual(contents, config.read_text(encoding="utf-8"))

    def test_explicit_non_codex_runtime_omits_only_codex_configuration_advice(self) -> None:
        for runtime in ("claude", "antigravity"):
            with self.subTest(runtime=runtime):
                project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                work = project / ".codex" / "work"
                work.parent.mkdir(exist_ok=True)
                codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

                with patch.dict(os.environ, {"CODEX_HOME": str(codex_home), "PINBOARD_RUNTIME": runtime}):
                    result, stdout, stderr = self.run_cli(
                        "--project-root",
                        str(project),
                        "--work-root",
                        str(work),
                        "init",
                    )

                self.assertEqual(0, result, stderr)
                self.assertNotIn("model_auto_compact_token_limit_scope", stdout)
                self.assertNotIn("default_tools_approval_mode", stdout)
                self.assert_repository_care_pointer(stdout, present=True)
                self.assertTrue((work / "state.sqlite3").is_file())

    def test_first_init_config_recommendation_is_only_about_the_user_default(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project_config = project / ".codex" / "config.toml"
        project_config.parent.mkdir()
        project_contents = 'model_auto_compact_token_limit_scope = "total"\n'
        project_config.write_text(project_contents, encoding="utf-8")
        work = project / ".codex" / "work"
        work.parent.mkdir(exist_ok=True)
        codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            result, stdout, stderr = self.run_cli(
                "--project-root",
                str(project),
                "--work-root",
                str(work),
                "init",
            )

        self.assertEqual(0, result, stderr)
        self.assertIn("model_auto_compact_token_limit_scope", stdout)
        self.assertIn(str(codex_home / "config.toml"), stdout)
        self.assert_repository_care_pointer(stdout, present=True)
        self.assertEqual(project_contents, project_config.read_text(encoding="utf-8"))

    def test_failed_init_does_not_print_optional_guidance(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        invalid_parent = project / "not-a-directory"
        invalid_parent.write_text("occupied", encoding="utf-8")
        codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            result, stdout, stderr = self.run_cli(
                "--project-root",
                str(project),
                "--work-root",
                str(invalid_parent / "work"),
                "init",
            )

        self.assertEqual(12, result)
        self.assertNotIn("model_auto_compact_token_limit_scope", stdout)
        self.assertNotIn("model_auto_compact_token_limit_scope", stderr)
        self.assert_repository_care_pointer(stdout, present=False)
        self.assert_repository_care_pointer(stderr, present=False)

    def test_first_init_omits_config_recommendation_without_reliable_user_setting_absence(self) -> None:
        for label, config_contents in (
            ("total", 'model_auto_compact_token_limit_scope = "total"\n'),
            ("body-after-prefix", 'model_auto_compact_token_limit_scope = "body_after_prefix"\n'),
            ("invalid", "[\n"),
            ("invalid-encoding", b"\xff"),
            ("unreadable", None),
        ):
            with self.subTest(label=label):
                project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                work = project / ".codex" / "work"
                work.parent.mkdir(exist_ok=True)
                codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                config = codex_home / "config.toml"
                if config_contents is None:
                    config.mkdir()
                elif isinstance(config_contents, bytes):
                    config.write_bytes(config_contents)
                else:
                    config.write_text(config_contents, encoding="utf-8")

                with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
                    result, stdout, stderr = self.run_cli(
                        "--project-root",
                        str(project),
                        "--work-root",
                        str(work),
                        "init",
                    )

                self.assertEqual(0, result, stderr)
                self.assertNotIn("model_auto_compact_token_limit_scope", stdout)
                self.assert_repository_care_pointer(stdout, present=True)
                self.assertTrue((work / "state.sqlite3").is_file())

    def test_installed_initialization_samples_its_operation_time_once(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = project / ".codex" / "work"
        work.parent.mkdir(exist_ok=True)
        initialized_at = datetime.now(UTC)

        with patch("pinboard.cli.work_state_commands.datetime") as clock:
            clock.now.return_value = initialized_at
            result, stdout, stderr = self.run_cli(
                "--project-root",
                str(project),
                "--work-root",
                str(work),
                "init",
            )

        self.assertEqual(0, result, stderr)
        self.assertIn("WORK_STATE_INITIALIZED", stdout)
        self.assertEqual(1, clock.now.call_count)
        self.assertEqual(
            initialized_at, inspect_state(SQLiteWorkStore(work / "state.sqlite3")).lifecycle.project.updated_at
        )

    def test_installed_initialization_observes_preparation_expiry_boundary(self) -> None:
        expires_at = SQLITE_NOW + timedelta(minutes=1)
        for label, observed_at, expected_status in (
            ("before", expires_at - timedelta(microseconds=1), "active"),
            ("at", expires_at, "expired"),
            ("after", expires_at + timedelta(microseconds=1), "expired"),
        ):
            with self.subTest(label=label):
                project, work, _store = self.initialized_state(self.prepared_state(expires_at))
                with patch("pinboard.cli.work_state_commands.datetime") as clock:
                    clock.now.return_value = observed_at
                    result, stdout, stderr = self.run_cli(
                        "--project-root",
                        str(project),
                        "--work-root",
                        str(work),
                        "init",
                    )
                self.assertEqual(0, result, stderr)
                self.assertIn("WORK_STATE_INITIALIZED", stdout)
                self.assertEqual(1, clock.now.call_count)
                self.assertIn(
                    f"- Preparation: {expected_status}".encode(),
                    (work / "views" / "items" / "work-c.md").read_bytes(),
                )

    def test_validate_uses_one_snapshot_for_authority_and_projection_diagnostics(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = project / ".codex" / "work"
        work.parent.mkdir(exist_ok=True)
        common = ("--project-root", str(project), "--work-root", str(work))
        initialized, _stdout, stderr = self.run_cli(*common, "init")
        self.assertEqual(0, initialized, stderr)
        original_snapshot = SQLiteWorkStore.read_validation_snapshot
        calls = 0

        def counted(
            store: SQLiteWorkStore,
        ) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure]:
            nonlocal calls
            calls += 1
            return original_snapshot(store)

        with patch.object(SQLiteWorkStore, "read_validation_snapshot", counted):
            result, stdout, stderr = self.run_cli(*common, "validate")

        self.assertEqual(0, result, stderr)
        self.assertIn("OK WORK_STATE_VALID", stdout)
        self.assertEqual(1, calls)

    def test_validate_keeps_its_snapshot_through_a_live_wal_commit(self) -> None:
        project, work, store = self.initialized_state()
        with store.write() as transaction:
            self.assertEqual("wal", transaction.connection.execute("PRAGMA journal_mode").fetchone()[0])
        before = inspect_state(store)
        published = write_revision(
            resolve_durable_roots(project),
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "concurrent-validate", 1, ".txt", b"new evidence"),
        )
        snapshot_started = threading.Event()
        original_read_project = sqlite_state._read_project
        original_read_state = sqlite_state.read_state
        snapshots: list[stored_state.StoredWorkState] = []

        def accept_after_snapshot() -> None:
            if not snapshot_started.wait(5):
                raise AssertionError("Validation never started reading its snapshot.")
            expect_success(store.accept_artifact_reference(published, SQLITE_NOW, None))

        def read_state(connection: sqlite3.Connection) -> stored_state.StoredWorkState:
            snapshot = original_read_state(connection)
            snapshots.append(snapshot)
            return snapshot

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(accept_after_snapshot)

            def read_project_then_wait(connection: sqlite3.Connection) -> stored_state.ProjectRecord:
                record = original_read_project(connection)
                snapshot_started.set()
                writer.result(timeout=5)
                return record

            with (
                patch.object(sqlite_state, "_read_project", side_effect=read_project_then_wait),
                patch.object(sqlite_state, "read_state", side_effect=read_state),
            ):
                code, stdout, stderr = self.run_cli(
                    "--project-root", str(project), "--work-root", str(work), "validate", "--json"
                )
        self.assertEqual(0, code, (stdout, stderr))
        self.assertEqual([before], snapshots)
        after = inspect_state(store)
        self.assertEqual(before.lifecycle.project.revision + 1, after.lifecycle.project.revision)
        self.assertEqual((published.selector,), tuple(reference.selector for reference in after.artifact_references))

    def test_wal_read_without_sidecar_access_reports_exact_export_recovery(self) -> None:
        project, work, store = self.initialized_state()
        with store.write() as transaction:
            self.assertEqual("wal", transaction.connection.execute("PRAGMA journal_mode").fetchone()[0])
        path = work / "state.sqlite3"
        original = path.read_bytes()
        self.assertEqual({"state.sqlite3"}, {entry.name for entry in work.iterdir() if entry.is_file()})
        work.chmod(0o500)
        try:
            if os.access(work, os.W_OK):
                self.skipTest("The current user can write through the directory permission bits.")
            code, stdout, stderr = self.run_cli(
                "--project-root", str(project), "--work-root", str(work), "export", "--json"
            )
        finally:
            work.chmod(0o700)

        self.assertEqual(12, code, (stdout, stderr))
        result = self.json_object(json.loads(stdout))
        self.assertEqual("SQLITE_READONLY", result["code"])
        self.assertEqual("rejected", result["status"])
        self.assertFalse(result["state_changed"])
        self.assertEqual([], result["changed_surfaces"])
        observed = {
            entry["field"]: entry["value"]
            for value in self.json_list(result["observed"])
            if (entry := self.json_object(value))
        }
        self.assertEqual(str(path), observed["database_path"])
        self.assertEqual("SQLITE_READONLY", observed["sqlite_error_code"])
        self.assertIn(f"grants access to '{work}'", str(observed["permission_recovery"]))
        self.assertEqual(original, path.read_bytes())
        self.assertEqual({"state.sqlite3"}, {entry.name for entry in work.iterdir() if entry.is_file()})

    def test_initialization_and_view_rebuild_read_only_declared_projection_facts(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work = project / ".codex" / "work"
        work.parent.mkdir(exist_ok=True)
        common = ("--project-root", str(project), "--work-root", str(work))

        with patch("pinboard.adapters.sqlite.state.read_state", side_effect=AssertionError("complete snapshot used")):
            initialized, _stdout, stderr = self.run_cli(*common, "init")
        self.assertEqual(0, initialized, stderr)

        statements: list[str] = []
        original_open_database = sqlite_store.open_database

        def traced_open_database(path: Path, mode: OpenMode) -> sqlite3.Connection:
            connection = original_open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        with (
            patch("pinboard.adapters.sqlite.state.read_state", side_effect=AssertionError("complete snapshot used")),
            patch("pinboard.adapters.sqlite.store.open_database", side_effect=traced_open_database),
        ):
            rebuilt, _stdout, stderr = self.run_cli(*common, "views", "rebuild")
        self.assertEqual(0, rebuilt, stderr)
        reads = "\n".join(
            statement.lower() for statement in statements if statement.lstrip().lower().startswith("select")
        )
        for excluded in (
            "attempt_lease_generations",
            "preparation_lease_generations",
            "attempt_lease_counters",
            "preparation_lease_counters",
            "work_item_state_counts",
            "proposal_evidence",
            "proposal_freshness",
        ):
            self.assertNotIn(excluded, reads)

    def test_module_entrypoint_delegates_to_cli(self) -> None:
        with patch.object(sys, "argv", ["pinboard", "--version"]), self.assertRaises(SystemExit) as raised:
            runpy.run_module("pinboard.__main__", run_name="__main__")

        self.assertEqual(0, raised.exception.code)

    def test_status_uses_selected_project_facts_without_complete_state(self) -> None:
        project, work, _store = self.initialized_state(complete_sqlite_state())
        with patch("pinboard.adapters.sqlite.state.read_state", side_effect=AssertionError("Complete snapshot used")):
            result = self.run_json_cli("--project-root", str(project), "--work-root", str(work), "status")
        self.assertEqual("12", result["revision"])
        self.assertEqual({"active": 1, "ready": 3, "superseded": 1}, result["counts"])

    def test_diagnose_reports_linked_roots_unfinished_work_recent_receipts_and_read_effects(self) -> None:
        repository, work, _store = self.initialized_state(complete_sqlite_state())
        linked = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "diagnostic-linked"
        self.run_git(repository, "init", "-b", "main")
        (repository / "tracked.txt").write_text("initial\n", encoding="utf-8")
        self.run_git(repository, "add", "tracked.txt")
        self.run_git(repository, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
        self.run_git(repository, "worktree", "add", "-b", "diagnostic", str(linked))
        inspect_state(SQLiteWorkStore(work / "state.sqlite3"))
        before = {str(path.relative_to(work)): path.read_bytes() for path in work.rglob("*") if path.is_file()}

        result, stdout, stderr = self.run_cli(
            "--project-root", str(linked), "--work-root", str(work), "diagnose", "--json"
        )

        self.assertEqual("", stderr)
        self.assertEqual(10, result)  # The fixture deliberately lacks unrelated accepted artifact bytes.
        diagnosis = self.json_object(json.loads(stdout))
        self.assertEqual("pinboard-diagnosis/v1", diagnosis["schema"])
        self.assertEqual(str(linked), diagnosis["source_checkout_root"])
        self.assertEqual(str(repository), diagnosis["shared_repository_root"])
        self.assertEqual(str(work), diagnosis["work_root"])
        self.assertEqual("explicit", diagnosis["work_root_selection"])
        self.assertEqual("unobserved", diagnosis["trace_project_mode"])
        self.assertIn("missing", str(diagnosis["trace_configuration_error"]))
        self.assertEqual(SCHEMA_VERSION, diagnosis["schema_version"])
        self.assertEqual("explicit-project-wide", self.json_object(diagnosis["validation"])["scope"])
        self.assertEqual("invalid", self.json_object(diagnosis["validation"])["status"])
        self.assertEqual(
            [{"attempt_id": "work-a-1", "item_id": "work-a", "state": "active"}],
            self.json_list(diagnosis["unfinished_attempts"]),
        )
        self.assertEqual(["zz-proposal-a"], self.json_list(diagnosis["pending_proposal_ids"]))
        self.assertEqual(10, diagnosis["recent_receipt_limit"])
        self.assertEqual("continue", self.json_object(self.json_list(diagnosis["recent_receipts"])[0])["action_kind"])
        after = {str(path.relative_to(work)): path.read_bytes() for path in work.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_diagnose_reads_project_trace_mode_without_changing_configuration(self) -> None:
        for mode in ("on", "off"):
            with self.subTest(mode=mode):
                project, work, _store = self.initialized_state()
                settings = work / "contributor-traces.config"
                self.run_git(
                    work,
                    "config",
                    "--file",
                    str(settings),
                    "--add",
                    "pinboard.unsafe_persist_exact_pinboard_traces.mode",
                    mode,
                )
                before = settings.read_bytes()
                diagnosis = self.run_json_cli("--project-root", str(project), "--work-root", str(work), "diagnose")
                self.assertEqual(mode, diagnosis["trace_project_mode"])
                self.assertIsNone(diagnosis["trace_configuration_error"])
                self.assertEqual(before, settings.read_bytes())

    def test_diagnose_reports_malformed_trace_configuration_without_changing_it(self) -> None:
        project, work, _store = self.initialized_state()
        settings = work / "contributor-traces.config"
        settings.write_text("[broken\n", encoding="utf-8")
        before = settings.read_bytes()
        diagnosis = self.run_json_cli("--project-root", str(project), "--work-root", str(work), "diagnose")
        self.assertEqual("unobserved", diagnosis["trace_project_mode"])
        self.assertIn(str(settings), str(diagnosis["trace_configuration_error"]))
        self.assertIn("bad config line", str(diagnosis["trace_configuration_error"]))
        self.assertEqual(before, settings.read_bytes())

    def test_diagnose_damaged_ledger_never_reports_valid_health(self) -> None:
        project, work, _store = self.initialized_state()
        with contextlib.closing(sqlite3.connect(work / "state.sqlite3")) as connection, connection:
            connection.execute("UPDATE work_item_state_counts SET item_count = 1 WHERE state = 'active'")
        result, stdout, stderr = self.run_cli(
            "--project-root", str(project), "--work-root", str(work), "diagnose", "--json"
        )
        self.assertEqual("", stderr)
        self.assertEqual(10, result)
        diagnosis = self.json_object(json.loads(stdout))
        self.assertEqual("invalid", self.json_object(diagnosis["validation"])["status"])
        self.assertIsNone(diagnosis["unfinished_attempts"])
        self.assertIsNone(diagnosis["recent_receipts"])

    def test_diagnose_empty_valid_board_reports_full_validation(self) -> None:
        project, work, _store = self.initialized_state()
        diagnosis = self.run_json_cli("--project-root", str(project), "--work-root", str(work), "diagnose")
        self.assertEqual("valid", self.json_object(diagnosis["validation"])["status"])
        self.assertEqual([], self.json_list(diagnosis["unfinished_attempts"]))
        self.assertEqual([], self.json_list(diagnosis["recent_receipts"]))

    def test_status_composes_one_store_and_static_commands_compose_none(self) -> None:
        project, work, _store = self.initialized_state(complete_sqlite_state())
        common = ("--project-root", str(project), "--work-root", str(work))
        with patch.object(work_state_commands, "compose_store", wraps=work_state_commands.compose_store) as compose:
            result, _stdout, stderr = self.run_cli(*common, "status")
        self.assertEqual(0, result, stderr)
        compose.assert_called_once()
        for arguments in (("tool-contract", "--json"), (*common, "root")):
            with (
                self.subTest(arguments=arguments),
                patch.object(
                    work_state_commands, "compose_store", side_effect=AssertionError("Static command composed a store")
                ),
            ):
                result, _stdout, stderr = self.run_cli(*arguments)
            self.assertEqual(0, result, stderr)
        for arguments in (("--help",), ("--version",)):
            with (
                self.subTest(arguments=arguments),
                patch.object(
                    work_state_commands, "compose_store", side_effect=AssertionError("Static command composed a store")
                ),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as raised,
            ):
                main(arguments)
            self.assertEqual(0, raised.exception.code)

    def test_top_level_and_subcommand_help_redirect_and_show_root_placement(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as raised:
            main(("--help",))
        self.assertEqual(0, raised.exception.code)
        top_help = " ".join(stdout.getvalue().split())
        self.assertIn("human and maintenance CLI", top_help)
        self.assertIn(cli_parser.AGENT_WORKFLOW_NOTICE, top_help)

        visited: list[tuple[str, ...]] = []
        static_paths = {("tool-contract",), ("code-catalog",)}

        def walk(parser: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for name, child in action.choices.items():
                        if isinstance(child, argparse.ArgumentParser):
                            path = (*prefix, name)
                            visited.append(path)
                            walk(child, path)

        walk(cli_parser.build_parser(), ())
        self.assertIn(("views",), visited)
        self.assertIn(("views", "rebuild"), visited)
        for path in visited:
            with self.subTest(command=" ".join(path)):
                help_out = io.StringIO()
                with contextlib.redirect_stdout(help_out), self.assertRaises(SystemExit) as exited:
                    main((*path, "--help"))
                self.assertEqual(0, exited.exception.code)
                rendered = " ".join(help_out.getvalue().split())
                self.assertIn(cli_parser.AGENT_WORKFLOW_NOTICE, rendered)
                parser_node = cli_parser.build_parser()
                for segment in path:
                    subparser_action = next(
                        action for action in parser_node._actions if isinstance(action, argparse._SubParsersAction)
                    )
                    next_node = subparser_action.choices[segment]
                    assert isinstance(next_node, argparse.ArgumentParser)
                    parser_node = next_node
                assert parser_node.description is not None and parser_node.description.strip()
                self.assertIn(" ".join(parser_node.description.split()), rendered)
                if path in static_paths:
                    self.assertNotIn(cli_parser.ROOT_OPTIONS_NOTICE, rendered)
                    self.assertNotIn("--project-root", rendered)
                    self.assertNotIn("--work-root", rendered)
                else:
                    self.assertIn(cli_parser.ROOT_OPTIONS_NOTICE, rendered)

    def test_bare_pinboard_redirects_in_text_and_json_errors(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            main(())
        self.assertEqual(2, exited.exception.code)
        self.assertIn(cli_parser.AGENT_WORKFLOW_NOTICE, stderr.getvalue())

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(("--json",))
        self.assertEqual(2, code)
        rejection = json.loads(stdout.getvalue())
        self.assertEqual("CLI_ARGUMENT_INVALID", rejection["code"])
        self.assertIn(cli_parser.AGENT_WORKFLOW_NOTICE, rejection["message"])


if __name__ == "__main__":
    unittest.main()
