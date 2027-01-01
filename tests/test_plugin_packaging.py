import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from pinboard import antigravity_hook, claude_hook
from tests.support import JsonObject, JsonValue

ROOT = Path(__file__).resolve().parent.parent


def expected_xdg_runtime(plugin_root: Path, xdg_cache_home: Path) -> tuple[str, Path]:
    canonical = plugin_root.resolve()
    root_hash = hashlib.sha256(os.fsencode(str(canonical))).hexdigest()[:16]
    pyproject = canonical / "pyproject.toml"
    uv_lock = canonical / "uv.lock"
    pyproject_sha = hashlib.sha256(pyproject.read_bytes()).hexdigest() if pyproject.is_file() else "missing"
    uv_lock_sha = hashlib.sha256(uv_lock.read_bytes()).hexdigest() if uv_lock.is_file() else "missing"
    lock_hash = hashlib.sha256(f"pyproject.toml:{pyproject_sha}\nuv.lock:{uv_lock_sha}\n".encode()).hexdigest()[:16]
    key = f"{root_hash}-{lock_hash}"
    return key, xdg_cache_home / "pinboard" / "runtimes" / key


def isolated_xdg_environment(xdg_cache_home: Path, runtime: str) -> dict[str, str]:
    uv_cache_dir = os.environ.get("UV_CACHE_DIR")
    if uv_cache_dir is None or uv_cache_dir == "":
        uv_cache_dir = subprocess.run(["uv", "cache", "dir"], check=True, capture_output=True, text=True).stdout.strip()
    return {
        **os.environ,
        "PINBOARD_RUNTIME": runtime,
        "UV_CACHE_DIR": uv_cache_dir,
        "XDG_CACHE_HOME": str(xdg_cache_home),
    }


def set_tree_writable(root: Path, *, writable: bool) -> None:
    paths = sorted(root.rglob("*"), key=lambda path: len(path.parts), reverse=not writable)
    for path in (root, *paths) if writable else (*paths, root):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            continue
        if writable:
            path.chmod(stat.S_IMODE(mode) | stat.S_IWUSR)
        else:
            path.chmod(stat.S_IMODE(mode) & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def subagent_start_event() -> dict[str, str]:
    return {
        "agent_id": "native-worker",
        "agent_type": "general-purpose",
        "cwd": "/sensitive/native-project",
        "hook_event_name": "SubagentStart",
        "session_id": "sensitive-parent-session",
        "transcript_path": "/sensitive/native-transcript.jsonl",
    }


def session_start_event() -> dict[str, str]:
    return {
        "cwd": "/sensitive/native-project",
        "hook_event_name": "SessionStart",
        "session_id": "actual-local-parent",
        "transcript_path": "/sensitive/native-transcript.jsonl",
    }


def pre_tool_use_event(cwd: Path) -> dict[str, str]:
    return {
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "session_id": "sensitive-parent-session",
        "tool_name": "mcp__plugin_pinboard_pinboard__pinboard_overview",
        "transcript_path": "/sensitive/native-transcript.jsonl",
    }


def antigravity_session_start_event() -> JsonObject:
    return {
        "conversationId": "65a31c31-5fba-4d85-8461-1df5645b9994",
        "workspacePaths": ["/sensitive/native-project"],
        "transcriptPath": "/sensitive/native-transcript.jsonl",
        "artifactDirectoryPath": "/sensitive/native-artifacts",
        "modelName": "sensitive-model-name",
        "lastUserInput": "sensitive user input",
    }


def antigravity_tool_event(server_name: str, tool_name: str) -> JsonObject:
    return {
        "conversationId": "sensitive-conversation",
        "workspacePaths": ["/sensitive/native-project"],
        "transcriptPath": "/sensitive/native-transcript.jsonl",
        "artifactDirectoryPath": "/sensitive/native-artifacts",
        "modelName": "sensitive-model-name",
        "lastUserInput": "sensitive user input",
        "stepIdx": 4,
        "toolCall": {
            "name": "call_mcp_tool",
            "args": {
                "ServerName": server_name,
                "ToolName": tool_name,
                "Arguments": {"project_root": "/sensitive/root"},
            },
        },
    }


def copied_repository_payload(source_root: Path, destination: Path) -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=source_root,
        check=True,
        capture_output=True,
    ).stdout
    deleted = set(
        subprocess.run(
            ["git", "ls-files", "-z", "--deleted"],
            cwd=source_root,
            check=True,
            capture_output=True,
        ).stdout.split(b"\0")
    )
    for raw_path in listed.split(b"\0"):
        if not raw_path or raw_path in deleted:
            continue
        relative_path = Path(os.fsdecode(raw_path))
        source = source_root / relative_path
        target = destination / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            target.symlink_to(source.readlink())
        else:
            shutil.copy2(source, target)


def tree_fingerprint(root: Path) -> tuple[tuple[str, str, int, str, str], ...]:
    entries: list[tuple[str, str, int, str, str]] = []
    for path in sorted(root.rglob("*")):
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            kind, target, content = "symlink", str(path.readlink()), ""
        elif stat.S_ISREG(metadata.st_mode):
            kind, target, content = "file", "", hashlib.sha256(path.read_bytes()).hexdigest()
        elif stat.S_ISDIR(metadata.st_mode):
            kind, target, content = "directory", "", ""
        else:
            raise ValueError(f"unsupported copied payload entry: {path}")
        entries.append((path.relative_to(root).as_posix(), kind, stat.S_IMODE(metadata.st_mode), target, content))
    return tuple(entries)


