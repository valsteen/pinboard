"""Contributor trace opt-in at the normal launcher and MCP boundaries."""

import asyncio
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import MutableMapping
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Never
from unittest.mock import patch

from mcp import Client
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp_types import CallToolResult

from pinboard.adapters.files import contributor_traces, git_config, setting_resolution
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode, ImmutableFilePublishedError
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.setting_resolution import SettingResolutionError
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.cli import entrypoint
from pinboard.mcp import common, contracts, execution, server
from pinboard.mcp.contracts import JsonValue
from tests.native_support import native_tools
from tests.support import SQLITE_NOW, complete_sqlite_state, initialize_store

ROOT = Path(__file__).resolve().parent.parent


class ContributorTraceTest(unittest.TestCase):
    def preflight_result(self, project: Path, work_root: Path) -> dict[str, JsonValue]:
        def forbidden_callback(_token: execution.CancellationToken) -> Never:
            raise AssertionError("The target callback ran after trace preflight failed.")

        async def run() -> dict[str, JsonValue]:
            executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
            try:
                return await execution._run_request(
                    executor,
                    execution.Diagnostics(io.StringIO(), event_limit=10, line_limit=300),
                    1,
                    server.ITEM_STATUS_TOOL,
                    str(project),
                    forbidden_callback,
                    arguments={
                        "request": {
                            "project_root": str(project),
                            "work_root": str(work_root),
                            "operation": "item",
                            "item_id": "one",
                        }
                    },
                    capture=execution.AutomaticCapture(common.select_capture_item),
                )
            finally:
                executor.shutdown()

        return asyncio.run(run())

    def project(self, temporary: Path) -> tuple[Path, Path]:
        primary = temporary / "project"
        primary.mkdir()
        subprocess.run(["git", "init", "-q", str(primary)], check=True)
        (primary / ".pinboard").mkdir()
        with (primary / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("/.pinboard/\n")
        subprocess.run(
            [
                "git",
                "-C",
                str(primary),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "base",
            ],
            check=True,
        )
        worktree = temporary / "worktree"
        subprocess.run(["git", "-C", str(primary), "worktree", "add", "-q", str(worktree)], check=True)
        return primary, worktree

    def settings(self, project: Path, project_mode: str, overrides: dict[str, str]) -> None:
        path = project / ".pinboard" / contributor_traces.SETTINGS_NAME
        path.write_text(
            '[pinboard "unsafe_persist_exact_pinboard_traces"]\n'
            f"\tmode = {project_mode}\n"
            + "".join(f'[item "{item}"]\n\tmode = {mode}\n' for item, mode in overrides.items()),
            encoding="utf-8",
        )

    def choose(self, project: Path, item_id: str | None) -> Path | None:
        state = contributor_traces.read_project_trace_settings(project, None)
        assert state is not None
        return contributor_traces.automatic_trace_directory(state[0], state[1].value, item_id)

    def select_cli(self, *arguments: str) -> Path | None:
        return contributor_traces.select_cli_trace(contributor_traces.cli_trace_selection(arguments))

    def launch(self, *arguments: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
        """Run the source launcher, whose prepared `.venv` route performs automatic CLI capture in Python."""
        return subprocess.run(
            [str(ROOT / "scripts" / "pinboard"), *arguments], capture_output=True, check=False, cwd=cwd
        )

    def run_injected(self, *arguments: str, environment: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        """Run the CLI entry as the launcher would, with the injected target from `tests.cli_capture_support`."""
        return subprocess.run(
            [sys.executable, "-m", "tests.cli_capture_support", *arguments],
            capture_output=True,
            check=False,
            cwd=ROOT,
            env={**os.environ, "PINBOARD_LAUNCHER_PATH": "/plugin/scripts/pinboard", **environment},
        )

    def age(self, paths: tuple[Path, ...]) -> None:
        """Give existing traces fixed old modification times, ordered by position."""
        for index, path in enumerate(paths):
            os.utime(path, (1_000_000 + index, 1_000_000 + index))

    def test_cli_selection_uses_current_mode_and_launcher_calls_retain_the_newest_traces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.choose(primary, None)
            self.settings(primary, "off", {"one": "on"})
            arguments = ("--project-root", str(worktree), "--work-root", str(primary / ".pinboard"), "close", "one")
            selected = self.select_cli(*arguments)
            assert selected is not None
            self.assertEqual((primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY).resolve(), selected.parent)
            self.assertIsNone(self.select_cli("--project-root", str(worktree), "root"))
            self.assertIsNone(self.select_cli("--project-root", str(worktree), "close"))
            self.assertIsNone(self.select_cli("--project-root", str(worktree), "close", "two"))
            self.settings(primary, "on", {"one": "inherit"})
            with patch.object(Path, "cwd", return_value=worktree):
                self.assertIsNotNone(self.select_cli("root"))
            old = tuple(selected.parent / f"pinboard-auto-cli-{index:04}.json" for index in range(103))
            for path in old:
                path.write_bytes(b"x")
            self.age(old)
            traced = self.launch("root", cwd=worktree)
            self.assertEqual(0, traced.returncode, traced.stderr)
            retained = set(selected.parent.glob("pinboard-auto-*.json"))
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(retained))
            [published] = retained - set(old)
            self.assertEqual(traced.stdout, bytes.fromhex(json.loads(published.read_bytes())["stdout"]["data"]))
            self.settings(primary, "off", {})
            self.assertEqual(0, self.launch("--project-root", str(primary), "root", cwd=Path(temporary)).returncode)
            self.assertEqual(retained, set(selected.parent.glob("pinboard-auto-*.json")))
            with patch.object(Path, "cwd", return_value=Path(temporary)):
                self.assertIsNone(self.select_cli())

    def test_uninitialized_unignored_and_malformed_local_settings_are_not_silent_opt_ins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.assertIsNone(contributor_traces.read_project_trace_settings(directory, None))
            project = directory / "unignored"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            self.assertIsNone(contributor_traces.read_project_trace_settings(project, None))
            (project / ".pinboard").mkdir()
            self.assertIsNone(contributor_traces.read_project_trace_settings(project, None))
            settings = project / ".pinboard" / contributor_traces.SETTINGS_NAME
            settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n')
            with self.assertRaisesRegex(ValueError, "Git-ignored"):
                contributor_traces.read_project_trace_settings(project, None)
            primary, _ = self.project(directory)
            self.choose(primary, None)
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            settings.write_text("{}")
            with self.assertRaises(SettingResolutionError) as failed:
                contributor_traces.read_project_trace_settings(primary, None)
            self.assertIsInstance(failed.exception.cause, git_config.ReadFailed)
            settings.unlink()
            settings.symlink_to(project / ".pinboard" / contributor_traces.SETTINGS_NAME)
            linked_state = contributor_traces.read_project_trace_settings(primary, None)
            self.assertIsNotNone(linked_state)
            assert linked_state is not None
            self.assertEqual("on", linked_state[1].value.unsafe_persist_exact_pinboard_traces)
            settings.unlink()
            settings.symlink_to(project / ".pinboard", target_is_directory=True)
            with self.assertRaises(SettingResolutionError) as non_regular_link:
                contributor_traces.read_project_trace_settings(primary, None)
            self.assertEqual(settings.parent.resolve() / settings.name, non_regular_link.exception.resource)
            self.assertIsInstance(non_regular_link.exception.cause, setting_resolution.UnusableLinkTarget)

    def test_ignored_setting_alone_cannot_enable_git_visible_traces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            (primary / ".git" / "info" / "exclude").write_text("/.pinboard/contributor-traces.config\n")
            self.settings(primary, "on", {})
            result = subprocess.run(
                [str(ROOT / "scripts" / "pinboard"), "--project-root", str(primary), "root"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(64, result.returncode)
            self.assertEqual(b"", result.stdout)
            self.assertFalse((primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY).exists())

    def test_first_use_race_accepts_only_an_already_published_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            setting_path = primary / ".pinboard" / contributor_traces.SETTINGS_NAME

            def concurrent_writer(path: Path, _content: bytes) -> None:
                path.write_bytes(b'[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n')
                raise FileIOError(FileIOErrorCode.FILE_ALREADY_EXISTS, "created by another caller")

            with patch.object(setting_resolution, "create_immutable", side_effect=concurrent_writer):
                state = contributor_traces.read_project_trace_settings(primary, None)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual("on", state[1].value.unsafe_persist_exact_pinboard_traces)
            setting_path.unlink()
            with (
                patch.object(
                    setting_resolution,
                    "create_immutable",
                    side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "publication failed"),
                ),
                self.assertRaises(SettingResolutionError),
            ):
                contributor_traces.read_project_trace_settings(primary, None)

    def test_missing_project_mode_preserves_item_override_in_both_readers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            original = '[item "one"]\n\tmode = on\n'
            settings.write_text(original)
            state = contributor_traces.read_project_trace_settings(primary, None)
            assert state is not None
            self.assertEqual("off", state[1].value.unsafe_persist_exact_pinboard_traces)
            self.assertEqual({"one": "on"}, state[1].value.item_overrides)
            self.assertNotIsInstance(state[1].value.item_overrides, MutableMapping)
            self.assertEqual(("none", "acknowledged"), (state[1].effects.file_creation, state[1].effects.key_write))
            self.assertIn(original, settings.read_text())
            settings.write_text(original)

            result = self.launch("--project-root", str(worktree), "close", "one", cwd=Path(temporary))
            self.assertEqual(2, result.returncode)
            [trace] = tuple(
                (primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY).glob("pinboard-auto-cli-*.json")
            )
            self.assertEqual(2, json.loads(trace.read_bytes())["exit_status"])
            state = contributor_traces.read_project_trace_settings(primary, None)
            assert state is not None
            self.assertEqual("off", state[1].value.unsafe_persist_exact_pinboard_traces)
            self.assertEqual({"one": "on"}, state[1].value.item_overrides)
            self.assertEqual(("none", "none"), (state[1].effects.file_creation, state[1].effects.key_write))

            invalid = "[unknown]\n\tmode = on\n" + original
            settings.write_text(invalid)
            with self.assertRaisesRegex(ValueError, "unknown key"):
                contributor_traces.read_project_trace_settings(primary, None)
            rejected = self.launch("--project-root", str(worktree), "close", "one", cwd=Path(temporary))
            self.assertEqual(64, rejected.returncode)
            self.assertEqual(invalid, settings.read_text())

    def test_missing_mode_rechecks_another_initializer_or_explicit_choice(self) -> None:
        for writer in ("python", "launcher", "explicit"):
            with self.subTest(writer=writer):
                self._assert_missing_mode_rechecks(writer)

    def _assert_missing_mode_rechecks(self, writer: str) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            settings.write_text('[item "one"]\n\tmode = on\n')
            original_decode = contributor_traces._decode_settings
            observed = False

            def stale_observation(
                path: Path,
            ) -> contributor_traces.ContributorTraceSettings | git_config.ReadFailed | None:
                nonlocal observed
                value = original_decode(path)
                if not observed and value is None:
                    observed = True
                    if writer == "python":
                        contributor_traces.read_project_trace_settings(primary, None)
                    elif writer == "launcher":
                        result = self.launch("--project-root", str(primary), "root", cwd=Path(temporary))
                        self.assertEqual(0, result.returncode, result.stderr)
                    else:
                        self.assertIsInstance(
                            git_config.add(path, "pinboard.unsafe_persist_exact_pinboard_traces.mode", "on"),
                            git_config.WriteAcknowledged,
                        )
                return value

            with patch.object(contributor_traces, "_decode_settings", side_effect=stale_observation):
                state = contributor_traces.read_project_trace_settings(primary, None)
            assert state is not None
            self.assertEqual(
                "on" if writer == "explicit" else "off", state[1].value.unsafe_persist_exact_pinboard_traces
            )
            self.assertEqual({"one": "on"}, state[1].value.item_overrides)
            self.assertEqual("none", state[1].effects.key_write)
            listed = git_config.list_entries(settings)
            assert isinstance(listed, git_config.Entries)
            self.assertEqual(2, len(listed.entries))

    def test_settings_lock_rejects_overlapping_python_launcher_and_git_edits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            original = '[item "one"]\n\tmode = on\n'
            settings.write_text(original)
            real_add = git_config.add

            def overlapping_edit(
                path: Path,
                key: str,
                value: str,
            ) -> git_config.WriteAcknowledged | git_config.WriteUnconfirmed:
                self.assertEqual(f"{settings.name}.lock", path.name)
                rejected = self.preflight_result(worktree, work_root)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertFalse(rejected["target_ran"])
                self.assertEqual("retry-same-input", rejected["retry"])
                self.assertIn(".lock", str(rejected["resource"]))
                self.assertIn("If no edit is in progress", str(rejected["repair"]))
                self.assertIn("report it to the human, who can remove it", str(rejected["repair"]))
                launched = self.launch("--project-root", str(worktree), "root", cwd=Path(temporary))
                self.assertEqual(64, launched.returncode)
                self.assertEqual(b"", launched.stdout)
                self.assertIn(b"Wait for the settings edit", launched.stderr)
                self.assertIsInstance(real_add(settings, key, "on"), git_config.WriteUnconfirmed)
                self.assertEqual(original, settings.read_text())
                return real_add(path, key, value)

            with patch.object(git_config, "add", side_effect=overlapping_edit):
                state = contributor_traces.read_project_trace_settings(primary, None)
            assert state is not None
            self.assertEqual("off", state[1].value.unsafe_persist_exact_pinboard_traces)
            self.assertEqual({"one": "on"}, state[1].value.item_overrides)
            self.assertEqual("acknowledged", state[1].effects.key_write)
            self.assertFalse(settings.with_name(f"{settings.name}.lock").exists())
            reread = contributor_traces.read_project_trace_settings(worktree, None)
            assert reread is not None
            self.assertEqual(state[1].value, reread[1].value)
            self.assertEqual("none", reread[1].effects.key_write)

    def test_published_settings_leave_the_next_writers_lock_owned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.write_text('[item "one"]\n\tmode = off\n')
            lock = settings.with_name(f"{settings.name}.lock")
            real_replace = Path.replace

            def publish_then_stage_next(path: Path, target: str | Path) -> Path:
                published = real_replace(path, target)
                if path == lock.resolve():
                    with lock.open("xb") as staged:
                        staged.write(settings.read_bytes())
                    self.assertIsInstance(git_config.add(lock, "item.two.mode", "on"), git_config.WriteAcknowledged)
                return published

            with patch.object(Path, "replace", publish_then_stage_next):
                resolution = contributor_traces.read_project_trace_settings(worktree, work_root)
            assert resolution is not None
            self.assertEqual("acknowledged", resolution[1].effects.key_write)
            self.assertTrue(lock.exists(), "Publication cleanup removed the next writer's lock")
            self.assertIsInstance(git_config.add(settings, "item.third.mode", "on"), git_config.WriteUnconfirmed)
            real_replace(lock, settings)
            fresh = contributor_traces.read_project_trace_settings(worktree, work_root)
            assert fresh is not None
            self.assertEqual("off", fresh[1].value.unsafe_persist_exact_pinboard_traces)
            self.assertEqual({"one": "off", "two": "on"}, fresh[1].value.item_overrides)

    def test_existing_off_needs_only_read_access_and_missing_mode_names_write_denial(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            for mode in ("off", None, "duplicate"):
                with self.subTest(mode=mode):
                    settings.write_text(
                        '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n'
                        + ("\tmode = on\n" if mode == "duplicate" else "")
                        if mode
                        else ""
                    )
                    original = settings.read_bytes()
                    work_root.chmod(0o500)
                    try:
                        launched = self.launch("--project-root", str(worktree), "root", cwd=Path(temporary))
                        if mode == "off":
                            self.assertEqual(0, launched.returncode, launched.stderr.decode())
                            self.assertEqual(str(work_root.resolve()), json.loads(launched.stdout)["work_root"])
                            resolution = contributor_traces.read_project_trace_settings(worktree, work_root)
                            assert resolution is not None
                            self.assertEqual("none", resolution[1].effects.key_write)
                        elif mode is None:
                            self.assertEqual(64, launched.returncode)
                            self.assertEqual(b"", launched.stdout)
                            self.assertIn(b"write access", launched.stderr)
                            self.assertNotIn(b"Wait for the settings edit", launched.stderr)
                        else:
                            self.assertEqual(64, launched.returncode)
                            self.assertEqual(b"", launched.stdout)
                            self.assertNotIn(b"write access", launched.stderr)
                        self.assertEqual(original, settings.read_bytes())
                        self.assertFalse(settings.with_name(f"{settings.name}.lock").exists())
                        self.assertFalse((work_root / contributor_traces.TRACE_DIRECTORY).exists())
                    finally:
                        work_root.chmod(0o700)

    def test_preflight_names_initialization_lock_write_denial(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.touch()
            work_root.chmod(0o500)
            try:
                rejected = self.preflight_result(worktree, work_root)
                self.assertEqual(str(settings.resolve().with_name(f"{settings.name}.lock")), rejected["resource"])
                self.assertIn(f"Grant write access to {work_root.resolve()}", str(rejected["repair"]))
                self.assertNotIn("read access", str(rejected["repair"]))
                self.assertEqual("retry-same-input", rejected["retry"])
                self.assertEqual("unchanged", rejected["effect"])
                self.assertFalse(rejected["target_ran"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual([], rejected["changed_surfaces"])
                self.assertEqual("none", rejected["settings_file_creation"])
                self.assertEqual("none", rejected["settings_mode_write"])
                self.assertEqual(b"", settings.read_bytes())
            finally:
                work_root.chmod(0o700)

    def test_preflight_names_a_stale_git_lock_on_the_staged_settings_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.touch()
            git_lock = settings.with_name(f"{settings.name}.lock.lock")
            git_lock.touch()
            rejected = self.preflight_result(worktree, work_root)
            staged = settings.resolve().with_name(f"{settings.name}.lock")
            self.assertEqual(str(staged), rejected["resource"])
            self.assertIn(f"to the staged copy {staged}", str(rejected["repair"]))
            self.assertIn(f"If Git's lock {git_lock.resolve()} exists", str(rejected["repair"]))
            self.assertIn("report it to the human, who can remove it", str(rejected["repair"]))
            self.assertNotIn("--null --list", str(rejected["repair"]))
            self.assertEqual("retry-same-input", rejected["retry"])
            self.assertFalse(rejected["target_ran"])
            self.assertEqual(b"", settings.read_bytes())
            git_lock.unlink()
            resolution = contributor_traces.read_project_trace_settings(worktree, work_root)
            assert resolution is not None
            self.assertEqual("off", resolution[1].value.unsafe_persist_exact_pinboard_traces)

    def test_explicit_off_and_item_overrides_follow_two_worktrees_and_next_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            initial = contributor_traces.read_project_trace_settings(primary, None)
            assert initial is not None
            self.assertEqual((work_root / contributor_traces.SETTINGS_NAME).resolve(), initial[1].path)
            self.assertEqual("none", initial[1].effects.parent_creation)
            self.assertEqual(
                ("confirmed", "acknowledged"), (initial[1].effects.file_creation, initial[1].effects.key_write)
            )
            self.assertIsNone(self.choose(primary, "one"))
            settings = work_root / contributor_traces.SETTINGS_NAME
            self.assertEqual(
                '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n',
                settings.read_text(encoding="utf-8"),
            )
            self.assertEqual(0o600, stat.S_IMODE(settings.stat().st_mode))
            self.assertEqual(
                0,
                subprocess.run(
                    ["git", "-C", str(primary), "check-ignore", "-q", "--", ".pinboard/contributor-traces.config"],
                    check=False,
                ).returncode,
            )
            self.settings(primary, "on", {"one": "inherit", "two": "off"})
            self.assertIsNotNone(self.choose(primary, "one"))
            self.assertIsNone(self.choose(worktree, "two"))
            self.assertIsNotNone(self.choose(worktree, "three"))
            self.settings(primary, "off", {"one": "on", "two": "inherit"})
            directory = self.choose(worktree, "one")
            self.assertIsNotNone(directory)
            assert directory is not None
            self.assertEqual(0o700, stat.S_IMODE(directory.stat().st_mode))
            self.assertIsNone(self.choose(primary, "two"))
            self.assertIsNone(self.choose(primary, None))
            result = subprocess.run(
                [
                    str(ROOT / "scripts" / "pinboard"),
                    "--project-root",
                    str(worktree),
                    "close",
                    "one",
                    "--outcome",
                    "cancelled",
                    "--reason",
                    "test",
                    "--task-id",
                    "test",
                    "--host-id",
                    "test",
                ],
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(0, result.returncode)
            self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))

    def test_first_use_failure_preserves_file_and_key_write_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            path = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            with (
                patch.object(
                    git_config,
                    "add",
                    return_value=git_config.WriteUnconfirmed(
                        path.resolve(),
                        "pinboard.unsafe_persist_exact_pinboard_traces.mode",
                        git_config.ProcessFailed(128, "write failed"),
                    ),
                ),
                self.assertRaises(SettingResolutionError) as failed,
            ):
                contributor_traces.read_project_trace_settings(primary, None)
            self.assertEqual(path.resolve(), failed.exception.path)
            self.assertEqual(
                ("confirmed", "none"),
                (failed.exception.effects.file_creation, failed.exception.effects.key_write),
            )
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertFalse(hasattr(failed.exception, "value"))

            path.unlink()
            with (
                patch.object(
                    git_config,
                    "list_entries",
                    side_effect=[
                        git_config.Entries(path.resolve(), ()),
                        git_config.Entries(path.resolve(), ()),
                        git_config.ReadFailed(path.resolve(), git_config.ProcessFailed(128, "reread failed")),
                    ],
                ),
                self.assertRaises(SettingResolutionError) as failed_reread,
            ):
                contributor_traces.read_project_trace_settings(primary, None)
            self.assertIn("mode = off", path.read_text())
            self.assertEqual(
                ("confirmed", "acknowledged"),
                (failed_reread.exception.effects.file_creation, failed_reread.exception.effects.key_write),
            )
            self.assertIn("reread failed", str(failed_reread.exception))

    def test_normal_cli_and_mcp_capture_exact_values_only_when_on(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            args = ("--project-root", str(primary), "root")
            launcher = ROOT / "scripts" / "pinboard"
            work_root = primary / ".pinboard"
            initialize_database(resolve_durable_roots(primary, work_root), SQLITE_NOW)
            initialize_store(SQLiteWorkStore(work_root / "state.sqlite3"), complete_sqlite_state())
            off = subprocess.run([str(launcher), *args], capture_output=True, check=False)
            self.assertEqual(0, off.returncode)
            traces = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY
            self.assertFalse(traces.exists())

            async def mcp_call() -> dict[str, object]:
                parameters = StdioServerParameters(command=str(launcher), args=("--mcp",), cwd=ROOT)
                async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        server.ITEM_STATUS_TOOL,
                        {
                            "request": {
                                "project_root": str(worktree),
                                "work_root": str(primary / ".pinboard"),
                                "operation": "item",
                                "item_id": "missing",
                            }
                        },
                    )
                    self.assertFalse(result.is_error)
                    assert isinstance(result.structured_content, dict)
                    self.assertEqual("ITEM_NOT_FOUND", result.structured_content.get("code"))
                    return result.structured_content

            off_mcp_result = asyncio.run(mcp_call())
            self.assertFalse(traces.exists())
            self.settings(primary, "on", {})
            on = subprocess.run([str(launcher), *args], capture_output=True, check=False)
            self.assertEqual(off.stdout, on.stdout)
            self.assertEqual(off.stderr, on.stderr)
            [cli_trace] = tuple(traces.glob("pinboard-auto-cli-*.json"))
            record = json.loads(cli_trace.read_bytes())
            self.assertEqual(0o600, stat.S_IMODE(cli_trace.stat().st_mode))
            self.assertEqual(
                [str(launcher), *args], [bytes.fromhex(value["data"]).decode() for value in record["argv"]]
            )
            self.assertEqual(on.stdout, bytes.fromhex(record["stdout"]["data"]))
            self.assertEqual(on.stderr, bytes.fromhex(record["stderr"]["data"]))
            self.assertEqual(hashlib.sha256(on.stdout).hexdigest(), record["stdout"]["sha256"])
            self.assertEqual("not-captured", record["environment"])

            mcp_result = asyncio.run(mcp_call())
            self.assertEqual(off_mcp_result, mcp_result)
            [mcp_trace] = tuple(traces.glob("pinboard-auto-mcp-*.json"))
            semantic = json.loads(mcp_trace.read_bytes())
            self.assertEqual(0o700, stat.S_IMODE(traces.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(mcp_trace.stat().st_mode))
            self.assertEqual(mcp_result, semantic["result"]["value"])
            self.assertEqual("unavailable", semantic["transport_bytes"])
            self.assertEqual("unavailable", semantic["pre_callback_events"])

            self.settings(primary, "off", {})
            subprocess.run([str(launcher), *args], capture_output=True, check=False)
            asyncio.run(mcp_call())
            self.assertEqual((cli_trace,), tuple(traces.glob("pinboard-auto-cli-*.json")))
            self.assertEqual((mcp_trace,), tuple(traces.glob("pinboard-auto-mcp-*.json")))

    def test_prepared_cli_capture_retains_traces_with_explicit_work_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = Path(temporary) / "selected-work-root"
            work_root.mkdir()
            initialize_database(resolve_durable_roots(primary, work_root), SQLITE_NOW)
            initialize_store(SQLiteWorkStore(work_root / "state.sqlite3"), complete_sqlite_state())
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n')
            command = [
                str(ROOT / "scripts" / "pinboard"),
                "--project-root",
                str(worktree),
                "--work-root",
                str(work_root),
                "root",
            ]
            off = subprocess.run(command, capture_output=True, check=False)
            self.assertEqual(0, off.returncode)
            settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n')
            directory = work_root / contributor_traces.TRACE_DIRECTORY
            directory.mkdir(mode=0o700)
            for index in range(contributor_traces.TRACE_LIMIT + 3):
                (directory / f"pinboard-auto-cli-old-{index:04}.json").write_bytes(b"x")
            on = subprocess.run(command, capture_output=True, check=False)
            self.assertEqual(0, on.returncode)
            self.assertEqual(off.stdout, on.stdout)
            self.assertEqual(off.stderr, on.stderr)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-*.json"))))
            [published] = tuple(directory.glob("pinboard-auto-cli-[0-9a-f]*.json"))
            record = json.loads(published.read_bytes())
            self.assertEqual(on.stdout, bytes.fromhex(record["stdout"]["data"]))

    def test_cli_prune_failure_warns_without_changing_the_target_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            self.settings(primary, "on", {})
            result = self.run_injected(
                "--project-root",
                str(primary),
                "root",
                environment={"PINBOARD_TEST_TARGET": "status:12", "PINBOARD_TEST_PRUNE_FAILURE": "1"},
            )
            self.assertEqual(12, result.returncode)
            self.assertEqual(b"target-stdout\n", result.stdout)
            self.assertTrue(result.stderr.startswith(b"target-stderr\n"))
            self.assertIn(b"retention cleanup failed after Pinboard ran", result.stderr)
            self.assertIn(b"do not repeat the target command", result.stderr)
            [trace] = tuple(
                (primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY).glob("pinboard-auto-cli-*.json")
            )
            record = json.loads(trace.read_bytes())
            self.assertEqual(12, record["exit_status"])
            self.assertEqual(b"target-stderr\n", bytes.fromhex(record["stderr"]["data"]))

    def test_direct_entry_neither_seeds_settings_nor_publishes_traces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            traces = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, entrypoint.main(("--project-root", str(worktree), "root")))
            self.assertFalse(settings.exists())
            self.settings(primary, "on", {})
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, entrypoint.main(("--project-root", str(worktree), "root")))
            direct = subprocess.run(
                [str(Path(sys.executable).parent / "pinboard"), "--project-root", str(worktree), "root"],
                capture_output=True,
                check=False,
                cwd=Path(temporary),
            )
            self.assertEqual(0, direct.returncode, direct.stderr)
            self.assertFalse(traces.exists())
            self.assertEqual(0, self.launch("--project-root", str(worktree), "root", cwd=Path(temporary)).returncode)
            self.assertEqual(1, len(tuple(traces.glob("pinboard-auto-cli-*.json"))))

    def test_attempt_selector_uses_its_saved_item_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = Path(temporary) / "selected-work-root"
            work_root.mkdir()
            database = work_root / "state.sqlite3"
            initialize_database(resolve_durable_roots(primary, work_root), SQLITE_NOW)
            initialize_store(SQLiteWorkStore(database), complete_sqlite_state())
            (work_root / contributor_traces.SETTINGS_NAME).write_text(
                '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n[item "work-a"]\n\tmode = on\n',
                encoding="utf-8",
            )
            capture = execution.AutomaticCapture(common.select_capture_item).resolve(
                str(worktree),
                {"request": {"project_root": str(worktree), "work_root": str(work_root), "attempt_id": "work-a-1"}},
            )
            assert isinstance(capture, execution.AutomaticCaptureResolution)
            self.assertIsNotNone(capture.capture)

    def test_existing_shared_work_root_needs_no_parent_write_for_mcp_capture(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            mkdir = Path.mkdir

            def deny_parent_write(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
                if path.resolve() == work_root.resolve():
                    raise PermissionError("The shared repository parent is read-only.")
                mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

            capture = execution.AutomaticCapture(common.select_capture_item)
            for mode in ("off", "on"):
                with self.subTest(mode=mode), patch.object(Path, "mkdir", deny_parent_write):
                    self.settings(primary, mode, {})
                    selected = capture.resolve(str(worktree), {"work_root": str(work_root), "item_id": "missing"})
                    assert isinstance(selected, execution.AutomaticCaptureResolution)
                    self.assertEqual(mode == "on", selected.capture is not None)

    def test_explicit_work_root_never_writes_shared_trace_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            selected_root = Path(temporary) / "selected-work-root"
            selected_root.mkdir()
            arguments: dict[str, JsonValue] = {
                "request": {
                    "project_root": str(worktree),
                    "work_root": str(selected_root),
                    "operation": "item",
                    "item_id": "missing",
                }
            }
            called = 0

            result = contracts.ItemStatusUnavailable(
                "pinboard-mcp-item-status-result/v3",
                "rejected",
                "ITEM_NOT_FOUND",
                "Missing.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            )

            def callback(
                _token: execution.CancellationToken,
            ) -> execution.TypedOperationResult[contracts.ItemStatusUnavailable]:
                nonlocal called
                called += 1
                return execution.TypedOperationResult(result, "rejected", None)

            original_create = setting_resolution.create_immutable

            def deny_shared(path: Path, content: bytes) -> bool:
                if path.is_relative_to(primary / ".pinboard"):
                    raise PermissionError("shared work root is read-only")
                return original_create(path, content)

            async def run() -> dict[str, JsonValue]:
                executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
                try:
                    return await execution._run_request(
                        executor,
                        execution.Diagnostics(io.StringIO(), event_limit=10, line_limit=300),
                        1,
                        server.ITEM_STATUS_TOOL,
                        str(worktree),
                        callback,
                        arguments=arguments,
                        capture=execution.AutomaticCapture(common.select_capture_item),
                    )
                finally:
                    executor.shutdown()

            with patch.object(setting_resolution, "create_immutable", side_effect=deny_shared):
                self.assertEqual(execution.wire_content(result), asyncio.run(run()))
                self.assertEqual(1, called)

                self.assertFalse((primary / ".pinboard" / contributor_traces.SETTINGS_NAME).exists())
                selected_settings = selected_root / contributor_traces.SETTINGS_NAME
                self.assertIn("mode = off", selected_settings.read_text())
                selected_settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n')
                trace_directory = selected_root / contributor_traces.TRACE_DIRECTORY
                trace_directory.mkdir(mode=0o755)
                rejected = asyncio.run(run())
                self.assertEqual("TRACE_PREFLIGHT_FAILED", rejected["code"])
                self.assertEqual(str(trace_directory), rejected["resource"])
                self.assertEqual(False, rejected["target_ran"])
                self.assertIn("0700", str(rejected["repair"]))
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual(1, called)

    def test_preflight_reports_settings_created_before_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            with patch.object(
                contributor_traces, "_decode_settings", side_effect=[None, None, ValueError("invalid setting")]
            ):
                result = self.preflight_result(worktree, work_root)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", result["code"])
            self.assertEqual(str((work_root / contributor_traces.SETTINGS_NAME).resolve()), result["resource"])
            self.assertEqual("committed", result["effect"])
            self.assertEqual(["work-root"], result["changed_surfaces"])
            self.assertEqual("confirmed", result["settings_file_creation"])
            self.assertEqual("acknowledged", result["settings_mode_write"])
            self.assertEqual(False, result["target_ran"])

    def test_unavailable_service_cwd_preserves_origin_and_requires_service_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.settings(primary, "off", {})
            work_root = primary / ".pinboard"
            original_cwd = Path.cwd()
            vanished = Path(temporary) / "vanished"
            vanished.mkdir()
            try:
                os.chdir(vanished)
                vanished.rmdir()
                result = self.preflight_result(worktree, work_root)
            finally:
                os.chdir(original_cwd)
            self.assertEqual("MCP service working directory", result["resource"])
            self.assertIn("Unable to read current working directory", str(result["message"]))
            self.assertIn("Restart or reconnect", str(result["repair"]))
            self.assertNotIn("Correct", str(result["repair"]))
            self.assertEqual("retry-same-input", result["retry"])
            self.assertEqual("unchanged", result["effect"])
            self.assertEqual([], result["changed_surfaces"])
            self.assertEqual("none", result["settings_mode_write"])

    def test_preflight_preserves_git_failure_types_without_guessing_from_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.settings(primary, "off", {})
            work_root = primary / ".pinboard"
            setting = (work_root / contributor_traces.SETTINGS_NAME).resolve()
            # Only a corrected file clears a read Git rejects; a restored Git or a retry can clear the others.
            for cause, resource, repair_fragment, retry in (
                (git_config.LaunchFailed("Git unavailable"), "Git executable", "Restore access", "retry-same-input"),
                (
                    git_config.ProcessFailed(128, "write denied; working directory unavailable"),
                    str(setting),
                    "exit status 128",
                    "correct-input",
                ),
                (
                    git_config.InvalidOutput("Invalid Git configuration entry framing."),
                    f"Git configuration output for {setting}",
                    "invalid output",
                    "retry-same-input",
                ),
            ):
                with (
                    self.subTest(cause=cause),
                    patch.object(
                        git_config,
                        "list_entries",
                        return_value=git_config.ReadFailed(setting, cause),
                    ),
                ):
                    result = self.preflight_result(worktree, work_root)
                self.assertEqual(resource, result["resource"])
                self.assertIn(cause.diagnostic, str(result["message"]))
                self.assertIn(repair_fragment, str(result["repair"]))
                self.assertNotIn("Correct", str(result["repair"]))
                self.assertEqual(retry, result["retry"])
                self.assertEqual("unchanged", result["effect"])
            self.assertEqual("off", contributor_traces.read_configured_project_trace_mode(work_root))

    def test_preflight_distinguishes_settings_read_permission_from_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            self.settings(primary, "off", {})
            real_stat = Path.stat

            def deny_settings_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
                if path.name == contributor_traces.SETTINGS_NAME:
                    raise PermissionError("settings read denied")
                return real_stat(path, follow_symlinks=follow_symlinks)

            with patch.object(Path, "stat", deny_settings_stat):
                unreadable = self.preflight_result(worktree, work_root)
                with self.assertRaisesRegex(ValueError, "settings read denied"):
                    contributor_traces.read_configured_project_trace_mode(work_root)
            self.assertIn("settings read denied", str(unreadable["message"]))
            self.assertIn("Grant read access", str(unreadable["repair"]))
            self.assertNotIn("write", str(unreadable["repair"]))
            self.assertEqual("retry-same-input", unreadable["retry"])
            self.assertEqual("none", unreadable["settings_file_creation"])
            self.settings(primary, "invalid", {})
            invalid = self.preflight_result(worktree, work_root)
            self.assertIn("unknown key or mode", str(invalid["message"]))
            self.assertIn("Correct", str(invalid["repair"]))
            self.assertEqual("correct-input", invalid["retry"])
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode\n')
            valueless = self.preflight_result(worktree, work_root)
            self.assertIn("unknown key or mode", str(valueless["message"]))
            self.assertEqual("correct-input", valueless["retry"])

    def test_preflight_preserves_syntax_diagnostics_without_claiming_a_precise_git_cause(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            settings = work_root / contributor_traces.SETTINGS_NAME
            settings.write_text("[broken\n")
            result = self.preflight_result(worktree, work_root)
            self.assertIn("bad config line", str(result["message"]))
            self.assertIn("git config --file", str(result["repair"]))
            self.assertEqual("unchanged", result["effect"])
            self.assertEqual("[broken\n", settings.read_text())

    def test_unavailable_git_before_settings_names_executable_and_suppresses_callback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.settings(primary, "off", {})
            with patch.object(subprocess, "run", side_effect=FileNotFoundError(2, "Git unavailable", "git")):
                result = self.preflight_result(worktree, primary / ".pinboard")
            self.assertEqual("Git executable", result["resource"])
            self.assertIn("Git unavailable", str(result["message"]))
            self.assertEqual("retry-same-input", result["retry"])
            self.assertEqual("unchanged", result["effect"])

    def test_preflight_does_not_claim_a_mode_write_when_git_never_launched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            setting = work_root / contributor_traces.SETTINGS_NAME
            with patch.object(
                git_config,
                "add",
                return_value=git_config.WriteUnconfirmed(
                    setting,
                    "pinboard.unsafe_persist_exact_pinboard_traces.mode",
                    git_config.LaunchFailed("Git unavailable"),
                ),
            ):
                result = self.preflight_result(worktree, work_root)
            self.assertEqual("confirmed", result["settings_file_creation"])
            self.assertEqual("none", result["settings_mode_write"])
            self.assertEqual("committed", result["effect"])
            self.assertEqual("Git executable", result["resource"])

    def test_preflight_preserves_write_effect_when_cwd_observation_wraps_process_failure(self) -> None:
        real_add = git_config.add

        def failed_write(launched: bool, path: Path, key: str, value: str) -> git_config.WriteUnconfirmed:
            if launched:
                self.assertIsInstance(real_add(path, key, value), git_config.WriteAcknowledged)
            with (
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 128, b"", b"write failed"),
                    side_effect=None if launched else FileNotFoundError("Git unavailable"),
                ),
                patch.object(Path, "cwd", side_effect=FileNotFoundError("direct cwd observation")),
            ):
                written = real_add(path, key, value)
            assert isinstance(written, git_config.WriteUnconfirmed)
            assert isinstance(written.cause, git_config.WorkingDirectoryUnavailable)
            self.assertIsInstance(
                written.cause.process_failure, git_config.ProcessFailed if launched else git_config.LaunchFailed
            )
            return written

        for launched in (True, False):
            with self.subTest(launched=launched), tempfile.TemporaryDirectory() as temporary:
                primary, worktree = self.project(Path(temporary))
                work_root = primary / ".pinboard"
                setting = work_root / contributor_traces.SETTINGS_NAME
                setting.touch()

                with patch.object(git_config, "add", partial(failed_write, launched)):
                    result = self.preflight_result(worktree, work_root)
                self.assertEqual("MCP service working directory", result["resource"])
                self.assertIn("direct cwd observation", str(result["message"]))
                self.assertIn("Restart or reconnect", str(result["repair"]))
                self.assertEqual("retry-same-input", result["retry"])
                self.assertEqual("none", result["settings_file_creation"])
                self.assertEqual("none", result["settings_mode_write"])
                self.assertEqual("unchanged", result["effect"])
                self.assertFalse(result["state_changed"])
                self.assertEqual([], result["changed_surfaces"])
                self.assertNotIn("Inspect the stored settings", str(result["repair"]))
                self.assertEqual("", setting.read_text())
                self.assertFalse(setting.with_name(f"{setting.name}.lock").exists())

    def test_preflight_keeps_acknowledged_write_when_readback_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            setting = (work_root / contributor_traces.SETTINGS_NAME).resolve()
            with patch.object(
                git_config,
                "list_entries",
                side_effect=[
                    git_config.Entries(setting, ()),
                    git_config.Entries(setting, ()),
                    git_config.ReadFailed(setting, git_config.ProcessFailed(128, "reread failed")),
                ],
            ):
                result = self.preflight_result(worktree, work_root)
            self.assertEqual("confirmed", result["settings_file_creation"])
            self.assertEqual("acknowledged", result["settings_mode_write"])
            self.assertEqual("committed", result["effect"])
            self.assertIn("reread failed", str(result["message"]))
            self.assertIn("Inspect the stored settings", str(result["repair"]))
            self.assertEqual("off", contributor_traces.read_configured_project_trace_mode(work_root))

    def test_preflight_reports_directory_created_before_capture_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            self.settings(primary, "on", {})
            with patch.object(execution, "SemanticCapture", side_effect=ValueError("capture probe denied")):
                result = self.preflight_result(worktree, work_root)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", result["code"])
            self.assertEqual(str(work_root / contributor_traces.TRACE_DIRECTORY), result["resource"])
            self.assertEqual("unconfirmed", result["effect"])
            self.assertEqual("confirmed", result["trace_directory_creation"])
            self.assertEqual("unconfirmed", result["capture_probe_effect"])
            self.assertEqual(False, result["target_ran"])

    def test_preflight_keeps_confirmed_creation_and_failed_staging_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            setting = work_root / contributor_traces.SETTINGS_NAME
            with patch.object(
                git_config,
                "add",
                return_value=git_config.WriteUnconfirmed(
                    setting,
                    "pinboard.unsafe_persist_exact_pinboard_traces.mode",
                    git_config.ProcessFailed(128, "write unconfirmed"),
                ),
            ):
                result = self.preflight_result(worktree, work_root)
            self.assertTrue(setting.exists())
            self.assertEqual("committed", result["effect"])
            self.assertTrue(result["state_changed"])
            self.assertEqual(["work-root"], result["changed_surfaces"])
            self.assertEqual("confirmed", result["settings_file_creation"])
            self.assertEqual("none", result["settings_mode_write"])
            self.assertEqual(False, result["target_ran"])

    def test_preflight_names_malformed_settings_and_symlinked_work_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            setting = work_root / contributor_traces.SETTINGS_NAME
            setting.write_text("[pinboard]\n\tbroken = yes\n", encoding="utf-8")
            malformed = self.preflight_result(worktree, work_root)
            self.assertEqual(str(setting.resolve()), malformed["resource"])
            self.assertEqual("unchanged", malformed["effect"])
            self.assertEqual(False, malformed["target_ran"])

            setting.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n', encoding="utf-8")
            real_traces = Path(temporary).resolve() / "real-invocation-traces"
            real_traces.mkdir(mode=0o700)
            (work_root / contributor_traces.TRACE_DIRECTORY).symlink_to(real_traces, target_is_directory=True)
            link = Path(temporary).resolve() / "linked-work-root"
            link.symlink_to(work_root, target_is_directory=True)
            resolved_state = contributor_traces.read_project_trace_settings(worktree, link)
            self.assertIsNotNone(resolved_state)
            assert resolved_state is not None
            self.assertEqual(work_root.resolve(), resolved_state[0])
            self.assertEqual(
                real_traces,
                contributor_traces.automatic_trace_directory(resolved_state[0], resolved_state[1].value, None),
            )

            missing_target = Path(temporary).resolve() / "missing-work-root"
            dangling = Path(temporary).resolve() / "dangling-work-root"
            dangling.symlink_to(missing_target, target_is_directory=True)
            dangling_result = self.preflight_result(worktree, dangling)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", dangling_result["code"])
            self.assertEqual(str(dangling), dangling_result["resource"])
            self.assertEqual("unchanged", dangling_result["effect"])
            self.assertEqual(False, dangling_result["target_ran"])
            self.assertIn(str(dangling), str(dangling_result["message"]))
            self.assertIn(str(missing_target), str(dangling_result["message"]))
            self.assertEqual(
                f"Create {missing_target}, or fix or remove the link {dangling}, then retry.",
                dangling_result["repair"],
            )

            file_target = Path(temporary).resolve() / "not-a-directory.txt"
            file_target.write_text("file\n", encoding="utf-8")
            file_link = Path(temporary).resolve() / "file-work-root"
            file_link.symlink_to(file_target)
            file_link_result = self.preflight_result(worktree, file_link)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", file_link_result["code"])
            self.assertEqual(str(file_link), file_link_result["resource"])
            self.assertIn(str(file_link), str(file_link_result["message"]))
            self.assertIn(str(file_target), str(file_link_result["message"]))
            self.assertEqual(f"Fix or remove the link {file_link}, then retry.", file_link_result["repair"])

            loop = Path(temporary).resolve() / "looped-work-root"
            loop.symlink_to(loop, target_is_directory=True)
            looped = self.preflight_result(worktree, loop)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", looped["code"])
            self.assertEqual(str(loop), looped["resource"])
            self.assertEqual(f"Fix or remove the link {loop}, then retry.", looped["repair"])

    def test_preflight_repairs_unverifiable_git_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            _, worktree = self.project(Path(temporary))
            work_root = Path(temporary) / "selected-work-root"
            work_root.mkdir()
            (work_root / ".git").write_text("gitdir: /missing\n", encoding="utf-8")
            rejected = self.preflight_result(worktree, work_root)
            self.assertEqual(str(work_root / contributor_traces.SETTINGS_NAME), rejected["resource"])
            self.assertEqual("unchanged", rejected["effect"])
            self.assertEqual(False, rejected["target_ran"])
            self.assertIn(str(work_root / ".git"), str(rejected["repair"]))
            self.assertIn("git -C", str(rejected["repair"]))

    def test_cli_launcher_uses_explicit_trace_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            selected_root = Path(temporary) / "selected-work-root"
            selected_root.mkdir()
            arguments = ("--project-root", str(worktree), "--work-root", str(selected_root), "root")
            off = self.launch(*arguments, cwd=Path(temporary))
            self.assertEqual(0, off.returncode, off.stderr)
            self.assertFalse((primary / ".pinboard" / contributor_traces.SETTINGS_NAME).exists())
            selected_settings = selected_root / contributor_traces.SETTINGS_NAME
            self.assertIn("mode = off", selected_settings.read_text())
            selected_settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n')
            trace_directory = selected_root / contributor_traces.TRACE_DIRECTORY
            trace_directory.mkdir(mode=0o755)
            trace_directory.chmod(0o755)
            on = self.launch(*arguments, cwd=Path(temporary))
            self.assertEqual(64, on.returncode)
            self.assertEqual(b"", on.stdout)
            self.assertIn(str(trace_directory).encode(), on.stderr)
            self.assertIn(b"target did not run", on.stderr)
            trace_directory.chmod(0o700)
            recovered = self.launch(*arguments, cwd=Path(temporary))
            self.assertEqual(0, recovered.returncode, recovered.stderr)
            self.assertEqual(off.stdout, recovered.stdout)
            self.assertEqual(1, len(tuple(trace_directory.glob("pinboard-auto-cli-*.json"))))

            subprocess.run(["git", "init", "-q", temporary], check=True)
            (selected_root / ".git").write_text("gitdir: /missing\n")
            visible = subprocess.run(
                ["git", "-C", temporary, "status", "--short", "--untracked-files=all"],
                capture_output=True,
                check=True,
            )
            self.assertIn(b"selected-work-root/contributor-traces.config", visible.stdout)
            self.assertIn(b"selected-work-root/invocation-traces/", visible.stdout)
            rejected = self.launch(*arguments, cwd=Path(temporary))
            self.assertEqual(64, rejected.returncode)
            self.assertEqual(b"", rejected.stdout)
            self.assertIn(str(selected_settings.resolve()).encode(), rejected.stderr)
            self.assertIn(b"Git status could not be verified", rejected.stderr)
            self.assertIn(b"target did not run", rejected.stderr)
            self.assertIn(b"Inspect Git metadata or use a work root outside Git", rejected.stderr)
            self.assertEqual(1, len(tuple(trace_directory.glob("pinboard-auto-cli-*.json"))))
            (selected_root / ".git").unlink()
            shutil.rmtree(Path(temporary) / ".git")
            restored = self.launch(*arguments, cwd=Path(temporary))
            self.assertEqual(0, restored.returncode, restored.stderr)
            self.assertEqual(2, len(tuple(trace_directory.glob("pinboard-auto-cli-*.json"))))

    def test_unusable_project_root_reports_the_root_error_instead_of_trace_setup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            selected_root = Path(temporary) / "selected-work-root"
            selected_root.mkdir()
            missing = Path(temporary) / "missing"
            regular = Path(temporary) / "regular-file"
            regular.write_bytes(b"")
            entries = {
                "launcher": ROOT / "scripts" / "pinboard",
                "console script": Path(sys.executable).parent / "pinboard",
            }
            for mode in ("off", "on"):
                self.settings(primary, mode, {})
                (selected_root / contributor_traces.SETTINGS_NAME).write_text(
                    f'[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = {mode}\n', encoding="utf-8"
                )
                for project_root in (missing, regular):
                    for work_arguments in ((), ("--work-root", str(selected_root))):
                        for route, entry in entries.items():
                            arguments = ("--project-root", str(project_root), *work_arguments, "init")
                            with self.subTest(
                                mode=mode, project_root=project_root.name, route=route, work=work_arguments
                            ):
                                result = subprocess.run(
                                    [str(entry), *arguments], capture_output=True, check=False, cwd=primary
                                )
                                self.assertEqual(2, result.returncode, result.stderr)
                                self.assertEqual(b"", result.stdout)
                                self.assertTrue(result.stderr.startswith(b"PROJECT_GIT_ROOT_UNAVAILABLE: "))
                                self.assertIn(f"'{project_root}'".encode(), result.stderr)
                                self.assertIn(b"the command did not run", result.stderr)
                                self.assertNotIn(b"Contributor trace", result.stderr)
                                self.assertNotIn(b"CLI_IO_ERROR", result.stderr)
            self.assertFalse(missing.exists())
            self.assertEqual(b"", regular.read_bytes())
            self.assertFalse((selected_root / "state.sqlite3").exists())
            for directory in (primary / ".pinboard", selected_root):
                self.assertFalse((directory / contributor_traces.TRACE_DIRECTORY).exists())

    def test_mcp_missing_project_root_outcomes_are_unchanged(self) -> None:
        """A CLI-only project-root preflight leaves the MCP outcomes for a missing project root as they were."""
        with tempfile.TemporaryDirectory() as temporary:
            work_root = Path(temporary) / "work-root"
            work_root.mkdir()
            capture_directory = Path(temporary) / "captures"
            capture_directory.mkdir()
            missing = Path(temporary) / "missing"

            async def mcp_call(*startup: str) -> dict[str, JsonValue]:
                parameters = StdioServerParameters(
                    command=str(ROOT / "scripts" / "pinboard"), args=("--mcp", *startup), cwd=ROOT
                )
                async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        server.ITEM_STATUS_TOOL,
                        {
                            "request": {
                                "project_root": str(missing),
                                "work_root": str(work_root),
                                "operation": "item",
                                "item_id": "one",
                            }
                        },
                    )
                    self.assertFalse(result.is_error)
                    assert isinstance(result.structured_content, dict)
                    return result.structured_content

            automatic = asyncio.run(mcp_call())
            self.assertEqual("TRACE_PREFLIGHT_FAILED", automatic["code"])
            self.assertEqual(False, automatic["target_ran"])
            self.assertEqual(("unchanged", "correct-input"), (automatic["effect"], automatic["retry"]))
            self.assertIn(str(missing), str(automatic["message"]))
            manual = asyncio.run(
                mcp_call("--capture-evidence-dir", str(capture_directory), "--safe-to-persist-exactly")
            )
            self.assertEqual("ITEM_STATUS_INVALID", manual["code"])
            self.assertEqual(("unchanged", "correct-input"), (manual["effect"], manual["retry"]))
            self.assertIn(str(missing), str(manual["message"]))
            self.assertEqual((), tuple(work_root.iterdir()))

    def test_mcp_item_attribution_covers_supported_request_envelopes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            work_root = primary / ".pinboard"
            database = work_root / "state.sqlite3"
            initialize_database(resolve_durable_roots(primary, work_root), SQLITE_NOW)
            initialize_store(SQLiteWorkStore(database), complete_sqlite_state())
            self.choose(primary, None)
            self.settings(primary, "off", {"work-a": "on"})
            examples: tuple[dict[str, JsonValue], ...] = (
                {"item_id": "work-a"},
                {"request": {"operation": "item", "item_id": "work-a"}},
                {"brief": {"item_id": "work-a"}},
                {"proposal": {"relation": {"item": "work-a"}}},
                {"request": {"attempt_id": "work-a-1"}},
                {"review": {"attempt_id": "work-a-1"}},
                {"request": {"action_id": {"subject": "work-a-1"}}},
                {"request": {"receipt": {"action_id": {"subject": "work-a-1"}}}},
                {"dispatch": {"receipt": {"action_id": {"subject": "work-a-1"}}}},
            )
            for arguments in examples:
                with self.subTest(arguments=arguments):
                    self.assertEqual("work-a", common.select_capture_item(primary, str(work_root), arguments))
            self.assertEqual(
                "unmapped", common.select_capture_item(primary, None, {"action_id": {"subject": "unmapped"}})
            )
            capture = execution.AutomaticCapture(common.select_capture_item)
            selections: tuple[tuple[Path, dict[str, JsonValue], bool], ...] = (
                (worktree, {"item_id": "work-a"}, False),
                (worktree, {"work_root": str(work_root), "item_id": "another"}, False),
                (Path(temporary), {"work_root": str(work_root), "item_id": "work-a"}, False),
                (worktree, {"work_root": str(work_root), "item_id": "work-a"}, True),
            )
            for root, arguments, enabled in selections:
                selected = capture.resolve(str(root), arguments)
                assert isinstance(selected, execution.AutomaticCaptureResolution)
                self.assertEqual(enabled, selected.capture is not None)
            item_leaf: dict[str, JsonValue] = {
                "request": {"work_root": str(work_root), "operation": "item", "item_id": "work-a"}
            }
            branch_leaf: dict[str, JsonValue] = {
                "request": {"work_root": str(work_root), "operation": "branch", "branch": "codex/work-a"}
            }
            self.assertIsNone(common.select_capture_item(primary, str(work_root), branch_leaf))
            for leaf, enabled in ((item_leaf, True), (branch_leaf, False)):
                selected = capture.resolve(str(worktree), leaf)
                assert isinstance(selected, execution.AutomaticCaptureResolution)
                self.assertEqual(enabled, selected.capture is not None)
            self.settings(primary, "off", {"work-a": "invalid"})
            rejected = capture.resolve(str(worktree), {"work_root": str(work_root), "item_id": "work-a"})
            assert isinstance(rejected, contracts.TracePreflightResult)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", rejected.code)
            emitted = execution.wire_content(rejected)
            # No producer reports an unconfirmed trace directory, so the advertised schema no longer admits one.
            unconfirmed_directory = emitted | {"trace_directory_creation": "unconfirmed"}

            async def advertised_preflight() -> None:
                async with Client(native.server) as client:
                    await client.session.validate_tool_result(
                        server.ITEM_STATUS_TOOL, CallToolResult(content=[], structured_content=emitted)
                    )
                    with self.assertRaises(RuntimeError):
                        await client.session.validate_tool_result(
                            server.ITEM_STATUS_TOOL,
                            CallToolResult(content=[], structured_content=unconfirmed_directory),
                        )

            with native_tools() as native:
                asyncio.run(advertised_preflight())

    def test_mcp_startup_uses_automatic_mode_unless_manual_capture_was_declared(self) -> None:
        async def no_transport() -> None:
            return None

        with tempfile.TemporaryDirectory() as temporary:
            captures: list[execution.SemanticCapture | execution.AutomaticCapture | None] = []

            def create_server(
                _executor: execution.BoundedExecutor,
                _diagnostics: execution.Diagnostics,
                capture: execution.SemanticCapture | execution.AutomaticCapture | None,
            ) -> SimpleNamespace:
                captures.append(capture)
                return SimpleNamespace(run_stdio_async=no_transport)

            with patch.object(server, "create_server", side_effect=create_server):
                with patch.object(sys, "argv", ["pinboard-mcp"]):
                    server.main()
                self.assertIsInstance(captures[-1], execution.AutomaticCapture)
                with patch.object(
                    sys,
                    "argv",
                    ["pinboard-mcp", "--capture-evidence-dir", temporary, "--safe-to-persist-exactly"],
                ):
                    server.main()
                self.assertIsInstance(captures[-1], execution.SemanticCapture)
                with (
                    patch.object(sys, "argv", ["pinboard-mcp", "--capture-evidence-dir"]),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as rejected,
                ):
                    server.main()
                self.assertEqual(64, rejected.exception.code)

    def test_automatic_mcp_trace_retention_warning_preserves_published_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            capture = execution.SemanticCapture(directory, automatic=True)
            with patch.object(contributor_traces, "prune_traces", side_effect=OSError("retention unavailable")):
                published = capture.available(
                    "pinboard_item_status", {"request": {"operation": "item", "item_id": "one"}}, {"status": "ok"}
                )
            assert isinstance(published, execution.CapturePublishedWithWarning)
            self.assertTrue(published.path.is_file())
            self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-mcp-*.json"))))

    def test_mcp_capture_preflight_rejects_missing_unwritable_and_unsynced_destinations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with self.assertRaisesRegex(ValueError, "could not be verified"):
                execution.SemanticCapture(directory / "missing")
            target = directory / "file"
            target.write_bytes(b"x")
            with self.assertRaisesRegex(ValueError, "existing directory"):
                execution.SemanticCapture(target)
            with (
                patch.object(
                    execution,
                    "create_immutable",
                    side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "unwritable"),
                ),
                self.assertRaisesRegex(ValueError, "not writable"),
            ):
                execution.SemanticCapture(directory)

            def published_then_sync_failed(path: Path, _content: bytes) -> None:
                path.write_bytes(b"")
                raise ImmutableFilePublishedError(
                    path, FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "sync failed")
                )

            with (
                patch.object(execution, "create_immutable", side_effect=published_then_sync_failed),
                self.assertRaisesRegex(ValueError, "could not be synchronized"),
            ):
                execution.SemanticCapture(directory)
            self.assertEqual((), tuple(directory.glob(".pinboard-capture-probe-*")))
            original_unlink = Path.unlink

            def blocked_probe_cleanup(path: Path, *, missing_ok: bool = False) -> None:
                if path.name.startswith(".pinboard-capture-probe-"):
                    raise OSError("probe cleanup unavailable")
                original_unlink(path, missing_ok=missing_ok)

            with (
                patch.object(Path, "unlink", blocked_probe_cleanup),
                self.assertRaisesRegex(ValueError, "preflight could not be removed"),
            ):
                execution.SemanticCapture(directory)

    def test_manual_capture_stays_single_when_project_mode_is_on(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            self.choose(primary, None)
            self.settings(primary, "on", {})
            manual = primary / ".pinboard" / "manual.json"
            result = subprocess.run(
                [
                    str(ROOT / "scripts" / "pinboard"),
                    "--capture-evidence",
                    str(manual),
                    "--safe-to-persist-exactly",
                    "--",
                    "--project-root",
                    str(primary),
                    "root",
                ],
                capture_output=True,
                check=False,
            )
            self.assertEqual(0, result.returncode)
            self.assertTrue(manual.is_file())
            self.assertFalse((primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY).exists())

    def test_invalid_settings_reject_before_cli_target_and_retention_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            self.choose(primary, None)
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            settings.write_text("{}", encoding="utf-8")
            result = subprocess.run(
                [str(ROOT / "scripts" / "pinboard"), "--project-root", str(primary), "root"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(64, result.returncode)
            self.assertEqual(b"", result.stdout)
            self.assertIn(b"before Pinboard ran", result.stderr)
            self.settings(primary, "on", {})
            directory = self.choose(primary, None)
            assert directory is not None
            for index in range(contributor_traces.TRACE_LIMIT + 5):
                (directory / f"pinboard-auto-cli-{index:04}.json").write_bytes(b"x")
            contributor_traces.prune_traces(directory)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-*.json"))))

    def test_cli_capture_respects_project_and_item_modes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            directory = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY
            outside = Path(temporary)

            missing = self.launch("--project-root", str(worktree), "root", cwd=outside)
            self.assertEqual(0, missing.returncode, missing.stderr)
            first_settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            self.assertIn("mode = off", first_settings.read_text())
            self.assertEqual(0o600, stat.S_IMODE(first_settings.stat().st_mode))
            self.assertFalse(directory.exists())

            self.settings(primary, "off", {})
            self.assertEqual(0, self.launch("--project-root", str(worktree), "root", cwd=outside).returncode)
            self.assertFalse(directory.exists())

            self.settings(primary, "on", {"one": "off"})
            on = self.launch("--project-root", str(worktree), "root", cwd=outside)
            self.assertEqual(0, on.returncode)
            [trace] = tuple(directory.glob("pinboard-auto-cli-*.json"))
            self.assertEqual(0o700, stat.S_IMODE(directory.stat().st_mode))
            record = json.loads(trace.read_bytes())
            self.assertEqual(on.stdout, bytes.fromhex(record["stdout"]["data"]))
            self.assertEqual(0, record["exit_status"])

            item_off = self.launch("--project-root", str(worktree), "close", "one", cwd=outside)
            self.assertEqual(2, item_off.returncode)
            self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))

            self.settings(primary, "off", {"one": "on"})
            item_on = self.launch("--project-root", str(worktree), "close", "one", cwd=outside)
            self.assertEqual(2, item_on.returncode)
            self.assertEqual(2, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))

            old = tuple(directory / f"pinboard-auto-cli-old-{index:04}.json" for index in range(103))
            for path in old:
                path.write_bytes(b"x")
            self.age((*old, *sorted(directory.glob("pinboard-auto-cli-[0-9a-f]*.json"))))
            retained = self.launch("--project-root", str(worktree), "close", "one", cwd=outside)
            self.assertEqual(2, retained.returncode)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))
            self.assertFalse(old[0].exists())

            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            settings.write_text(
                '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = "off\\nitem.one.mode=on"\n',
                encoding="utf-8",
            )
            malformed = self.launch("--project-root", str(worktree), "close", "one", cwd=outside)
            self.assertEqual(64, malformed.returncode)
            self.assertEqual(b"", malformed.stdout)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-*.json"))))

            settings.write_text(
                '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n[unknown]\n\tmode = on\n'
            )
            invalid = self.launch("--project-root", str(worktree), "root", cwd=outside)
            self.assertEqual(64, invalid.returncode)
            self.assertEqual(b"", invalid.stdout)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))

    def test_cli_retention_counts_existing_mcp_traces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.settings(primary, "on", {})
            directory = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY
            directory.mkdir(mode=0o700)
            mcp_traces = tuple(
                directory / f"pinboard-auto-mcp-{index:04}.json" for index in range(contributor_traces.TRACE_LIMIT)
            )
            for trace in mcp_traces:
                trace.write_bytes(b"x")
            self.age(mcp_traces)
            result = self.launch("--project-root", str(worktree), "root", cwd=Path(temporary))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-*.json"))))
            self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-cli-*.json"))))
            self.assertFalse(mcp_traces[0].exists())

    def test_retention_uses_the_selected_destination_after_mode_turns_off(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            self.settings(primary, "on", {})
            directory = self.choose(primary, None)
            assert directory is not None
            old = tuple(
                directory / f"pinboard-auto-cli-{index:04}.json" for index in range(contributor_traces.TRACE_LIMIT)
            )
            for path in old:
                path.write_bytes(b"x")
            self.age(old)
            settings = primary / ".pinboard" / contributor_traces.SETTINGS_NAME
            result = self.run_injected(
                "--project-root", str(primary), "root", environment={"PINBOARD_TEST_TARGET": f"settings-off:{settings}"}
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(contributor_traces.TRACE_LIMIT, len(tuple(directory.glob("pinboard-auto-*.json"))))
            self.assertFalse(old[0].exists())
            state = contributor_traces.read_project_trace_settings(primary, None)
            assert state is not None
            self.assertEqual("off", state[1].value.unsafe_persist_exact_pinboard_traces)

    def test_unprivate_destination_rejects_before_cli_and_mcp_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, _ = self.project(Path(temporary))
            self.choose(primary, None)
            self.settings(primary, "on", {})
            directory = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "private directory"):
                self.choose(primary, None)
            cli = subprocess.run(
                [str(ROOT / "scripts" / "pinboard"), "--project-root", str(primary), "root"],
                capture_output=True,
                check=False,
            )
            self.assertEqual(64, cli.returncode)
            self.assertEqual(b"", cli.stdout)

            async def mcp_call() -> tuple[bool, dict[str, JsonValue]]:
                parameters = StdioServerParameters(
                    command=str(ROOT / "scripts" / "pinboard"), args=("--mcp",), cwd=ROOT
                )
                async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        server.ITEM_STATUS_TOOL,
                        {
                            "request": {
                                "project_root": str(primary),
                                "work_root": str(primary / ".pinboard"),
                                "operation": "item",
                                "item_id": "one",
                            }
                        },
                    )
                    assert isinstance(result.structured_content, dict)
                    return result.is_error, result.structured_content

            rejected, response = asyncio.run(mcp_call())
            self.assertFalse(rejected)
            self.assertEqual("TRACE_PREFLIGHT_FAILED", response["code"])
            self.assertEqual(str(directory), response["resource"])
            self.assertEqual(False, response["target_ran"])
            self.assertEqual("unchanged", response["effect"])
            self.assertIn("private directory", str(response["message"]))
            self.assertEqual((), tuple(directory.glob("pinboard-auto-*.json")))

    def test_long_lived_mcp_process_reloads_item_mode_before_each_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary, worktree = self.project(Path(temporary))
            self.choose(primary, None)
            self.settings(primary, "off", {"one": "on"})
            directory = primary / ".pinboard" / contributor_traces.TRACE_DIRECTORY

            async def scenario() -> None:
                parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"), cwd=ROOT)
                async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    arguments = {
                        "request": {
                            "project_root": str(worktree),
                            "work_root": str(primary / ".pinboard"),
                            "operation": "item",
                            "item_id": "one",
                        }
                    }
                    await session.call_tool(server.ITEM_STATUS_TOOL, arguments)
                    self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-mcp-*.json"))))
                    self.settings(primary, "off", {"one": "off"})
                    await session.call_tool(server.ITEM_STATUS_TOOL, arguments)
                    self.assertEqual(1, len(tuple(directory.glob("pinboard-auto-mcp-*.json"))))
                    self.settings(primary, "on", {"one": "inherit"})
                    await session.call_tool(server.ITEM_STATUS_TOOL, arguments)
                    self.assertEqual(2, len(tuple(directory.glob("pinboard-auto-mcp-*.json"))))

            asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
