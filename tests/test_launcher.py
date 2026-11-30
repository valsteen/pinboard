import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class LauncherTest(unittest.TestCase):
    def copy_launcher(self, root: Path) -> Path:
        (root / "scripts").mkdir()
        launcher = root / "scripts" / "pinboard"
        shutil.copyfile(ROOT / "scripts" / "pinboard", launcher)
        launcher.chmod(0o755)
        return launcher

    def run_launcher(
        self,
        launcher: Path,
        *arguments: str,
        path: str,
        extra_environment: dict[str, str] | None = None,
        stdin: str = "",
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(launcher), *arguments],
            env={**os.environ, "PATH": path, **(extra_environment or {})},
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_result(
        self,
        result: subprocess.CompletedProcess[str],
        *,
        status: str,
        retry: str,
        effect: str,
        changed_surfaces: list[str],
        upstream_exit_code: int | None,
        next_action_requires: list[str] | None,
        returncode: int = 78,
    ) -> None:
        self.assertEqual(returncode, result.returncode)
        self.assertTrue(result.stdout.endswith("\n"))
        self.assertEqual(1, result.stdout.count("\n"))
        payload = json.loads(result.stdout)
        self.assertEqual(
            {
                "schema": "pinboard-launcher-result/v1",
                "status": status,
                "pinboard_started": False,
                "runtime_location": {"base": "launcher-root", "relative": ".pinboard-runtime"},
                "observations": payload["observations"],
                "upstream_exit_code": upstream_exit_code,
                "retry_disposition": retry,
                "effect_disposition": effect,
                "changed_surfaces": changed_surfaces,
                "next_action": (
                    None
                    if next_action_requires is None
                    else {
                        "launcher": "self",
                        "arguments": ["--prepare-runtime"],
                        "display_command": "scripts/pinboard --prepare-runtime",
                        "requires": next_action_requires,
                    }
                ),
            },
            payload,
        )
        self.assertTrue(payload["observations"])
        self.assertTrue(all(observation and "\n" not in observation for observation in payload["observations"]))

    def write_uv(self, root: Path, body: str) -> Path:
        uv = root / "uv"
        uv.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        uv.chmod(0o755)
        return uv

    def test_native_startup_selects_requested_source_or_private_entry_without_uv(self) -> None:
        for selector, entry in (
            ("--mcp", "pinboard-mcp"),
            ("--claude-subagent-start", "pinboard-claude-subagent-start"),
            ("--claude-session-start", "pinboard-claude-session-start"),
            ("--claude-pre-tool-use", "pinboard-claude-pre-tool-use"),
            ("--claude-post-tool-use", "pinboard-claude-post-tool-use"),
            ("--codex-post-tool-use", "pinboard-codex-post-tool-use"),
            ("--codex-stop", "pinboard-codex-stop"),
            ("--antigravity-session-start", "pinboard-antigravity-session-start"),
            ("--antigravity-pre-tool-use", "pinboard-antigravity-pre-tool-use"),
        ):
            for runtime in (".venv", ".pinboard-runtime/environment"):
                with self.subTest(selector=selector, runtime=runtime), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    launcher = self.copy_launcher(root)
                    executable = root / runtime / "bin" / entry
                    executable.parent.mkdir(parents=True)
                    executable.write_text(
                        '#!/bin/sh\nprintf "native:%s:%s\\n" "$*" "${PINBOARD_LAUNCHER_PATH-unset}"\n', encoding="utf-8"
                    )
                    executable.chmod(0o755)
                    if runtime != ".venv":
                        (root / ".pinboard-runtime" / ".pinboard-ready").touch()
                    result = self.run_launcher(launcher, selector, path="/usr/bin:/bin")
                    self.assertEqual(0, result.returncode)
                    self.assertEqual("native::unset\n", result.stdout)
                    self.assertEqual("", result.stderr)

    def test_hook_context_entry_does_not_enable_missing_mcp_or_accept_extra_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            executable = root / ".pinboard-runtime" / "environment" / "bin" / "pinboard-claude-subagent-start"
            executable.parent.mkdir(parents=True)
            executable.write_text('#!/bin/sh\nprintf "identity-context\\n"\n', encoding="utf-8")
            executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            hook = self.run_launcher(launcher, "--claude-subagent-start", path="/usr/bin:/bin")
            self.assertEqual(0, hook.returncode)
            self.assertEqual("identity-context\n", hook.stdout)
            result = self.run_launcher(launcher, "--mcp", path="/usr/bin:/bin")
            self.assertEqual(78, result.returncode)
            self.assertEqual("", result.stdout)
            self.assertEqual("uv-unavailable", json.loads(result.stderr)["status"])
            for argument in ("--prepare-runtime", "--mcp", "--version", ""):
                extra = self.run_launcher(launcher, "--claude-subagent-start", argument, path="/usr/bin:/bin")
                self.assertEqual(64, extra.returncode)
                self.assertEqual("", extra.stdout)
                self.assertEqual("unchanged", json.loads(extra.stderr)["effect_disposition"])

    def test_preparation_rejects_old_ready_runtime_without_hook_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            runtime = root / ".pinboard-runtime" / "environment" / "bin"
            runtime.mkdir(parents=True)
            for entry in ("pinboard", "pinboard-mcp"):
                executable = runtime / entry
                executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n',
            )
            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(78, result.returncode)
            self.assertEqual("runtime-entrypoint-invalid", json.loads(result.stdout)["status"])
            self.assertIn("pinboard-claude-subagent-start", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def test_parent_context_entry_preserves_independent_mcp_gate_and_rejects_extra_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            executable = root / ".pinboard-runtime" / "environment" / "bin" / "pinboard-claude-session-start"
            executable.parent.mkdir(parents=True)
            executable.write_text('#!/bin/sh\nprintf "parent-context\\n"\n', encoding="utf-8")
            executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            parent = self.run_launcher(launcher, "--claude-session-start", path="/usr/bin:/bin")
            self.assertEqual(0, parent.returncode)
            self.assertEqual("parent-context\n", parent.stdout)
            mcp = self.run_launcher(launcher, "--mcp", path="/usr/bin:/bin")
            self.assertEqual(78, mcp.returncode)
            self.assertEqual("", mcp.stdout)
            self.assertEqual("uv-unavailable", json.loads(mcp.stderr)["status"])
            for argument in ("--prepare-runtime", "--mcp", "--claude-subagent-start", "--version", ""):
                extra = self.run_launcher(launcher, "--claude-session-start", argument, path="/usr/bin:/bin")
                self.assertEqual(64, extra.returncode)
                self.assertEqual("", extra.stdout)
                self.assertEqual("unchanged", json.loads(extra.stderr)["effect_disposition"])

    def test_permission_entry_preserves_independent_mcp_gate_and_rejects_extra_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            missing = self.run_launcher(launcher, "--claude-pre-tool-use", path="/usr/bin:/bin")
            self.assertEqual(78, missing.returncode)
            self.assertEqual("", missing.stdout)
            self.assertEqual("runtime-preparation-required", json.loads(missing.stderr)["status"])
            executable = root / ".pinboard-runtime" / "environment" / "bin" / "pinboard-claude-pre-tool-use"
            executable.parent.mkdir(parents=True)
            executable.write_text('#!/bin/sh\nprintf "permission-decision\\n"\n', encoding="utf-8")
            executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            permission = self.run_launcher(launcher, "--claude-pre-tool-use", path="/usr/bin:/bin")
            self.assertEqual(0, permission.returncode)
            self.assertEqual("permission-decision\n", permission.stdout)
            mcp = self.run_launcher(launcher, "--mcp", path="/usr/bin:/bin")
            self.assertEqual(78, mcp.returncode)
            self.assertEqual("", mcp.stdout)
            self.assertEqual("uv-unavailable", json.loads(mcp.stderr)["status"])
            for argument in ("--prepare-runtime", "--mcp", "--claude-session-start", "--version", ""):
                extra = self.run_launcher(launcher, "--claude-pre-tool-use", argument, path="/usr/bin:/bin")
                self.assertEqual(64, extra.returncode)
                self.assertEqual("", extra.stdout)
                self.assertEqual("invalid-startup-arguments", json.loads(extra.stderr)["status"])
                self.assertEqual("unchanged", json.loads(extra.stderr)["effect_disposition"])

    def test_preparation_rejects_previous_ready_runtime_without_permission_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            runtime = root / ".pinboard-runtime" / "environment" / "bin"
            runtime.mkdir(parents=True)
            previous_entries = (
                "pinboard",
                "pinboard-mcp",
                "pinboard-claude-subagent-start",
                "pinboard-claude-session-start",
            )
            for entry in previous_entries:
                executable = runtime / entry
                executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            stale = self.run_launcher(launcher, "--claude-pre-tool-use", path="/usr/bin:/bin")
            self.assertEqual(78, stale.returncode)
            self.assertEqual("", stale.stdout)
            self.assertEqual("runtime-preparation-required", json.loads(stale.stderr)["status"])
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                + "".join(
                    f'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/{entry}"\n'
                    for entry in previous_entries[1:]
                ),
            )
            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(78, result.returncode)
            self.assertEqual("runtime-entrypoint-invalid", json.loads(result.stdout)["status"])
            self.assertIn("pinboard-claude-pre-tool-use", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def parent_context(self, result: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(1, result.stdout.count("\n"))
        output = json.loads(result.stdout)
        self.assertEqual({"hookSpecificOutput"}, set(output))
        context = output["hookSpecificOutput"]
        self.assertEqual({"hookEventName", "additionalContext"}, set(context))
        self.assertEqual("SessionStart", context["hookEventName"])
        self.assertNotIn("\n", context["additionalContext"])
        return str(context["additionalContext"])

    def prepared_entries_uv_body(self) -> str:
        return (
            'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
            "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
            "cat > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start\" <<'ENTRY'\n"
            "#!/bin/sh\n"
            'printf \'prepared:%s stdin:%s\\n\' "$PINBOARD_RUNTIME_PREPARED_NOW" "$(cat)"\n'
            "ENTRY\n"
            'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-pre-tool-use"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-post-tool-use"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-post-tool-use"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-stop"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-session-start"\n'
            'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-pre-tool-use"\n'
        )

    def test_parent_context_entry_names_manual_route_without_uv_and_changes_nothing(self) -> None:
        for path_root in ("plain", 'quote"d back\\slash'):
            with self.subTest(path_root=path_root), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / path_root
                root.mkdir()
                launcher = self.copy_launcher(root)
                before = tuple(sorted(root.rglob("*")))
                parent = self.run_launcher(launcher, "--claude-session-start", path="/usr/bin:/bin")
                context = self.parent_context(parent)
                self.assertIn("uv is not on PATH", context)
                self.assertIn(f"{root}/scripts/pinboard --prepare-runtime", context)
                self.assertIn(f"{root}/.pinboard-runtime", context)
                self.assertEqual("runtime-preparation-required", json.loads(parent.stderr)["status"])
                self.assertEqual(before, tuple(sorted(root.rglob("*"))))
                worker = self.run_launcher(launcher, "--claude-subagent-start", path="/usr/bin:/bin")
                self.assertEqual(78, worker.returncode)
                self.assertEqual("", worker.stdout)
                self.assertEqual("runtime-preparation-required", json.loads(worker.stderr)["status"])

    def test_antigravity_session_entry_names_manual_route_in_injected_step_without_uv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            before = tuple(sorted(root.rglob("*")))
            result = self.run_launcher(launcher, "--antigravity-session-start", path="/usr/bin:/bin")
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(1, result.stdout.count("\n"))
            output = json.loads(result.stdout)
            self.assertEqual({"injectSteps"}, set(output))
            self.assertEqual(1, len(output["injectSteps"]))
            step = output["injectSteps"][0]
            self.assertEqual({"systemMessage"}, set(step))
            self.assertEqual({"systemMessage"}, set(step["systemMessage"]))
            context = step["systemMessage"]["systemMessage"]
            self.assertIn("uv is not on PATH", context)
            self.assertIn(f"{root}/scripts/pinboard --prepare-runtime", context)
            self.assertNotIn("Claude Code", context)
            self.assertEqual("runtime-preparation-required", json.loads(result.stderr)["status"])
            self.assertEqual(before, tuple(sorted(root.rglob("*"))))
            claude_permission = self.run_launcher(launcher, "--claude-pre-tool-use", path="/usr/bin:/bin")
            self.assertEqual(78, claude_permission.returncode)
            self.assertEqual("", claude_permission.stdout)
            self.assertEqual("runtime-preparation-required", json.loads(claude_permission.stderr)["status"])
            for server_name, tool_name, decision in (
                ("pinboard_pinboard", "pinboard_close", "force_ask"),
                ("pinboard_pinboard", "pinboard_overview", "ask"),
                ("other_server", "other_tool", "ask"),
            ):
                with self.subTest(tool_name=tool_name, server_name=server_name):
                    event = {
                        "conversationId": "conversation",
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": server_name, "ToolName": tool_name, "Arguments": {"text": "probe"}},
                        },
                    }
                    permission = self.run_launcher(
                        launcher, "--antigravity-pre-tool-use", path="/usr/bin:/bin", stdin=json.dumps(event)
                    )
                    self.assertEqual(0, permission.returncode, permission.stderr)
                    self.assertEqual(decision, json.loads(permission.stdout)["decision"])
                    self.assertEqual("runtime-preparation-required", json.loads(permission.stderr)["status"])
            self.assertEqual(before, tuple(sorted(root.rglob("*"))))
            for selector in ("--claude-post-tool-use", "--codex-post-tool-use", "--codex-stop"):
                with self.subTest(selector=selector):
                    post_tool = self.run_launcher(launcher, selector, path="/usr/bin:/bin")
                    self.assertEqual(0, post_tool.returncode)
                    self.assertEqual("", post_tool.stdout)
                    self.assertEqual("", post_tool.stderr)
            self.assertEqual(before, tuple(sorted(root.rglob("*"))))
            for argument in ("--prepare-runtime", "--mcp", "--claude-session-start", "--version", ""):
                with self.subTest(argument=argument):
                    extra = self.run_launcher(launcher, "--antigravity-session-start", argument, path="/usr/bin:/bin")
                    self.assertEqual(64, extra.returncode)
                    self.assertEqual("", extra.stdout)
                    self.assertEqual("invalid-startup-arguments", json.loads(extra.stderr)["status"])

    def test_antigravity_session_entry_prepares_runtime_once_then_runs_prepared_entry_with_event(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            calls = root / "uv-calls"
            copied_entry = 'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/{}"\n'
            body = self.prepared_entries_uv_body().replace(
                copied_entry.format("pinboard-antigravity-session-start"), ""
            ).replace("pinboard-claude-session-start", "pinboard-antigravity-session-start") + copied_entry.format(
                "pinboard-claude-session-start"
            )
            self.write_uv(root, f'echo "$@" >> "{calls}"\n' + body)
            started = subprocess.run(
                [str(launcher), "--antigravity-session-start"],
                input="native-event",
                env={**os.environ, "PATH": f"{root}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, started.returncode, started.stderr)
            self.assertEqual("prepared:1 stdin:native-event\n", started.stdout)
            self.assertTrue((root / ".pinboard-runtime" / ".pinboard-ready").exists())
            self.assertEqual(1, len(calls.read_text(encoding="utf-8").splitlines()))

    def test_parent_context_entry_prepares_runtime_once_then_runs_prepared_entry_with_event(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            calls = root / "uv-calls"
            self.write_uv(root, f'echo "$@" >> "{calls}"\n' + self.prepared_entries_uv_body())
            parent = subprocess.run(
                [str(launcher), "--claude-session-start"],
                input="native-event",
                env={**os.environ, "PATH": f"{root}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, parent.returncode, parent.stderr)
            self.assertEqual("prepared:1 stdin:native-event\n", parent.stdout)
            self.assertEqual("", parent.stderr)
            self.assertTrue((root / ".pinboard-runtime" / ".pinboard-ready").exists())
            self.assertFalse((root / ".pinboard-runtime" / ".preparing").exists())
            self.assertEqual(1, len(calls.read_text(encoding="utf-8").splitlines()))
            again = self.run_launcher(launcher, "--claude-session-start", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(0, again.returncode)
            self.assertEqual("prepared: stdin:\n", again.stdout)
            self.assertEqual(1, len(calls.read_text(encoding="utf-8").splitlines()))

    def test_parent_context_entry_reports_failed_or_concurrent_preparation_without_readiness(self) -> None:
        with self.subTest(state="sync-failed"), tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(root, "echo sensitive-sync-detail >&2\nexit 3\n")
            parent = self.run_launcher(launcher, "--claude-session-start", path=f"{root}:/usr/bin:/bin")
            context = self.parent_context(parent)
            self.assertIn("failed with status runtime-sync-failed", context)
            self.assertIn(f"{root}/scripts/pinboard --prepare-runtime", context)
            self.assertNotIn("sensitive-sync-detail", parent.stdout)
            self.assertIn("sensitive-sync-detail", parent.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())
            self.assertFalse((root / ".pinboard-runtime" / ".preparing").exists())
        with self.subTest(state="locked"), tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            lock = root / ".pinboard-runtime" / ".preparing"
            lock.mkdir(parents=True)
            sentinel = root / "uv-was-called"
            self.write_uv(root, f'touch "{sentinel}"\n')
            parent = self.run_launcher(launcher, "--claude-session-start", path=f"{root}:/usr/bin:/bin")
            context = self.parent_context(parent)
            self.assertIn(".pinboard-runtime/.preparing", str(json.loads(parent.stderr)["observations"]))
            self.assertIn(str(lock), context)
            self.assertFalse(sentinel.exists())
            self.assertTrue(lock.is_dir())

    def test_parent_context_preserves_runtime_and_lock_access_diagnoses(self) -> None:
        for resource, arguments in ((".pinboard-runtime", "-p "), (".pinboard-runtime/.preparing", "")):
            with self.subTest(resource=resource), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launcher = self.copy_launcher(root)
                sentinel = root / "uv-was-called"
                self.write_uv(root, f'touch "{sentinel}"\n')
                denied_mkdir = root / "mkdir"
                denied_mkdir.write_text(
                    f'#!/bin/sh\nif [ "$*" = "{arguments}{root}/{resource}" ]; then exit 41; fi\nexec /bin/mkdir "$@"\n',
                    encoding="utf-8",
                )
                denied_mkdir.chmod(0o755)
                parent = self.run_launcher(launcher, "--claude-session-start", path=f"{root}:/usr/bin:/bin")
                context = self.parent_context(parent)
                diagnostic = json.loads(parent.stderr)
                self.assertEqual("runtime-preparation-required", diagnostic["status"])
                self.assertIn(resource, str(diagnostic["observations"]))
                self.assertIn("write access", str(diagnostic["observations"]))
                self.assertIn("write access", context)
                self.assertEqual("unchanged", diagnostic["effect_disposition"])
                self.assertFalse(sentinel.exists())
                self.assertFalse((root / ".pinboard-runtime" / ".preparing").exists())

    def test_preparation_rejects_previous_ready_runtime_without_parent_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            runtime = root / ".pinboard-runtime" / "environment" / "bin"
            runtime.mkdir(parents=True)
            for entry in ("pinboard", "pinboard-mcp", "pinboard-claude-subagent-start"):
                executable = runtime / entry
                executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                executable.chmod(0o755)
            (root / ".pinboard-runtime" / ".pinboard-ready").touch()
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n',
            )
            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(78, result.returncode)
            self.assertEqual("runtime-entrypoint-invalid", json.loads(result.stdout)["status"])
            self.assertIn("pinboard-claude-session-start", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def test_mcp_missing_or_partial_entry_prepares_and_starts_without_protocol_contamination(self) -> None:
        for state in ("missing", "cli-only", "marker-only", "entry-only"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launcher = self.copy_launcher(root)
                private = root / ".pinboard-runtime"
                private.mkdir()
                if state in ("cli-only", "marker-only"):
                    (private / ".pinboard-ready").touch()
                if state in ("cli-only", "entry-only"):
                    executable = (
                        private / "environment" / "bin" / ("pinboard" if state == "cli-only" else "pinboard-mcp")
                    )
                    executable.parent.mkdir(parents=True)
                    executable.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
                    executable.chmod(0o755)
                self.write_uv(
                    root,
                    'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                    'printf \'#!/bin/sh\\nif [ "$1" = "--version" ]; then printf "pinboard 0.1.0\\n"; fi\\n\' '
                    '> "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                    'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                    'printf \'#!/bin/sh\\nprintf "mcp-started\\n"\\n\' > "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                    'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-pre-tool-use"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-post-tool-use"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-post-tool-use"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-stop"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-session-start"\n'
                    'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-pre-tool-use"\n',
                )
                result = self.run_launcher(launcher, "--mcp", path=f"{root}:/usr/bin:/bin")
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual("mcp-started\n", result.stdout)
                preparation = json.loads(result.stderr)
                self.assertEqual("pinboard-launcher-result/v1", preparation["schema"])
                self.assertEqual("runtime-ready", preparation["status"])
                self.assertEqual([".pinboard-runtime"], preparation["changed_surfaces"])
                self.assertTrue((private / ".pinboard-ready").exists())

    def test_mcp_held_preparation_lock_returns_unchanged_result_without_uv_or_server(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            lock = root / ".pinboard-runtime" / ".preparing"
            lock.mkdir(parents=True)
            sentinel = root / "uv-was-called"
            self.write_uv(root, f'touch "{sentinel}"\n')

            result = self.run_launcher(launcher, "--mcp", path=f"{root}:/usr/bin:/bin")

            self.assertEqual(78, result.returncode)
            self.assertEqual("", result.stdout)
            self.assertEqual("runtime-preparation-required", json.loads(result.stderr)["status"])
            self.assertEqual("run-preparation", json.loads(result.stderr)["retry_disposition"])
            self.assertIn(".pinboard-runtime/.preparing", str(json.loads(result.stderr)["observations"]))
            self.assertFalse(sentinel.exists())

    def test_explicit_preparation_honors_held_lock_without_running_uv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            lock = root / ".pinboard-runtime" / ".preparing"
            lock.mkdir(parents=True)
            sentinel = root / "uv-was-called"
            self.write_uv(root, f'touch "{sentinel}"\n')

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")

            self.assertEqual(78, result.returncode)
            self.assertEqual("", result.stderr)
            self.assertEqual("runtime-preparation-required", json.loads(result.stdout)["status"])
            self.assertIn(".pinboard-runtime/.preparing", str(json.loads(result.stdout)["observations"]))
            self.assertFalse(sentinel.exists())
            self.assertTrue(lock.is_dir())

    def test_mcp_missing_uv_keeps_runtime_unchanged_and_protocol_stdout_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            before = tuple(root.rglob("*"))

            result = self.run_launcher(launcher, "--mcp", path="/usr/bin:/bin")

            self.assertEqual(78, result.returncode)
            self.assertEqual("", result.stdout)
            self.assertEqual("uv-unavailable", json.loads(result.stderr)["status"])
            self.assertEqual(before, tuple(root.rglob("*")))

    def test_mcp_rejects_every_additional_startup_argument_before_effect(self) -> None:
        for argument in ("--version", "--prepare-runtime", "status", "--project-root", "--mcp", ""):
            with self.subTest(argument=argument), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                launcher = self.copy_launcher(root)
                result = self.run_launcher(launcher, "--mcp", argument, path="/usr/bin:/bin")
                self.assertEqual(64, result.returncode)
                self.assertEqual("", result.stdout)
                payload = json.loads(result.stderr)
                self.assertEqual("invalid-startup-arguments", payload["status"])
                self.assertEqual("unchanged", payload["effect_disposition"])
                self.assertEqual([], payload["changed_surfaces"])
                self.assertFalse(payload["pinboard_started"])
                self.assertFalse((root / ".pinboard-runtime").exists())

    def test_preparation_does_not_mark_cli_only_runtime_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n',
            )
            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(78, result.returncode)
            payload = json.loads(result.stdout)
            self.assertEqual("runtime-entrypoint-invalid", payload["status"])
            self.assertIn("pinboard-mcp", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def test_ready_source_environment_bypasses_uv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            executable = root / ".venv" / "bin" / "pinboard"
            executable.parent.mkdir(parents=True)
            executable.write_text(
                '#!/bin/sh\nprintf "source:%s\\n" "$*"\n',
                encoding="utf-8",
            )
            executable.chmod(0o755)
            self.write_uv(root, 'printf "uv:%s\\n" "$*"\n')

            result = self.run_launcher(launcher, "status", "--json", path=f"{root}:/usr/bin:/bin")

            self.assertEqual(0, result.returncode)
            self.assertEqual("source:status --json\n", result.stdout)
            self.assertEqual("", result.stderr)

    def test_cli_call_starts_one_runtime_process_that_alone_learns_the_launcher_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            launcher = self.copy_launcher(root)
            starts = root / "starts"
            executable = root / ".venv" / "bin" / "pinboard"
            executable.parent.mkdir(parents=True)
            executable.write_text(
                f'#!/bin/sh\nprintf "%s|%s\\n" "${{PINBOARD_LAUNCHER_PATH-unset}}" "$*" >> "{starts}"\n',
                encoding="utf-8",
            )
            executable.chmod(0o755)
            project = root / "project"
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / ".pinboard").mkdir()
            (project / ".git" / "info" / "exclude").write_text("/.pinboard/\n", encoding="utf-8")
            settings = project / ".pinboard" / "contributor-traces.config"
            for mode in ("off", "on"):
                with self.subTest(mode=mode):
                    starts.unlink(missing_ok=True)
                    settings.write_text(
                        f'[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = {mode}\n', encoding="utf-8"
                    )
                    before = settings.read_bytes()
                    result = self.run_launcher(launcher, "--project-root", str(project), "status", path="/usr/bin:/bin")
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(f"{launcher}|--project-root {project} status\n", starts.read_text())
                    self.assertEqual(before, settings.read_bytes())
                    self.assertEqual(
                        ["contributor-traces.config"], sorted(path.name for path in settings.parent.iterdir())
                    )
            starts.unlink()
            manual = ("--capture-evidence", str(root / "capture.json"), "--safe-to-persist-exactly", "--", "status")
            result = self.run_launcher(launcher, *manual, path="/usr/bin:/bin")
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(f"{launcher}|{' '.join(manual)}\n", starts.read_text())

    def test_preparation_verification_and_protocol_entries_do_not_receive_the_launcher_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            launcher = self.copy_launcher(root)
            starts = root / "starts"
            entries = (
                "pinboard",
                "pinboard-mcp",
                "pinboard-claude-subagent-start",
                "pinboard-claude-session-start",
                "pinboard-claude-pre-tool-use",
                "pinboard-claude-post-tool-use",
                "pinboard-codex-post-tool-use",
                "pinboard-codex-stop",
                "pinboard-antigravity-session-start",
                "pinboard-antigravity-pre-tool-use",
            )
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                + "".join(
                    f'printf \'#!/bin/sh\\nprintf "{entry}|%%s|%%s\\\\n" "${{PINBOARD_LAUNCHER_PATH-unset}}" "$*" >> "{starts}"\\n\''
                    f' > "$UV_PROJECT_ENVIRONMENT/bin/{entry}"\nchmod +x "$UV_PROJECT_ENVIRONMENT/bin/{entry}"\n'
                    for entry in entries
                ),
            )
            prepared = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(0, prepared.returncode, prepared.stderr)
            self.assertEqual("pinboard|unset|--version\n", starts.read_text())
            for selector in ("--mcp", "--claude-subagent-start", "--antigravity-pre-tool-use"):
                self.assertEqual(0, self.run_launcher(launcher, selector, path="/usr/bin:/bin").returncode)
            self.assertEqual(0, self.run_launcher(launcher, "status", path="/usr/bin:/bin").returncode)
            self.assertEqual(
                [
                    "pinboard|unset|--version",
                    "pinboard-mcp|unset|",
                    "pinboard-claude-subagent-start|unset|",
                    "pinboard-antigravity-pre-tool-use|unset|",
                    f"pinboard|{launcher}|status",
                ],
                starts.read_text().splitlines(),
            )

    def test_normal_launch_requires_explicit_preparation_without_invoking_uv(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            sentinel = root / "uv-was-called"
            self.write_uv(root, f'touch "{sentinel}"\n')

            result = self.run_launcher(launcher, "status", "--json", path=f"{root}:/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-preparation-required",
                retry="run-preparation",
                effect="unchanged",
                changed_surfaces=[],
                upstream_exit_code=None,
                next_action_requires=["uv and write access to launcher-root .pinboard-runtime"],
            )
            self.assertEqual("", result.stderr)
            self.assertFalse(sentinel.exists())

    def test_partial_private_runtime_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            executable = root / ".pinboard-runtime" / "environment" / "bin" / "pinboard"
            executable.parent.mkdir(parents=True)
            executable.write_text('#!/bin/sh\nprintf "partial\\n"\n', encoding="utf-8")
            executable.chmod(0o755)

            result = self.run_launcher(launcher, "status", path="/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-preparation-required",
                retry="run-preparation",
                effect="unchanged",
                changed_surfaces=[],
                upstream_exit_code=None,
                next_action_requires=["uv and write access to launcher-root .pinboard-runtime"],
            )
            self.assertEqual("", result.stderr)

    def test_preparation_reports_missing_uv_without_changing_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)

            result = self.run_launcher(launcher, "--prepare-runtime", path="/usr/bin:/bin")

            self.assert_result(
                result,
                status="uv-unavailable",
                retry="correct-environment",
                effect="unchanged",
                changed_surfaces=[],
                upstream_exit_code=None,
                next_action_requires=["uv"],
            )
            self.assertEqual("", result.stderr)
            self.assertFalse((root / ".pinboard-runtime").exists())

    def test_preparation_reports_unavailable_runtime_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            (root / ".pinboard-runtime").mkdir()
            self.write_uv(root, "exit 0\n")
            denied_rm = root / "rm"
            denied_rm.write_text('#!/bin/sh\nprintf "runtime write denied\\n" >&2\nexit 41\n', encoding="utf-8")
            denied_rm.chmod(0o755)

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-write-unavailable",
                retry="authorize-runtime-write",
                effect="potentially-changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=41,
                next_action_requires=["write access to launcher-root .pinboard-runtime"],
            )
            self.assertEqual("runtime write denied\n", result.stderr)

    def test_preparation_keeps_diagnostics_inside_private_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            (root / ".pinboard-runtime-preparation-output").mkdir()
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-pre-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-stop"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-pre-tool-use"\n',
            )

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-ready",
                retry="retry-original-command",
                effect="changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=None,
                next_action_requires=None,
                returncode=0,
            )
            self.assertEqual("", result.stderr)
            self.assertTrue((root / ".pinboard-runtime-preparation-output").is_dir())

    def test_preparation_reports_ready_marker_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                'mkdir "$READY_MARKER"\n'
                "printf '#!/bin/sh\\nexit 0\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-pre-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-stop"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-pre-tool-use"\n',
            )

            result = self.run_launcher(
                launcher,
                "--prepare-runtime",
                path=f"{root}:/usr/bin:/bin",
                extra_environment={"READY_MARKER": str(root / ".pinboard-runtime" / ".pinboard-ready")},
            )
            upstream_exit_code = json.loads(result.stdout)["upstream_exit_code"]

            self.assertIsInstance(upstream_exit_code, int)
            self.assertGreaterEqual(upstream_exit_code, 1)
            self.assertLessEqual(upstream_exit_code, 255)
            self.assert_result(
                result,
                status="runtime-write-unavailable",
                retry="authorize-runtime-write",
                effect="potentially-changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=upstream_exit_code,
                next_action_requires=["write access to launcher-root .pinboard-runtime"],
            )

    def test_preparation_reports_failed_locked_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(root, 'printf "sync stdout\\n"\nprintf "sync stderr\\n" >&2\nexit 23\n')

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-sync-failed",
                retry="correct-environment",
                effect="potentially-changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=23,
                next_action_requires=["a corrected uv environment/cache"],
            )
            self.assertEqual("sync stdout\nsync stderr\n", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

            mcp = self.run_launcher(launcher, "--mcp", path=f"{root}:/usr/bin:/bin")
            self.assertEqual(78, mcp.returncode)
            self.assertEqual("", mcp.stdout)
            self.assertIn("sync stdout\nsync stderr\n", mcp.stderr)
            self.assertEqual("runtime-sync-failed", json.loads(mcp.stderr.splitlines()[-1])["status"])

    def test_preparation_reports_invalid_private_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(
                root,
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                'printf \'#!/bin/sh\\nprintf "invalid stdout\\n"\\nprintf "invalid stderr\\n" >&2\\nexit 37\\n\' '
                '> "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n',
            )

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")

            self.assert_result(
                result,
                status="runtime-entrypoint-invalid",
                retry="correct-environment",
                effect="potentially-changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=37,
                next_action_requires=["a valid locked runtime"],
            )
            self.assertEqual("invalid stdout\ninvalid stderr\n", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def test_preparation_preserves_missing_private_entrypoint_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            self.write_uv(root, "exit 0\n")

            result = self.run_launcher(launcher, "--prepare-runtime", path=f"{root}:/usr/bin:/bin")
            executable = root / ".pinboard-runtime" / "environment" / "bin" / "pinboard"
            upstream_exit_code = json.loads(result.stdout)["upstream_exit_code"]

            self.assertIsInstance(upstream_exit_code, int)
            self.assertGreaterEqual(upstream_exit_code, 1)
            self.assertLessEqual(upstream_exit_code, 255)
            self.assert_result(
                result,
                status="runtime-entrypoint-invalid",
                retry="correct-environment",
                effect="potentially-changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=upstream_exit_code,
                next_action_requires=["a valid locked runtime"],
            )
            self.assertIn(str(executable), result.stderr)
            self.assertNotIn("prepared Pinboard entry point is not executable", result.stderr)
            self.assertFalse((root / ".pinboard-runtime" / ".pinboard-ready").exists())

    def test_preparation_creates_and_reuses_private_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = self.copy_launcher(root)
            trace = root / "uv-trace"
            self.write_uv(
                root,
                'printf "%s\\n%s\\n%s\\n" "$*" "$UV_PROJECT_ENVIRONMENT" "$PYTHONDONTWRITEBYTECODE" > "$TRACE_FILE"\n'
                'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
                'printf \'#!/bin/sh\\nif [ "$1" = "--version" ]; then printf "pinboard 0.1.0\\n"; exit 0; fi\\n'
                'printf "private:%%s\\n" "$*"\\n\' > "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard"\n'
                "printf '#!/bin/sh\\nexit 99\\n' > \"$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp\"\n"
                'chmod +x "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-subagent-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-pre-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-claude-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-post-tool-use"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-codex-stop"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-session-start"\n'
                'cp "$UV_PROJECT_ENVIRONMENT/bin/pinboard-mcp" "$UV_PROJECT_ENVIRONMENT/bin/pinboard-antigravity-pre-tool-use"\n',
            )
            environment = {"TRACE_FILE": str(trace)}

            prepared = self.run_launcher(
                launcher,
                "--prepare-runtime",
                path=f"{root}:/usr/bin:/bin",
                extra_environment=environment,
            )

            self.assert_result(
                prepared,
                status="runtime-ready",
                retry="retry-original-command",
                effect="changed",
                changed_surfaces=[".pinboard-runtime"],
                upstream_exit_code=None,
                next_action_requires=None,
                returncode=0,
            )
            self.assertEqual("", prepared.stderr)
            self.assertEqual(
                f"sync --locked --no-dev --project {root}\n{root / '.pinboard-runtime' / 'environment'}\n1\n",
                trace.read_text(encoding="utf-8"),
            )
            self.assertTrue((root / ".pinboard-runtime" / ".pinboard-ready").is_file())
            self.assertFalse((root / ".pinboard-runtime" / ".preparation-output").exists())

            launched = self.run_launcher(
                launcher,
                "status",
                "--json",
                path="/usr/bin:/bin",
                extra_environment={"UV_CACHE_DIR": str(root / "unusable-cache")},
            )
            self.assertEqual(0, launched.returncode)
            self.assertEqual("private:status --json\n", launched.stdout)
            self.assertEqual("", launched.stderr)

            already_ready = self.run_launcher(launcher, "--prepare-runtime", path="/usr/bin:/bin")
            self.assert_result(
                already_ready,
                status="runtime-already-ready",
                retry="retry-original-command",
                effect="unchanged",
                changed_surfaces=[],
                upstream_exit_code=None,
                next_action_requires=None,
                returncode=0,
            )
            self.assertEqual("", already_ready.stderr)


if __name__ == "__main__":
    unittest.main()