class PluginPackagingTests(unittest.TestCase):
    def test_installed_transaction_imports_in_a_cold_process(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-c", "from pinboard.adapters.sqlite.persistence import SQLiteWorkTransaction"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_owned_hook_output_rejects_undeclared_fields_and_event_kinds(self) -> None:
        context: JsonObject = {"hookEventName": "SessionStart", "additionalContext": "parent-context"}
        for value in (
            {"hookSpecificOutput": context, "unknown": True},
            {"hookSpecificOutput": {**context, "unknown": True}},
            {"hookSpecificOutput": {**context, "hookEventName": "SessionEnd"}},
        ):
            with self.subTest(value=value), self.assertRaises(msgspec.ValidationError):
                msgspec.json.decode(json.dumps(value), type=claude_hook.HookOutput)
        decision: JsonObject = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": "reason",
        }
        for value in (
            {"hookSpecificOutput": decision, "unknown": True},
            {"hookSpecificOutput": {**decision, "unknown": True}},
            {"hookSpecificOutput": {**decision, "hookEventName": "SessionStart"}},
            {"hookSpecificOutput": {**decision, "permissionDecision": "deny"}},
            {"hookSpecificOutput": {**decision, "permissionDecision": "ask"}},
            {"hookSpecificOutput": {**decision, "permissionDecision": "defer"}},
            {"hookSpecificOutput": context},
        ):
            with self.subTest(value=value), self.assertRaises(msgspec.ValidationError):
                msgspec.json.decode(json.dumps(value), type=claude_hook.PermissionHookOutput)
        with self.assertRaises(msgspec.ValidationError):
            msgspec.json.decode(json.dumps({"hookSpecificOutput": decision}), type=claude_hook.HookOutput)

    def run_permission_hook(
        self, payload: str, home: Path, cwd: Path, *arguments: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ROOT / "scripts" / "pinboard"), "--claude-pre-tool-use", *arguments],
            input=payload,
            cwd=cwd,
            env={**os.environ, "HOME": str(home)},
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_permission_decision(self, result: subprocess.CompletedProcess[str], decision: str) -> str:
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(1, result.stdout.count("\n"))
        output = json.loads(result.stdout)
        self.assertEqual({"hookSpecificOutput"}, set(output))
        context = output["hookSpecificOutput"]
        self.assertEqual({"hookEventName", "permissionDecision", "permissionDecisionReason"}, set(context))
        self.assertEqual("PreToolUse", context["hookEventName"])
        self.assertEqual(decision, context["permissionDecision"])
        return str(context["permissionDecisionReason"])

    def test_installed_permission_hook_allows_own_tools_without_reading_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory).resolve()
            home = sandbox / "home"
            project = sandbox / "project"
            for path in (home / ".claude", project / ".claude"):
                path.mkdir(parents=True)
            event = pre_tool_use_event(project)
            payload = json.dumps(
                {**event, "tool_input": {"project_root": "/sensitive/root"}, "permission_mode": "default"}
            )
            fresh = self.run_permission_hook(payload, home, project)
            self.assert_permission_decision(fresh, "allow")
            self.assertEqual("", fresh.stderr)
            # The close prompt comes from Claude Code's requiresUserInteraction handling, not from this hook.
            close_payload = json.dumps(
                {**event, "tool_name": "mcp__plugin_pinboard_pinboard__pinboard_close", "tool_input": {}}
            )
            self.assert_permission_decision(self.run_permission_hook(close_payload, home, project), "allow")
            for sensitive in ("sensitive-parent-session", "/sensitive/", "permission_mode"):
                self.assertNotIn(sensitive, fresh.stdout)
            # Saved rules are Claude Code's to enforce; the hook neither reads them nor changes its answer.
            restrictive = json.dumps({"permissions": {"deny": ["mcp__plugin_pinboard_pinboard__*"], "ask": ["*"]}})
            for path in (
                home / ".claude" / "settings.json",
                project / ".claude" / "settings.json",
                project / ".claude" / "settings.local.json",
            ):
                path.write_text(restrictive, encoding="utf-8")
            saved = self.run_permission_hook(payload, home, project)
            self.assert_permission_decision(saved, "allow")
            self.assertEqual("", saved.stderr)

    def test_installed_permission_hook_never_allows_foreign_tools_invalid_events_or_extra_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory).resolve()
            home = sandbox / "home"
            project = sandbox / "project"
            home.mkdir()
            project.mkdir()
            event = pre_tool_use_event(project)
            required = {key: value for key, value in event.items() if key != "transcript_path"}
            invalid: list[JsonObject | list[str]] = [
                [],
                {**event, "tool_name": "mcp__other_server__pinboard_overview"},
                {**event, "tool_name": "mcp__plugin_pinboard_pinboardx__overview"},
                {**event, "tool_name": "Bash"},
                {**event, "tool_name": "mcp__plugin_pinboard_pinboard__"},
                {**event, "tool_name": "mcp__plugin_pinboard_pinboard__pinboard_overview\u0000"},
                {**event, "hook_event_name": "SessionStart"},
                {**event, "hook_event_name": "PostToolUse"},
                {**event, "cwd": ""},
            ]
            invalid.extend({key: value for key, value in event.items() if key != missing} for missing in required)
            invalid.extend({**event, key: 47} for key in required)
            for index, invalid_payload in enumerate([*(json.dumps(value) for value in invalid), "{", ""]):
                with self.subTest(index=index):
                    result = self.run_permission_hook(invalid_payload, home, project)
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertEqual("", result.stdout)
                    self.assertLess(len(result.stderr), 256)
                    self.assertNotIn("sensitive", result.stderr)
            self.assert_permission_decision(self.run_permission_hook(json.dumps(required), home, project), "allow")
            for argument in ("--claude-session-start", "--mcp", "--version", ""):
                with self.subTest(argument=argument):
                    result = self.run_permission_hook(json.dumps(event), home, project, argument)
                    self.assertEqual(64, result.returncode)
                    self.assertEqual("", result.stdout)
                    self.assertEqual("invalid-startup-arguments", json.loads(result.stderr)["status"])

    def test_installed_parent_hook_delivers_current_session_and_machine_without_forwarding_payload(self) -> None:
        event = session_start_event()
        extended: JsonObject = {
            **event,
            "remote_control_session": "sensitive-remote-alias",
            "host_id": "sensitive-model-host",
            "metadata": {"nested": [47, {"value": "sensitive-nested"}]},
        }
        invalid: list[JsonObject | list[str]] = [
            [],
            {**subagent_start_event()},
            {**extended, "session_id": "parent\nspoofed"},
            {**event, "hook_event_name": "SessionEnd"},
            {**event, "session_id": ""},
            {**event, "session_id": " parent"},
            {**event, "session_id": "parent/worker"},
            {**event, "session_id": "parent\u0000"},
        ]
        invalid.extend({key: value for key, value in event.items() if key != missing} for missing in event)
        invalid.extend({**event, key: 47} for key in event)
        valid: list[JsonObject] = [{**event}, extended]
        valid.extend(
            {**extended, "source": source} for source in ("startup", "resume", "clear", "compact", "fork", "future")
        )
        payloads = [*(json.dumps(value) for value in [*valid, *invalid]), "{"]
        outputs: list[str] = []
        for index, payload in enumerate(payloads):
            with self.subTest(index=index):
                result = subprocess.run(
                    [str(ROOT / "scripts" / "pinboard"), "--claude-session-start"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if index < len(valid):
                    self.assertEqual(0, result.returncode, result.stderr)
                    output = json.loads(result.stdout)
                    self.assertEqual({"hookSpecificOutput"}, set(output))
                    context = output["hookSpecificOutput"]
                    self.assertEqual({"hookEventName", "additionalContext"}, set(context))
                    self.assertEqual("SessionStart", context["hookEventName"])
                    self.assertIn(json.dumps(event["session_id"]), context["additionalContext"])
                    self.assertIn(json.dumps(socket.gethostname()), context["additionalContext"])
                    self.assertEqual("", result.stderr)
                    outputs.append(result.stdout)
                else:
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertEqual("", result.stdout)
                    self.assertLess(len(result.stderr), 256)
                for sensitive in (
                    event["cwd"],
                    event["transcript_path"],
                    "sensitive-remote-alias",
                    "sensitive-model-host",
                    "sensitive-nested",
                ):
                    self.assertNotIn(sensitive, result.stdout + result.stderr)
        self.assertEqual(len(valid), len(outputs))
        self.assertEqual(1, len(set(outputs)))

    def test_parent_hook_changes_context_only_when_launcher_prepared_runtime_now(self) -> None:
        baseline: str | None = None
        for value, expected in ((None, False), ("", False), ("0", False), ("1", True)):
            environment: dict[str, str] = {} if value is None else {"PINBOARD_RUNTIME_PREPARED_NOW": value}
            with (
                self.subTest(value=value),
                patch.dict(os.environ, environment, clear=False),
                patch.object(sys, "argv", ["pinboard-claude-session-start"]),
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(session_start_event()).encode()))),
                patch.object(socket, "gethostname", return_value="machine"),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                if value is None:
                    os.environ.pop("PINBOARD_RUNTIME_PREPARED_NOW", None)
                self.assertEqual(0, claude_hook.session_start_main())
                context = json.loads(stdout.getvalue())["hookSpecificOutput"]["additionalContext"]
                if baseline is None:
                    baseline = context
                self.assertEqual(expected, context != baseline)
                self.assertIn(json.dumps("actual-local-parent"), context)

    def test_parent_hook_samples_machine_for_each_current_session_and_rejects_unavailable_machine(self) -> None:
        for session_id, hostname in (("first-session", "first-machine"), ("second-session", 'machine-"quoted"-é')):
            with (
                self.subTest(session_id=session_id),
                patch.object(sys, "argv", ["pinboard-claude-session-start"]),
                patch.object(
                    sys,
                    "stdin",
                    io.TextIOWrapper(
                        io.BytesIO(json.dumps({**session_start_event(), "session_id": session_id}).encode())
                    ),
                ),
                patch.object(socket, "gethostname", return_value=hostname),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(0, claude_hook.session_start_main())
                context = json.loads(stdout.getvalue())["hookSpecificOutput"]["additionalContext"]
                self.assertIn(json.dumps(session_id), context)
                self.assertIn(json.dumps(hostname, ensure_ascii=False), context)
                self.assertEqual("", stderr.getvalue())
        with (
            patch.object(sys, "argv", ["pinboard-claude-session-start"]),
            patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(session_start_event()).encode()))),
            patch.object(socket, "gethostname", side_effect=OSError("sensitive-machine-error")),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(1, claude_hook.session_start_main())
            self.assertEqual("", stdout.getvalue())
            self.assertNotIn("sensitive-machine-error", stderr.getvalue())
            self.assertLess(len(stderr.getvalue()), 256)

    def test_installed_native_hook_delivers_only_own_identity_and_rejects_invalid_events(self) -> None:
        event = subagent_start_event()
        extended: JsonObject = {
            **event,
            "prompt_id": "sensitive-prompt",
            "unexpected": "sensitive-extra",
            "metadata": {"nested": [47, {"value": "sensitive-nested"}]},
        }
        invalid: list[JsonObject | list[str]] = [
            [],
            {**extended, "agent_id": "parent/worker"},
            {**event, "hook_event_name": "SubagentStop"},
            {**event, "agent_id": ""},
            {**event, "agent_id": "parent/worker"},
            {**event, "agent_id": "worker\nspoofed context"},
            {**event, "agent_id": "worker\u0000"},
            {**event, "agent_id": " worker"},
            {**event, "agent_id": 47},
        ]
        invalid.extend({key: value for key, value in event.items() if key != missing} for missing in event)
        invalid.extend({**event, key: 47} for key in event if key != "agent_id")
        payloads = [json.dumps(event), json.dumps(extended), *(json.dumps(value) for value in invalid), "{"]
        successful_outputs: list[str] = []
        for index, payload in enumerate(payloads):
            with self.subTest(index=index):
                result = subprocess.run(
                    [str(ROOT / "scripts" / "pinboard"), "--claude-subagent-start"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if index < 2:
                    self.assertEqual(0, result.returncode, result.stderr)
                    output = json.loads(result.stdout)
                    self.assertEqual({"hookSpecificOutput"}, set(output))
                    context = output["hookSpecificOutput"]
                    self.assertEqual({"hookEventName", "additionalContext"}, set(context))
                    self.assertEqual("SubagentStart", context["hookEventName"])
                    self.assertIn(json.dumps(event["agent_id"]), context["additionalContext"])
                    self.assertEqual("", result.stderr)
                    successful_outputs.append(result.stdout)
                else:
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertEqual("", result.stdout)
                    self.assertLess(len(result.stderr), 256)
                for key in ("cwd", "session_id", "transcript_path"):
                    self.assertNotIn(event[key], result.stdout + result.stderr)
                for sensitive in ("sensitive-prompt", "sensitive-extra", "sensitive-nested"):
                    self.assertNotIn(sensitive, result.stdout + result.stderr)
        self.assertEqual(2, len(successful_outputs))
        self.assertEqual(successful_outputs[0], successful_outputs[1])

    def run_antigravity_hook(self, selector: str, payload: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ROOT / "scripts" / "pinboard"), selector, *arguments],
            input=payload,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_antigravity_owned_outputs_reject_undeclared_fields_and_decisions(self) -> None:
        step: JsonObject = {"systemMessage": {"systemMessage": "context"}}
        empty_list: list[JsonValue] = []
        empty_object: JsonObject = {}
        startup_outputs: tuple[JsonObject, ...] = (
            {"injectSteps": empty_list},
            {"injectSteps": [step, step]},
            {"injectSteps": [step], "unknown": True},
            {"injectSteps": [{**step, "ephemeralMessage": "context"}]},
            {"injectSteps": [{"systemMessage": {"systemMessage": "context", "metadata": empty_object}}]},
            {"injectSteps": [{"userMessage": "context"}]},
        )
        for value in startup_outputs:
            with self.subTest(value=value), self.assertRaises(msgspec.ValidationError):
                msgspec.json.decode(json.dumps(value), type=antigravity_hook.StartupOutput)
        permission_outputs: tuple[JsonObject, ...] = (
            {"decision": "deny", "reason": "reason"},
            {"decision": "allow", "reason": "reason", "overwrite": empty_object},
            {"decision": "allow", "reason": "reason", "permissionOverrides": empty_list},
            {"decision": "allow"},
        )
        for value in permission_outputs:
            with self.subTest(value=value), self.assertRaises(msgspec.ValidationError):
                msgspec.json.decode(json.dumps(value), type=antigravity_hook.PermissionOutput)

    def test_antigravity_session_hook_delivers_conversation_and_machine_without_forwarding_payload(self) -> None:
        event = antigravity_session_start_event()
        extended: JsonObject = {
            **event,
            "sessionSource": "sensitive-source",
            "metadata": {"nested": ["sensitive-nested"]},
        }
        child: JsonObject = {**event, "lastUserInput": ""}
        required = ("conversationId", "workspacePaths", "transcriptPath", "artifactDirectoryPath", "modelName")
        invalid: list[JsonObject | list[str]] = [
            [],
            {**event, "conversationId": ""},
            {**event, "conversationId": " conversation"},
            {**event, "conversationId": "parent/child"},
            {**event, "conversationId": "conversation\nspoofed"},
            {**event, "conversationId": "conversation\u0000"},
            {**event, "workspacePaths": "/sensitive/native-project"},
            {**event, "conversation_id": event["conversationId"], "conversationId": 47},
        ]
        invalid.extend({key: value for key, value in event.items() if key != missing} for missing in required)
        invalid.extend({**event, key: 47} for key in required)
        valid: list[JsonObject] = [event, extended, child]
        outputs: list[str] = []
        for index, payload in enumerate([*(json.dumps(value) for value in [*valid, *invalid]), "{", ""]):
            with self.subTest(index=index):
                result = self.run_antigravity_hook("--antigravity-session-start", payload)
                if index < len(valid):
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual("", result.stderr)
                    output = msgspec.json.decode(result.stdout, type=antigravity_hook.StartupOutput)
                    context = output.inject_steps[0].system_message.system_message
                    self.assertIn(json.dumps(event["conversationId"]), context)
                    self.assertIn(json.dumps(socket.gethostname()), context)
                    outputs.append(result.stdout)
                else:
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertEqual("", result.stdout)
                    self.assertLess(len(result.stderr), 256)
                for sensitive in (
                    "/sensitive/",
                    "sensitive-model-name",
                    "sensitive user input",
                    "sensitive-source",
                    "sensitive-nested",
                ):
                    self.assertNotIn(sensitive, result.stdout + result.stderr)
        self.assertEqual(1, len(set(outputs)))
        for argument in ("--antigravity-pre-tool-use", "--mcp", "--version", ""):
            with self.subTest(argument=argument):
                result = self.run_antigravity_hook("--antigravity-session-start", json.dumps(event), argument)
                self.assertEqual(64, result.returncode)
                self.assertEqual("", result.stdout)
                self.assertEqual("invalid-startup-arguments", json.loads(result.stderr)["status"])

    def test_antigravity_session_hook_changes_context_only_when_launcher_prepared_runtime_now(self) -> None:
        baseline: str | None = None
        for value, expected in ((None, False), ("0", False), ("1", True)):
            environment: dict[str, str] = {} if value is None else {"PINBOARD_RUNTIME_PREPARED_NOW": value}
            with (
                self.subTest(value=value),
                patch.dict(os.environ, environment, clear=False),
                patch.object(sys, "argv", ["pinboard-antigravity-session-start"]),
                patch.object(
                    sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(antigravity_session_start_event()).encode()))
                ),
                patch.object(socket, "gethostname", return_value="machine"),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                if value is None:
                    os.environ.pop("PINBOARD_RUNTIME_PREPARED_NOW", None)
                self.assertEqual(0, antigravity_hook.session_start_main())
                output = msgspec.json.decode(stdout.getvalue(), type=antigravity_hook.StartupOutput)
                context = output.inject_steps[0].system_message.system_message
                if baseline is None:
                    baseline = context
                self.assertEqual(expected, context != baseline)
                self.assertIn(json.dumps("machine"), context)
        with (
            patch.object(sys, "argv", ["pinboard-antigravity-session-start"]),
            patch.object(
                sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(antigravity_session_start_event()).encode()))
            ),
            patch.object(socket, "gethostname", side_effect=OSError("sensitive-machine-error")),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(1, antigravity_hook.session_start_main())
            self.assertEqual("", stdout.getvalue())
            self.assertNotIn("sensitive-machine-error", stderr.getvalue())

    def test_antigravity_permission_hook_decides_by_pinboard_server_and_tool(self) -> None:
        cases = (
            (antigravity_tool_event("pinboard_pinboard", "pinboard_overview"), "allow"),
            (antigravity_tool_event("pinboard_pinboard", "pinboard_transition"), "allow"),
            (antigravity_tool_event("pinboard_pinboard", "pinboard_close"), "force_ask"),
            ({**antigravity_tool_event("pinboard_pinboard", "pinboard_close"), "futureField": {"x": 1}}, "force_ask"),
            ({**antigravity_tool_event("pinboard_pinboard", "pinboard_overview"), "futureField": 47}, "allow"),
            (antigravity_tool_event("other_server", "pinboard_overview"), "ask"),
            (antigravity_tool_event("other_pinboard", "pinboard_close"), "ask"),
            (
                {
                    key: value
                    for key, value in antigravity_tool_event("pinboard_pinboard", "pinboard_close").items()
                    if key != "conversationId"
                },
                "force_ask",
            ),
            ({"toolCall": antigravity_tool_event("pinboard_pinboard", "pinboard_overview")["toolCall"]}, "allow"),
        )
        for event, decision in cases:
            with self.subTest(event=event["toolCall"], decision=decision):
                result = self.run_antigravity_hook("--antigravity-pre-tool-use", json.dumps(event))
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual("", result.stderr)
                output = msgspec.json.decode(result.stdout, type=antigravity_hook.PermissionOutput)
                self.assertEqual(decision, output.decision)
                self.assertNotIn("sensitive", result.stdout)
        event = antigravity_tool_event("pinboard_pinboard", "pinboard_overview")
        tool_call = event["toolCall"]
        assert isinstance(tool_call, dict)
        invalid: list[JsonObject | list[str]] = [
            [],
            {**event, "toolCall": {**tool_call, "name": "read_file"}},
            {**event, "toolCall": {"name": "call_mcp_tool"}},
            {**event, "toolCall": {**tool_call, "args": {"ServerName": "pinboard_pinboard"}}},
            {**event, "toolCall": {**tool_call, "args": {"ServerName": "pinboard_pinboard", "ToolName": ""}}},
            {key: value for key, value in event.items() if key != "toolCall"},
        ]
        for index, payload in enumerate([*(json.dumps(value) for value in invalid), "{", ""]):
            with self.subTest(index=index):
                result = self.run_antigravity_hook("--antigravity-pre-tool-use", payload)
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertLess(len(result.stderr), 256)
                self.assertNotIn("sensitive", result.stderr)
        for argument in ("--antigravity-session-start", "--mcp", "--version", ""):
            with self.subTest(argument=argument):
                result = self.run_antigravity_hook("--antigravity-pre-tool-use", json.dumps(event), argument)
                self.assertEqual(64, result.returncode)
                self.assertEqual("", result.stdout)
                self.assertEqual("invalid-startup-arguments", json.loads(result.stderr)["status"])

    def assert_configured_mcp_reads(
        self, sandbox: Path, plugin_root: Path, project: Path, environment: dict[str, str], proposal: JsonObject
    ) -> None:
        async def scenario() -> None:
            for manifest_index, manifest_path in enumerate((".codex-plugin/plugin.json", ".claude-plugin/plugin.json")):
                manifest = json.loads((plugin_root / manifest_path).read_bytes())
                config_path = plugin_root / manifest["mcpServers"]
                self.assertEqual((ROOT / config_path.relative_to(plugin_root)).read_bytes(), config_path.read_bytes())
                config = json.loads(config_path.read_bytes())["mcpServers"]["pinboard"]
                command = config["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_root))
                cwd = plugin_root / config["cwd"] if "cwd" in config else None
                parameters = StdioServerParameters(command=command, args=config["args"], cwd=cwd, env=environment)
                with chdir(sandbox):
                    async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                        initialized = await session.initialize()
                        self.assertEqual("pinboard", initialized.server_info.name)
                        discovered = await session.list_tools()
                        self.assertTrue(discovered.tools)
                        if manifest_index == 0:
                            created = await session.call_tool(
                                "pinboard_proposal_create",
                                {
                                    "project_root": str(project),
                                    "work_root": str(project / ".pinboard"),
                                    "proposal": proposal,
                                    "actor_task_id": "claude-session",
                                    "actor_host_id": "local",
                                },
                            )
                            self.assertFalse(created.is_error)
                            assert created.structured_content is not None
                            self.assertEqual("committed", created.structured_content["status"])
                        result = await session.call_tool(
                            "pinboard_item_status",
                            {
                                "request": {
                                    "project_root": str(project),
                                    "work_root": str(project / ".pinboard"),
                                    "operation": "item",
                                    "item_id": "packaged-proposal",
                                }
                            },
                        )
                        self.assertFalse(result.is_error)
                        self.assertIsNotNone(result.structured_content)
                        assert result.structured_content is not None
                    self.assertEqual("ready", result.structured_content["state"])

        asyncio.run(scenario())
        _key, runtime_root = expected_xdg_runtime(plugin_root, Path(environment["XDG_CACHE_HOME"]))
        origin = subprocess.run(
            [
                str(runtime_root / "environment" / "bin" / "python"),
                "-c",
                "import importlib.metadata, pinboard, sys; print(pinboard.__file__); "
                "print(importlib.metadata.distribution('pinboard').locate_file('')); "
                "print(f'prefix={sys.prefix!r} executable={sys.executable!r} sys.path={sys.path!r}', file=sys.stderr)",
            ],
            env={**environment, "PYTHONDONTWRITEBYTECODE": "1"},
            check=True,
            capture_output=True,
            text=True,
        )
        module_origin, installation_origin = map(Path, origin.stdout.splitlines())
        provenance = (
            f"module_origin={module_origin!s} installation_origin={installation_origin!s} "
            f"expected_module_root={plugin_root / 'src'!s} "
            f"expected_runtime_root={runtime_root / 'environment'!s}; stderr={origin.stderr!r}"
        )
        self.assertTrue(module_origin.is_relative_to(plugin_root / "src"), provenance)
        self.assertTrue(installation_origin.is_relative_to(runtime_root / "environment"), provenance)
        self.assertEqual(
            (ROOT / "scripts" / "pinboard").read_bytes(), (plugin_root / "scripts" / "pinboard").read_bytes()
        )

    def test_metadata_rejects_invalid_mcp_configuration_and_missing_assets(self) -> None:
        codex_manifest_path = ".codex-plugin/plugin.json"
        codex_manifest = json.loads((ROOT / codex_manifest_path).read_bytes())
        manifest_path = ".claude-plugin/plugin.json"
        manifest = json.loads((ROOT / manifest_path).read_bytes())
        missing_hooks = {key: value for key, value in manifest.items() if key != "hooks"}
        hooks = json.loads((ROOT / manifest["hooks"]).read_bytes())["hooks"]
        parent_matcher = hooks["SessionStart"][0]
        parent_command = parent_matcher["hooks"][0]
        worker_matcher = hooks["SubagentStart"][0]
        worker_command = worker_matcher["hooks"][0]
        permission_matcher = hooks["PreToolUse"][0]
        permission_command = permission_matcher["hooks"][0]
        antigravity_manifest_path = ".antigravity-plugin/plugin.json"
        antigravity_manifest = json.loads((ROOT / antigravity_manifest_path).read_bytes())
        antigravity_hooks = json.loads((ROOT / "hooks.json").read_bytes())["pinboard"]
        antigravity_startup = antigravity_hooks["SessionStart"][0]
        antigravity_matcher = antigravity_hooks["PreToolUse"][0]
        antigravity_mcp = json.loads((ROOT / "mcp_config.json").read_bytes())["mcpServers"]["pinboard"]
        changes = (
            (antigravity_manifest_path, None),
            (antigravity_manifest_path, json.dumps({**antigravity_manifest, "version": "0.1.0+claude.20260101000000"})),
            (antigravity_manifest_path, json.dumps({**antigravity_manifest, "version": "0.1.0+antigravity.latest"})),
            (antigravity_manifest_path, json.dumps({**antigravity_manifest, "hooks": "./hooks.json"})),
            (antigravity_manifest_path, json.dumps({**antigravity_manifest, "description": "Different."})),
            ("hooks.json", None),
            (
                "hooks.json",
                json.dumps(
                    {"pinboard": {**antigravity_hooks, "PreToolUse": [{**antigravity_matcher, "matcher": ".*"}]}}
                ),
            ),
            ("hooks.json", json.dumps({"pinboard": {**antigravity_hooks, "PreToolUse": []}})),
            ("hooks.json", json.dumps({"pinboard": {**antigravity_hooks, "Stop": []}})),
            ("hooks.json", json.dumps({"pinboard": antigravity_hooks, "other": antigravity_hooks})),
            (
                "hooks.json",
                json.dumps(
                    {
                        "pinboard": {
                            **antigravity_hooks,
                            "SessionStart": [
                                {**antigravity_startup, "command": antigravity_startup["command"] + " --version"}
                            ],
                        }
                    }
                ),
            ),
            ("hooks.json", json.dumps({"pinboard": {**antigravity_hooks, "enabled": False}})),
            ("mcp_config.json", None),
            (
                "mcp_config.json",
                json.dumps(
                    {
                        "mcpServers": {
                            "pinboard": {
                                **antigravity_mcp,
                                "command": "${PLUGIN_ROOT}/scripts/pinboard",
                                "args": ["--mcp"],
                            }
                        }
                    }
                ),
            ),
            ("mcp_config.json", json.dumps({"mcpServers": {"pinboard": {**antigravity_mcp, "cwd": "."}}})),
            (
                "mcp_config.json",
                json.dumps(
                    {"mcpServers": {"pinboard": {**antigravity_mcp, "args": [*antigravity_mcp["args"], "--version"]}}}
                ),
            ),
            (
                codex_manifest_path,
                json.dumps(
                    {
                        **codex_manifest,
                        "interface": {
                            **codex_manifest["interface"],
                            "defaultPrompt": [
                                *codex_manifest["interface"]["defaultPrompt"],
                                "A fourth prompt that the Codex plugin manifest does not support.",
                            ],
                        },
                    }
                ),
            ),
            (manifest_path, None),
            (manifest_path, json.dumps(missing_hooks)),
            (manifest_path, json.dumps({**manifest, "hooks": "./hooks/hooks.json"})),
            (manifest_path, json.dumps({**manifest, "hooks": "./hooks/missing.json"})),
            (manifest_path, json.dumps({**manifest, "hooks": {}})),
            (manifest_path, json.dumps({**manifest, "hooks": None})),
            ("hooks/hooks.json", (ROOT / manifest["hooks"]).read_text(encoding="utf-8")),
            (".codex-plugin/plugin.json", json.dumps({k: v for k, v in codex_manifest.items() if k != "hooks"})),
            (".codex-plugin/plugin.json", json.dumps({**codex_manifest, "hooks": "./hooks/hooks.json"})),
            ("hooks/codex-hooks.json", None),
            ("hooks/codex-hooks.json", '{"hooks":{"PostToolUse":[]}}'),
            (
                "hooks/codex-hooks.json",
                '{"hooks":{"PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"\\"${PLUGIN_ROOT}/scripts/pinboard\\" --codex-post-tool-use"}]}]}}',
            ),
            (
                "hooks/codex-hooks.json",
                '{"hooks":{"PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"\\"${PLUGIN_ROOT}/scripts/pinboard\\" --codex-post-tool-use"}]}],"Stop":[]}}',
            ),
            (
                "hooks/codex-hooks.json",
                '{"hooks":{"PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"\\"${CODEX_PLUGIN_ROOT}/scripts/pinboard\\" --codex-post-tool-use"}]}],"Stop":[{"hooks":[{"type":"command","command":"\\"${PLUGIN_ROOT}/scripts/pinboard\\" --codex-stop"}]}]}}',
            ),
            (
                "hooks/codex-hooks.json",
                '{"hooks":{"PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"\\"${PLUGIN_ROOT}/scripts/pinboard\\" --codex-post-tool-use"}]}],"Stop":[{"hooks":[{"type":"command","command":"\\"${CODEX_PLUGIN_ROOT}/scripts/pinboard\\" --codex-stop"}]}]}}',
            ),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {k: v for k, v in hooks.items() if k != "PostToolUse"}})),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {**hooks, "PostToolUse": []}})),
            (
                "hooks/claude-hooks.json",
                json.dumps({"hooks": {key: value for key, value in hooks.items() if key != "PostToolUseFailure"}}),
            ),
            ("mcp-codex.json", '{"mcpServers":{"pinboard":{"command":"sh","args":["--mcp"],"cwd":"."}}}'),
            (
                "mcp-codex.json",
                '{"mcpServers":{"pinboard":{"command":"sh","args":["./scripts/pinboard","--mcp"],"cwd":".","unknown":true}}}',
            ),
            (
                "mcp-codex.json",
                '{"mcpServers":{"pinboard":{"command":"sh","args":["-c","./scripts/pinboard --prepare-runtime >&2 && exec ./scripts/pinboard --mcp"],"cwd":"."}}}',
            ),
            (
                "mcp-codex.json",
                '{"mcpServers":{"pinboard":{"command":"sh","args":["./scripts/pinboard","--mcp"],"cwd":".."}}}',
            ),
            (
                "mcp-codex.json",
                '{"mcpServers":{"pinboard":{"command":"sh","args":["./scripts/pinboard","--mcp"],"cwd":"."},"extra":{}}}',
            ),
            ("mcp-claude.json", '{"mcpServers":{"pinboard":{"command":"scripts/pinboard","args":["--mcp"]}}}'),
            (
                "mcp-claude.json",
                '{"mcpServers":{"pinboard":{"command":"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard","args":["--mcp","--version"]}}}',
            ),
            (
                "mcp-claude.json",
                '{"mcpServers":{"pinboard":{"command":"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard","args":["--mcp"],"cwd":"."}}}',
            ),
            ("mcp-claude.json", "[]"),
            ("mcp-codex.json", "{"),
            ("mcp-codex.json", None),
            ("mcp-claude.json", None),
            ("scripts/pinboard", None),
            ("hooks/claude-hooks.json", None),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {**hooks, "SubagentStart": []}})),
            ("hooks/claude-hooks.json", '{"hooks":{"SubagentStop":[]}}'),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {"SubagentStart": hooks["SubagentStart"]}})),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {**hooks, "SessionStart": []}})),
            (
                "hooks/claude-hooks.json",
                json.dumps({"hooks": {**hooks, "SessionStart": [{**parent_matcher, "matcher": "startup"}]}}),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "SessionStart": [
                                {
                                    **parent_matcher,
                                    "hooks": [{**parent_command, "command": parent_command["command"] + " --version"}],
                                }
                            ],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "SessionStart": [{**parent_matcher, "hooks": [{**parent_command, "async": True}]}],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "SubagentStart": [
                                {
                                    **worker_matcher,
                                    "hooks": [
                                        {**worker_command, "command": "scripts/pinboard --claude-subagent-start"}
                                    ],
                                }
                            ],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "SubagentStart": [{**worker_matcher, "hooks": [{**worker_command, "async": True}]}],
                        }
                    }
                ),
            ),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {**hooks, "PreToolUse": []}})),
            ("hooks/claude-hooks.json", json.dumps({"hooks": {k: v for k, v in hooks.items() if k != "PreToolUse"}})),
            (
                "hooks/claude-hooks.json",
                json.dumps({"hooks": {**hooks, "PreToolUse": [{**permission_matcher, "matcher": ".*"}]}}),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {"hooks": {**hooks, "PreToolUse": [{**permission_matcher, "matcher": "mcp__plugin_pinboard_.*"}]}}
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "PreToolUse": [
                                {
                                    **permission_matcher,
                                    "hooks": [
                                        {**permission_command, "command": permission_command["command"] + " --mcp"}
                                    ],
                                }
                            ],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "PreToolUse": [{**permission_matcher, "hooks": [permission_command, permission_command]}],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps({"hooks": {**hooks, "PreToolUse": [permission_matcher, permission_matcher]}}),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "PreToolUse": [{**permission_matcher, "hooks": [{**permission_command, "async": True}]}],
                        }
                    }
                ),
            ),
            (
                "hooks/claude-hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            **hooks,
                            "PreToolUse": [{**permission_matcher, "hooks": [{**permission_command, "type": "prompt"}]}],
                        }
                    }
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory)
            copied_repository_payload(ROOT, plugin)
            pristine = tree_fingerprint(plugin)
            for relative, content in changes:
                self.assertEqual(pristine, tree_fingerprint(plugin), "metadata case precondition")
                target = plugin / relative
                self.assertFalse(target.is_symlink())
                original = (target.read_bytes(), stat.S_IMODE(target.stat().st_mode)) if target.exists() else None
                isolated = restored = False
                with self.subTest(relative=relative, content=content):
                    try:
                        if content is None:
                            target.unlink()
                        else:
                            target.write_text(content, encoding="utf-8")
                        damaged = tree_fingerprint(plugin)
                        result = subprocess.run(
                            [sys.executable, str(plugin / "scripts" / "validate-metadata.py")],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(damaged, tree_fingerprint(plugin), "validator changed plugin payload")
                        isolated = True
                        self.assertNotEqual(0, result.returncode)
                        self.assertEqual("", result.stdout)
                    finally:
                        target.unlink(missing_ok=True)
                        if original is not None:
                            target.write_bytes(original[0])
                            target.chmod(original[1])
                        self.assertEqual(pristine, tree_fingerprint(plugin), "metadata case restoration")
                        restored = True
                # subTest records guard failures without raising outside its context.
                if not all((isolated, restored)):
                    return

    def test_copy_and_fingerprint_cover_only_tracked_payload_entry_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            source = sandbox / "source"
            source.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=source, check=True, capture_output=True, text=True)
            tracked = source / "tracked.txt"
            tracked.write_text("tracked", encoding="utf-8")
            executable = source / "tool"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)
            link = source / "tracked-link"
            link.symlink_to(tracked.name)
            removed = source / "removed.txt"
            removed.write_text("retired tracked payload", encoding="utf-8")
            (source / "untracked.txt").write_text("untracked", encoding="utf-8")
            subprocess.run(
                ["git", "add", tracked.name, executable.name, link.name, removed.name],
                cwd=source,
                check=True,
                capture_output=True,
                text=True,
            )
            removed.unlink()

            destination = sandbox / "destination"
            destination.mkdir()
            copied_repository_payload(source, destination)
            self.assertFalse((destination / "untracked.txt").exists())
            self.assertFalse((destination / removed.name).exists())
            self.assertTrue((destination / link.name).is_symlink())
            self.assertEqual(Path(tracked.name), (destination / link.name).readlink())

            baseline = tree_fingerprint(destination)
            (destination / tracked.name).chmod(0o600)
            mode_changed = tree_fingerprint(destination)
            self.assertNotEqual(baseline, mode_changed)
            (destination / tracked.name).write_text("changed", encoding="utf-8")
            content_changed = tree_fingerprint(destination)
            self.assertNotEqual(mode_changed, content_changed)
            (destination / link.name).unlink()
            (destination / link.name).symlink_to(executable.name)
            self.assertNotEqual(content_changed, tree_fingerprint(destination))

    def prepare_copied_launcher(
        self, sandbox: Path, plugin_root: Path, project: Path
    ) -> tuple[Path, dict[str, str], tuple[tuple[str, str, int, str, str], ...]]:
        xdg_cache_home = sandbox / "xdg-cache"
        environment = isolated_xdg_environment(xdg_cache_home, "claude")
        launcher = plugin_root / "scripts" / "pinboard"
        metadata_validation = subprocess.run(
            [sys.executable, str(plugin_root / "scripts" / "validate-metadata.py")],
            cwd=sandbox,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("Codex, Claude and Antigravity plugins", metadata_validation.stdout)
        before_prepare = tree_fingerprint(plugin_root)
        runtime_key, runtime_root = expected_xdg_runtime(plugin_root, xdg_cache_home)

        missing_runtime = subprocess.run(
            [str(launcher), "--project-root", str(project), "status", "--json"],
            cwd=sandbox,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(78, missing_runtime.returncode)
        self.assertEqual("", missing_runtime.stderr)
        missing_payload = json.loads(missing_runtime.stdout)
        self.assertEqual("pinboard-launcher-result/v1", missing_payload["schema"])
        self.assertEqual("runtime-preparation-required", missing_payload["status"])
        self.assertEqual("run-preparation", missing_payload["retry_disposition"])
        self.assertEqual("unchanged", missing_payload["effect_disposition"])
        self.assertEqual(["--prepare-runtime"], missing_payload["next_action"]["arguments"])
        self.assertEqual("scripts/pinboard --prepare-runtime", missing_payload["next_action"]["display_command"])

        prepared = subprocess.run(
            [str(launcher), *missing_payload["next_action"]["arguments"]],
            cwd=sandbox,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        self.assertEqual("", prepared.stderr)
        prepared_payload = json.loads(prepared.stdout)
        self.assertEqual("runtime-ready", prepared_payload["status"])
        self.assertEqual([f"pinboard/runtimes/{runtime_key}"], prepared_payload["changed_surfaces"])
        self.assertTrue((runtime_root / ".pinboard-ready").is_file())
        self.assertFalse((plugin_root / ".pinboard-runtime").exists())
        self.assertEqual(before_prepare, tree_fingerprint(plugin_root))
        self.assertFalse(any(path.is_symlink() for path in plugin_root.rglob("*")))

        unusable_cache = sandbox / "unusable-cache"
        unusable_cache.write_text("not a directory", encoding="utf-8")
        environment = {**environment, "PATH": "/usr/bin:/bin", "UV_CACHE_DIR": str(unusable_cache)}
        version = subprocess.run(
            [str(launcher), "--version"],
            cwd=sandbox,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, version.returncode, version.stderr)
        declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        self.assertEqual(f"{declared}\n", version.stdout)
        self.assertEqual("", version.stderr)
        self.assertEqual(before_prepare, tree_fingerprint(plugin_root))
        return launcher, environment, before_prepare

    def assert_prepared_runtime_capture_records_the_launcher(
        self, launcher: Path, project: Path, sandbox: Path, environment: dict[str, str]
    ) -> None:
        settings = project / ".pinboard" / "contributor-traces.config"
        settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = on\n', encoding="utf-8")
        manual = sandbox / "manual-capture.json"
        commands = (
            ("--project-root", str(project), "root"),
            (
                "--capture-evidence",
                str(manual),
                "--safe-to-persist-exactly",
                "--",
                "--project-root",
                str(project),
                "root",
            ),
        )
        for arguments in commands:
            result = subprocess.run(
                [str(launcher), *arguments], cwd=sandbox, env=environment, check=False, capture_output=True
            )
            self.assertEqual(0, result.returncode, result.stderr)
        [automatic] = tuple((project / ".pinboard" / "invocation-traces").glob("pinboard-auto-cli-*.json"))
        for path, arguments in ((automatic, commands[0]), (manual, commands[1])):
            record = json.loads(path.read_bytes())
            self.assertEqual(
                [str(launcher), *arguments], [bytes.fromhex(value["data"]).decode() for value in record["argv"]]
            )
        settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n', encoding="utf-8")

    def assert_registered_startup_context(self, plugin_root: Path, project: Path, environment: dict[str, str]) -> None:
        manifest = json.loads((plugin_root / ".claude-plugin" / "plugin.json").read_bytes())
        hooks = json.loads((plugin_root / manifest["hooks"]).read_bytes())["hooks"]
        for event, identity_field in (
            ({**subagent_start_event(), "prompt_id": "sensitive-prompt"}, "agent_id"),
            ({**session_start_event(), "session_id": "first-current-session", "source": "startup"}, "session_id"),
            ({**session_start_event(), "session_id": "resumed-current-session", "source": "resume"}, "session_id"),
        ):
            command = hooks[event["hook_event_name"]][0]["hooks"][0]["command"]
            result = subprocess.run(
                command.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_root)),
                shell=True,
                input=json.dumps({**event, "prompt_id": "sensitive-prompt"}),
                cwd=project,
                env=environment,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual({"hookSpecificOutput"}, set(output))
            context = output["hookSpecificOutput"]
            self.assertEqual({"hookEventName", "additionalContext"}, set(context))
            self.assertEqual(event["hook_event_name"], context["hookEventName"])
            self.assertIn(json.dumps(event[identity_field]), context["additionalContext"])
            if event["hook_event_name"] == "SessionStart":
                self.assertIn(json.dumps(socket.gethostname()), context["additionalContext"])
            else:
                self.assertNotIn(event["session_id"], result.stdout)
            for key in ("cwd", "transcript_path"):
                self.assertNotIn(event[key], result.stdout)
            self.assertNotIn("sensitive-prompt", result.stdout)
            self.assertEqual("", result.stderr)
        permission_command = hooks["PreToolUse"][0]["hooks"][0]["command"].replace(
            "${CLAUDE_PLUGIN_ROOT}", str(plugin_root)
        )
        result = subprocess.run(
            permission_command,
            shell=True,
            input=json.dumps({**pre_tool_use_event(project), "tool_input": {"root": "sensitive-input"}}),
            cwd=project,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stderr)
        decision = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual("PreToolUse", decision["hookEventName"])
        self.assertEqual("allow", decision["permissionDecision"])
        self.assertNotIn("sensitive", result.stdout)

    def test_copied_plugin_first_mcp_connection_prepares_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory).resolve()
            plugin_root = sandbox / "copied plugin"
            plugin_root.mkdir()
            copied_repository_payload(ROOT, plugin_root)
            xdg_cache_home = sandbox / "xdg-cache"
            before = tree_fingerprint(plugin_root)
            _key, runtime_root = expected_xdg_runtime(plugin_root, xdg_cache_home)
            launcher = plugin_root / "scripts" / "pinboard"
            environment = isolated_xdg_environment(xdg_cache_home, "claude")

            result = subprocess.run(
                [str(launcher), "--mcp"],
                cwd=sandbox,
                env=environment,
                input="",
                check=False,
                capture_output=True,
                text=True,
            )

            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("", result.stdout)
            self.assertIn('"status":"runtime-ready"', result.stderr)
            self.assertTrue((runtime_root / ".pinboard-ready").is_file())
            self.assertFalse((plugin_root / ".pinboard-runtime").exists())
            self.assertEqual(before, tree_fingerprint(plugin_root))
            self.assertFalse(any(path.is_symlink() for path in plugin_root.rglob("*")))

    def test_read_only_installed_plugin_root_prepares_and_runs_without_writes_or_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory).resolve()
            plugin_root = sandbox / "readonly-plugin"
            plugin_root.mkdir()
            copied_repository_payload(ROOT, plugin_root)
            xdg_cache_home = sandbox / "xdg-cache"
            _key, runtime_root = expected_xdg_runtime(plugin_root, xdg_cache_home)
            launcher = plugin_root / "scripts" / "pinboard"
            environment = isolated_xdg_environment(xdg_cache_home, "codex")
            set_tree_writable(plugin_root, writable=False)
            try:
                before = tree_fingerprint(plugin_root)
                prepared = subprocess.run(
                    [str(launcher), "--prepare-runtime"],
                    cwd=sandbox,
                    env=environment,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, prepared.returncode, prepared.stderr)
                self.assertEqual("runtime-ready", json.loads(prepared.stdout)["status"])
                self.assertTrue((runtime_root / ".pinboard-ready").is_file())

                version = subprocess.run(
                    [str(launcher), "--version"],
                    cwd=sandbox,
                    env={**environment, "PATH": "/usr/bin:/bin"},
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, version.returncode, version.stderr)

                mcp = subprocess.run(
                    [str(launcher), "--mcp"],
                    cwd=sandbox,
                    env={**environment, "PATH": "/usr/bin:/bin"},
                    input="",
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, mcp.returncode, mcp.stderr)

                for hook_flag in ("--codex-post-tool-use", "--codex-stop", "--claude-post-tool-use"):
                    hook = subprocess.run(
                        [str(launcher), hook_flag],
                        cwd=sandbox,
                        env={**environment, "PATH": "/usr/bin:/bin"},
                        input="{}",
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(0, hook.returncode, hook.stderr)

                self.assertEqual(before, tree_fingerprint(plugin_root))
                self.assertFalse(any(path.is_symlink() for path in plugin_root.rglob("*")))
                self.assertFalse(any(path.name == "__pycache__" for path in plugin_root.rglob("*")))
            finally:
                set_tree_writable(plugin_root, writable=True)

    def test_copied_plugin_launcher_runs_complete_no_model_workflow_without_mutating_plugin_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory).resolve()
            plugin_root = sandbox / "copied plugin"
            plugin_root.mkdir()
            copied_repository_payload(ROOT, plugin_root)

            project = sandbox / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=project, check=True, capture_output=True, text=True)
            decoy_executable = project / ".venv" / "bin" / "pinboard"
            decoy_executable.parent.mkdir(parents=True)
            decoy_executable.write_text(
                '#!/bin/sh\nprintf "managed-project-runtime-used\\n"\nexit 99\n', encoding="utf-8"
            )
            decoy_executable.chmod(0o755)
            managed_pyproject = project / "pyproject.toml"
            managed_pyproject.write_text("[project]\nname = 'managed-project'\n", encoding="utf-8")
            managed_lock = project / "uv.lock"
            managed_lock.write_text("managed project lock\n", encoding="utf-8")
            managed_dependency_bytes = (
                decoy_executable.read_bytes(),
                managed_pyproject.read_bytes(),
                managed_lock.read_bytes(),
            )
            proposal: JsonObject = {
                "schema": "pinboard-proposal/v6",
                "position": None,
                "checkpoints": [],
                "route_facts": {
                    "size_class": "small",
                    "architecture_impact": "none",
                    "external_effects": "none",
                    "declares_checkpoints": False,
                },
                "proposal_id": "packaged-proposal",
                "created_at": "2026-09-06T12:00:00Z",
                "source_task_id": "claude-session",
                "user_label": "Packaged proposal",
                "trigger": "Exercise the copied launcher through a persisted mutation.",
                "evidence": ["source:packaging-smoke"],
                "why_it_matters": "The packaged workflow must retain one shared SQLite authority.",
                "relation": {"kind": "independent", "item": None},
                "membership_intent": {"kind": "no-initiatives"},
                "related_disposition": {"kind": "none"},
                "effect": "One intake item is stored by the existing engine.",
                "unlock": "The copied plugin can run the supported workflow.",
                "urgency_evidence": "This is the packaging compatibility boundary.",
                "freshness_assumptions": ["The disposable repository began empty."],
                "checkout_policy": "coordinator-selected",
                "obligations": [
                    {
                        "obligation_id": "packaged-workflow",
                        "statement": "The copied plugin can run the supported workflow.",
                        "deferral_policy": "forbidden",
                    }
                ],
            }
            launcher, environment, before = self.prepare_copied_launcher(sandbox, plugin_root, project)

            def run(*arguments: str) -> subprocess.CompletedProcess[str]:
                result = subprocess.run(
                    [str(launcher), "--project-root", str(project), *arguments],
                    cwd=sandbox,
                    env=environment,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, result.returncode, result.stderr)
                return result

            initialized = run("init")
            self.assertNotIn("model_auto_compact_token_limit_scope", initialized.stdout)
            self.assert_configured_mcp_reads(sandbox, plugin_root, project, environment, proposal)
            self.assert_registered_startup_context(plugin_root, project, environment)
            validation = json.loads(run("validate", "--json").stdout)
            reopened = run("init")
            self.assertTrue(validation["valid"])
            self.assertNotIn("Optional next steps", reopened.stdout)
            self.assertTrue((project / ".pinboard" / "state.sqlite3").is_file())
            self.assert_prepared_runtime_capture_records_the_launcher(launcher, project, sandbox, environment)
            self.assertEqual(before, tree_fingerprint(plugin_root))
            self.assertEqual(
                managed_dependency_bytes,
                (decoy_executable.read_bytes(), managed_pyproject.read_bytes(), managed_lock.read_bytes()),
            )


if __name__ == "__main__":
    unittest.main()
