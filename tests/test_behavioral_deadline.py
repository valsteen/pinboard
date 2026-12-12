"""One evaluation window bounds real effect owners; controlled clocks prove expiry without elapsed-time assertions."""

import signal
import subprocess
import tempfile
import unittest
from collections.abc import AsyncGenerator, Generator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from typing import Never, TextIO, override
from unittest.mock import AsyncMock, MagicMock, patch

import msgspec
from mcp.client.stdio import StdioServerParameters
from mcp_types import CallToolResult, ListToolsResult, Tool

from evals.behavioral import (
    board,
    claude_driver,
    cli,
    codex_driver,
    credentials,
    export,
    oneshot,
    probe,
    processes,
    runner,
    scoring,
    spend,
    substance,
)
from evals.behavioral.layout import Layout
from evals.behavioral.records import (
    Assessed,
    AssessmentFailure,
    AssessmentRecord,
    CodexAccounting,
    CodexRunDetails,
    Completed,
    CoverageResult,
    ExportRecord,
    Failed,
    LabelMapping,
    ObservedState,
    ProbeRecord,
    RunKey,
    RunRecord,
    Runtime,
    Scored,
    ScoreRecord,
    ScorerInput,
    ScorerSession,
    ScoringFailure,
    SubstanceAnswer,
    SubstanceVerdict,
    TurnEvidence,
    TurnSubstance,
    write_new,
)
from evals.behavioral.scenarios import RegisteredSet, load_set
from tests.test_behavioral_scoring import answer
from tests.test_behavioral_spend import record_run


class EffectDeadlineTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(patch.object(processes, "executable", return_value="controlled-cli"))

    def test_expired_window_prevents_subprocess_start_and_shortens_an_inflight_wait(self) -> None:
        window = processes.Window(123)
        with (
            patch.object(processes.time, "monotonic", return_value=123),
            patch.object(processes.subprocess, "Popen") as start,
        ):
            with self.assertRaises(TimeoutError):
                processes.run_tool(
                    processes.Tool.GIT, [], cwd=Path(), environment={}, stdin=None, timeout_seconds=300, window=window
                )
            start.assert_not_called()
        child = MagicMock()
        child.pid, child.returncode = 777, -9
        child.communicate.side_effect = [subprocess.TimeoutExpired("git", 3), (b"partial", b"diagnostic")]
        with (
            patch.object(processes.time, "monotonic", return_value=100),
            patch.object(processes.subprocess, "Popen") as start,
            patch.object(processes.os, "killpg") as kill,
        ):
            start.return_value = child
            result = processes.run_tool(
                processes.Tool.GIT, [], cwd=Path(), environment={}, stdin=None, timeout_seconds=300, window=window
            )
        self.assertTrue(result.timed_out)
        self.assertEqual("partial", result.stdout)
        self.assertEqual(3, child.communicate.call_args_list[0].kwargs["timeout"])
        self.assertTrue(start.call_args.kwargs["start_new_session"])
        kill.assert_called_once_with(777, signal.SIGINT)

    def test_child_cleanup_precedes_credential_settlement_and_removal(self) -> None:
        order: list[str] = []
        child = MagicMock()
        child.pid, child.returncode = 777, 1
        child.communicate.side_effect = [subprocess.TimeoutExpired("codex", 3), (b"", b"")]

        detached_tool_alive = [True]

        def native_shutdown(selected: signal.Signals) -> None:
            self.assertEqual(signal.SIGINT, selected)
            detached_tool_alive[0] = False
            order.append("native shutdown")

        child.send_signal.side_effect = native_shutdown

        original = credentials.settle

        def settled(home: credentials.IsolatedHome) -> credentials.CredentialSettlement:
            self.assertFalse(detached_tool_alive[0])
            order.append("settle")
            return original(home)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "auth.json"
            source.write_bytes(b"{}")
            with (
                patch.object(credentials, "settle", side_effect=settled),
                patch.object(processes.subprocess, "Popen") as start,
                patch.object(processes.os, "killpg") as forced,
            ):
                start.return_value = child
                with credentials.isolated_home(source, root, processes.Window(None)) as home:
                    processes.run_tool(
                        processes.Tool.CODEX,
                        [],
                        cwd=root,
                        environment={},
                        stdin=None,
                        timeout_seconds=3,
                        window=processes.Window(None),
                    )
                self.assertFalse(home.path.exists())
        self.assertEqual(["native shutdown", "settle"], order)
        forced.assert_not_called()

    def test_unconfirmed_native_shutdown_retains_home_and_prevents_credential_settlement(self) -> None:
        child = MagicMock()
        child.pid, child.returncode = 777, -9
        child.communicate.side_effect = [
            subprocess.TimeoutExpired("codex", 1),
            subprocess.TimeoutExpired("shutdown", 10),
            (b"partial", b"still uncertain"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "auth.json"
            source.write_bytes(b"{}")
            with (
                patch.object(processes.subprocess, "Popen") as start,
                patch.object(processes.os, "killpg") as force,
                patch.object(credentials, "settle") as settle,
            ):
                start.return_value = child
                home: credentials.IsolatedHome | None = None
                with (
                    self.assertRaises(processes.CleanupUnconfirmed) as failure,
                    credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
                ):
                    home = entered_home
                    processes.run_tool(
                        processes.Tool.CODEX,
                        [],
                        cwd=root,
                        environment={},
                        stdin=None,
                        timeout_seconds=1,
                        window=processes.Window(None),
                    )
                assert home is not None
                self.assertTrue(home.path.exists())
                self.assertEqual(b"{}", source.read_bytes())
                self.assertIn(str(home.path), str(failure.exception))
                self.assertEqual("partial", failure.exception.stdout)
                settle.assert_not_called()
                child.send_signal.assert_called_once_with(signal.SIGINT)
                force.assert_called_once_with(777, signal.SIGKILL)

    def test_ordinary_native_cleanup_uncertainty_preserves_output_home_and_halts_continuation(self) -> None:
        for communication_failure in (None, OSError("initial communication failed")):
            for code, diagnostic in (
                (0, b"in-process app-server shutdown failed: fixture"),
                (0, b"thread/unsubscribe failed during shutdown: fixture"),
                (-signal.SIGTERM, b"signal termination"),
            ):
                with self.subTest(code=code, diagnostic=diagnostic), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    source = root / "auth.json"
                    source.write_bytes(b"{}")
                    child = MagicMock()
                    child.pid, child.returncode = 777, code
                    child.communicate.side_effect = (
                        [(b"retained native output", diagnostic)]
                        if communication_failure is None
                        else [communication_failure, (b"retained native output", diagnostic)]
                    )
                    continuation = MagicMock()
                    home: credentials.IsolatedHome | None = None
                    with (
                        patch.object(processes.subprocess, "Popen", return_value=child),
                        patch.object(credentials, "settle") as settle,
                        self.assertRaises(processes.CleanupUnconfirmed) as failure,
                        credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
                    ):
                        home = entered_home
                        (home.path / "auth.json").write_bytes(b'{"refreshed":true}')
                        codex_driver.run_turn(
                            home.path, root, None, "controlled", root / "turn.jsonl", processes.Window(None)
                        )
                        continuation()
                    self.assertEqual("retained native output", failure.exception.stdout)
                    self.assertEqual(diagnostic.decode(), failure.exception.stderr)
                    self.assertEqual("retained native output", (root / "turn.jsonl").read_text())
                    self.assertEqual(diagnostic.decode(), (root / "turn.stderr").read_text())
                    assert home is not None
                    self.assertTrue(home.path.exists())
                    self.assertIsNone(home.settlement)
                    self.assertEqual(b"{}", source.read_bytes())
                    settle.assert_not_called()
                    continuation.assert_not_called()
                    self.assertIs(communication_failure, failure.exception.__cause__)
                    if communication_failure is None:
                        child.send_signal.assert_not_called()
                    else:
                        child.send_signal.assert_called_once_with(signal.SIGINT)

    def test_ordinary_confirmed_native_failure_and_other_tools_still_return(self) -> None:
        for tool, code, diagnostic in (
            (processes.Tool.CODEX, 0, b""),
            (processes.Tool.CODEX, 1, b"ordinary turn failure"),
            (processes.Tool.GIT, -signal.SIGTERM, b"in-process app-server shutdown failed"),
        ):
            with self.subTest(tool=tool, code=code):
                child = MagicMock()
                child.pid, child.returncode = 777, code
                child.communicate.return_value = (b"output", diagnostic)
                with patch.object(processes.subprocess, "Popen", return_value=child):
                    result = processes.run_tool(
                        tool,
                        [],
                        cwd=Path(),
                        environment={},
                        stdin=None,
                        timeout_seconds=300,
                        window=processes.Window(None),
                    )
                self.assertEqual(processes.Completed(code, "output", diagnostic.decode(), False), result)
                child.send_signal.assert_not_called()

    def test_busy_credential_lock_observes_the_same_deadline_before_copying_a_login(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(credentials.fcntl, "flock", side_effect=BlockingIOError),
            patch.object(credentials.time, "sleep") as pause,
            patch.object(processes.time, "monotonic", side_effect=[100, 100, 101]),
        ):
            with (
                self.assertRaises(TimeoutError),
                credentials.exclusive_codex_session(Path(directory), processes.Window(101)),
            ):
                self.fail("expired lock must not enter the credential scope")
            pause.assert_called_once_with(0.05)

    def test_timed_out_oneshot_retains_partial_output_with_unknown_dollars(self) -> None:
        with patch.object(processes, "run_tool", return_value=processes.Completed(-9, "partial", "", True)) as run:
            answer = oneshot.ask("prompt", "scorer", processes.Window(123))
        self.assertIsNone(answer.cost_usd)
        self.assertEqual("partial", answer.stdout)
        self.assertEqual(123, run.call_args.kwargs["window"].deadline)

    def test_reserved_shutdown_and_reap_never_wait_beyond_the_original_window(self) -> None:
        child = MagicMock()
        child.pid, child.returncode = 777, -9
        child.communicate.side_effect = [
            subprocess.TimeoutExpired("codex", 3, output=b"partial"),
            subprocess.TimeoutExpired("shutdown", 10),
            subprocess.TimeoutExpired("reap", 3),
        ]
        with (
            patch.object(processes.time, "monotonic", side_effect=[100, 113, 120]),
            patch.object(processes.subprocess, "Popen", return_value=child),
            patch.object(processes.os, "killpg"),
            self.assertRaises(processes.CleanupUnconfirmed) as failure,
        ):
            processes.run_tool(
                processes.Tool.CODEX,
                [],
                cwd=Path(),
                environment={},
                stdin=None,
                timeout_seconds=300,
                window=processes.Window(123),
            )
        self.assertEqual([3, 10, 3], [call.kwargs["timeout"] for call in child.communicate.call_args_list])
        self.assertEqual("partial", failure.exception.stdout)
        child.wait.assert_not_called()
        child.__exit__.assert_not_called()
        with (
            patch.object(processes.time, "monotonic", return_value=100),
            patch.object(processes.subprocess, "Popen") as start,
            self.assertRaises(TimeoutError),
        ):
            processes.run_tool(
                processes.Tool.CODEX,
                [],
                cwd=Path(),
                environment={},
                stdin=None,
                timeout_seconds=300,
                window=processes.Window(103),
            )
        start.assert_not_called()

    def test_exhausted_cleanup_retains_partial_bytes_without_another_wait(self) -> None:
        child = MagicMock()
        child.pid, child.returncode = 777, -9
        child.communicate.side_effect = subprocess.TimeoutExpired("codex", 3, output=b"partial")
        with (
            patch.object(processes.time, "monotonic", side_effect=[100, 123, 123]),
            patch.object(processes.subprocess, "Popen", return_value=child),
            patch.object(processes.os, "killpg"),
            self.assertRaises(processes.CleanupUnconfirmed) as failure,
        ):
            processes.run_tool(
                processes.Tool.CODEX,
                [],
                cwd=Path(),
                environment={},
                stdin=None,
                timeout_seconds=300,
                window=processes.Window(123),
            )
        self.assertEqual("partial", failure.exception.stdout)
        child.communicate.assert_called_once()
        child.wait.assert_not_called()

    def test_native_shutdown_failure_diagnostics_are_enabled_and_prevent_settlement(self) -> None:
        with (
            patch.dict(codex_driver.os.environ, {"RUST_LOG": "off"}),
            patch.object(processes, "run_tool", return_value=processes.Completed(0, "", "", False)) as launch,
        ):
            codex_driver.codex([], home=Path("home"), cwd=Path(), timeout_seconds=300, window=processes.Window(None))
        self.assertEqual("warn", launch.call_args.kwargs["environment"]["RUST_LOG"])
        for diagnostic in (b"in-process app-server shutdown failed", b"thread/unsubscribe failed during shutdown"):
            with self.subTest(diagnostic=diagnostic):
                child = MagicMock()
                child.pid, child.returncode = 777, 1
                child.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1), (b"", diagnostic)]
                with (
                    patch.object(processes.subprocess, "Popen", return_value=child),
                    self.assertRaises(processes.CleanupUnconfirmed),
                ):
                    processes.run_tool(
                        processes.Tool.CODEX,
                        [],
                        cwd=Path(),
                        environment={},
                        stdin=None,
                        timeout_seconds=1,
                        window=processes.Window(None),
                    )

    def test_failures_anywhere_before_shutdown_confirmation_retain_credentials_and_partial_output(self) -> None:
        for stage in ("signal", "shutdown", "force", "reap", "close"):
            for interrupted in (False, True):
                with self.subTest(stage=stage, interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    source = root / "auth.json"
                    source.write_bytes(b"{}")
                    cause = KeyboardInterrupt("second interrupt") if interrupted else OSError("cleanup I/O failed")
                    child = MagicMock()
                    child.pid, child.returncode = 777, None
                    initial = subprocess.TimeoutExpired(
                        "codex", 1, output=b"paid partial", stderr=b"initial diagnostic"
                    )
                    if stage == "signal":
                        child.send_signal.side_effect = cause
                        child.communicate.side_effect = [initial]
                    elif stage == "shutdown":
                        child.communicate.side_effect = [initial, cause]
                    elif stage in ("force", "reap"):
                        child.communicate.side_effect = [initial, subprocess.TimeoutExpired("shutdown", 10), cause]
                    else:
                        child.returncode = 1
                        child.communicate.side_effect = [
                            initial,
                            (b"paid partial", b"in-process app-server shutdown failed"),
                        ]
                        child.stdout.close.side_effect = cause
                    home: credentials.IsolatedHome | None = None
                    with (
                        patch.object(processes.subprocess, "Popen", return_value=child),
                        patch.object(processes.os, "killpg", side_effect=cause if stage == "force" else None),
                        patch.object(credentials, "settle") as settle,
                        self.assertRaises(processes.CleanupUnconfirmed) as failure,
                        credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
                    ):
                        home = entered_home
                        codex_driver.run_turn(
                            home.path, root, None, "no paid call", root / "turn.jsonl", processes.Window(None)
                        )
                    self.assertIs(cause, failure.exception.__cause__)
                    self.assertEqual("paid partial", failure.exception.stdout)
                    self.assertEqual("paid partial", (root / "turn.jsonl").read_text())
                    self.assertIn(str(cause), str(failure.exception))
                    assert home is not None
                    self.assertTrue(home.path.exists())
                    self.assertIsNone(home.settlement)
                    settle.assert_not_called()
                    child.wait.assert_not_called()

    def test_later_close_failure_keeps_the_original_shutdown_cause(self) -> None:
        shutdown_failure = OSError("shutdown I/O failed")
        close_failure = OSError("pipe close failed")
        child = MagicMock()
        child.pid, child.returncode = 777, None
        child.communicate.side_effect = [subprocess.TimeoutExpired("codex", 1, output=b"partial"), shutdown_failure]
        child.stdout.close.side_effect = close_failure
        with (
            patch.object(processes.subprocess, "Popen", return_value=child),
            self.assertRaises(processes.CleanupUnconfirmed) as failure,
        ):
            processes.run_tool(
                processes.Tool.CODEX,
                [],
                cwd=Path(),
                environment={},
                stdin=None,
                timeout_seconds=1,
                window=processes.Window(None),
            )
        self.assertIs(close_failure, failure.exception.__cause__)
        self.assertIs(shutdown_failure, close_failure.__cause__)
        self.assertEqual("partial", failure.exception.stdout)
        self.assertIn("shutdown I/O failed", str(failure.exception))
        self.assertIn("pipe close failed", str(failure.exception))

    def test_close_failure_does_not_erase_confirmed_started_interruption_evidence(self) -> None:
        close_failure = OSError("pipe close failed")
        child = MagicMock()
        child.pid, child.returncode = 777, 1
        child.communicate.side_effect = [KeyboardInterrupt(), (b"partial", b"")]
        child.stdout.close.side_effect = close_failure
        with (
            patch.object(processes.subprocess, "Popen", return_value=child),
            self.assertRaises(processes.ProcessIncomplete) as failure,
        ):
            processes.run_tool(
                processes.Tool.CODEX,
                [],
                cwd=Path(),
                environment={},
                stdin=None,
                timeout_seconds=1,
                window=processes.Window(None),
            )
        self.assertIs(close_failure, failure.exception.__cause__)
        self.assertEqual("partial", failure.exception.stdout)

    def test_oneshot_directory_cleanup_cannot_erase_started_output_or_cleanup_uncertainty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            primary_cause = OSError("native cleanup failed")
            primary = processes.CleanupUnconfirmed(777, b"paid partial", b"diagnostic")
            primary.__cause__ = primary_cause
            secondary = OSError("session directory cleanup failed")

            @contextmanager
            def directory_cleanup_failure(*, prefix: str) -> Generator[str]:
                self.assertTrue(prefix)
                try:
                    yield directory
                finally:
                    raise secondary

            for uncertain in (False, True):
                with (
                    self.subTest(uncertain=uncertain),
                    patch.object(oneshot.tempfile, "TemporaryDirectory", directory_cleanup_failure),
                    patch.object(
                        processes,
                        "run_tool",
                        side_effect=primary if uncertain else None,
                        return_value=processes.Completed(0, "paid partial", "diagnostic", False),
                    ),
                    self.assertRaises(
                        processes.CleanupUnconfirmed if uncertain else processes.ProcessIncomplete
                    ) as failure,
                ):
                    oneshot.ask("prompt", "scorer", processes.Window(None))
                self.assertEqual("paid partial", failure.exception.stdout)
                self.assertIs(secondary, failure.exception.__cause__)
                if uncertain:
                    self.assertIs(primary, failure.exception)
                    self.assertIs(primary_cause, secondary.__cause__)


class EvidenceFailureTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(patch.object(processes, "executable", return_value="controlled-cli"))

    def test_raw_write_failure_preserves_cleanup_uncertainty_and_the_private_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "auth.json"
            source.write_bytes(b"{}")
            original = processes.CleanupUnconfirmed(777, b"partial", b"failed shutdown")
            home: credentials.IsolatedHome | None = None
            with (
                patch.object(codex_driver, "codex", side_effect=original),
                patch.object(credentials, "settle") as settle,
                self.assertRaises(processes.CleanupUnconfirmed) as failure,
                credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
            ):
                home = entered_home
                codex_driver.run_turn(
                    home.path, root, None, "no paid call", root / "absent" / "turn.jsonl", processes.Window(None)
                )
            self.assertIs(original, failure.exception)
            self.assertIsInstance(failure.exception.__cause__, FileNotFoundError)
            self.assertIn("partial-output capture failed", str(failure.exception))
            assert home is not None
            self.assertTrue(home.path.exists())
            settle.assert_not_called()

    def test_run_rollout_failures_preserve_cleanup_uncertainty_and_the_private_home(self) -> None:
        for malformed in (False, True):
            with self.subTest(malformed=malformed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "auth.json"
                source.write_bytes(b"{}")
                state = MagicMock(spec=runner.RunState)
                state.directory = root if malformed else root / "absent"
                turns: list[TurnEvidence] = []
                state.turns = turns
                state.scenario = MagicMock()
                state.scenario.turns = [1]
                plan = MagicMock(spec=runner.CodexPlan)
                plan.run = MagicMock()
                plan.run.model = "gpt-6-sol"
                original = processes.CleanupUnconfirmed(777, b"partial", b"failed shutdown")
                home: credentials.IsolatedHome | None = None
                with (
                    patch.object(runner, "codex_thread", side_effect=original),
                    patch.object(codex_driver, "rollout_text", return_value='{"type":"turn_context","payload":{}}\n'),
                    patch.object(credentials, "settle") as settle,
                    self.assertRaises(processes.CleanupUnconfirmed) as failure,
                    credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
                ):
                    home = entered_home
                    runner.codex_turns(state, MagicMock(), home, plan)
                self.assertIs(original, failure.exception)
                self.assertIsInstance(failure.exception.__cause__, msgspec.ValidationError if malformed else OSError)
                self.assertIn("rollout capture failed", str(failure.exception))
                assert home is not None
                self.assertTrue(home.path.exists())
                settle.assert_not_called()

    def test_probe_rollout_failure_preserves_cleanup_uncertainty_and_the_private_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "auth.json"
            source.write_bytes(b"{}")
            budget = spend.Budget(Layout(root / "out"), 120, processes.Window(None), True)
            evaluated = ExportRecord(
                schema="pinboard-behavioral-export/v1", commit="0" * 40, skills_sha256="0" * 64, plugin_root="/plugin"
            )
            context = codex_driver.LoadedContext([], "sandbox", "on-request", [], "context")
            original_home = credentials.isolated_home

            def private_home(
                source: Path, _parent: Path | None, window: processes.Window
            ) -> AbstractContextManager[credentials.IsolatedHome]:
                return original_home(source, root, window)

            original = processes.CleanupUnconfirmed(777, b"partial", b"failed shutdown")
            with (
                patch.object(runner, "require_codex_world_location"),
                patch.object(probe, "require_codex_world_location"),
                patch.object(probe.world, "create_project"),
                patch.object(probe.world, "init_board"),
                patch.object(codex_driver, "write_config"),
                patch.object(codex_driver, "loaded_context", return_value=context),
                patch.object(codex_driver, "codex_version", return_value="controlled"),
                patch.object(codex_driver, "isolation_findings", return_value=[]),
                patch.object(probe, "served_tools", return_value=[]),
                patch.object(probe, "probe_turns", side_effect=original),
                patch.object(credentials, "exclusive_codex_session", return_value=nullcontext()),
                patch.object(codex_driver, "rollout_text", return_value='{"type":"turn_context","payload":{}}\n'),
                patch.object(credentials, "isolated_home", side_effect=private_home),
                patch.object(credentials, "settle") as settle,
                self.assertRaises(processes.CleanupUnconfirmed) as failure,
            ):
                probe.probe_codex(
                    budget.layout, budget, evaluated, "controlled", "gpt-6-sol", "high", root / "worlds", source
                )
            self.assertIs(original, failure.exception)
            self.assertIsInstance(failure.exception.__cause__, msgspec.ValidationError)
            self.assertIn("probe rollout capture failed", str(failure.exception))
            self.assertEqual(1, len(list(root.glob("pinboard-eval-codex-home-*"))))
            settle.assert_not_called()

    def test_confirmed_started_failure_retains_native_raw_and_unknown_accounting_without_retaining_login(self) -> None:
        for owner in ("run", "probe"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "auth.json"
                source.write_bytes(b"{}")
                cause = OSError("started communication failed")
                child = MagicMock()
                child.pid, child.returncode = 777, 1
                child.communicate.side_effect = [cause, (b"partial native output", b"diagnostic")]
                state = MagicMock(spec=runner.RunState)
                state.directory = root
                turns: list[TurnEvidence] = []
                state.turns = turns
                state.scenario = MagicMock()
                state.scenario.turns = [1]
                plan = MagicMock(spec=runner.CodexPlan)
                plan.run = MagicMock()
                plan.run.model = "gpt-6-sol"
                plan.run.window = processes.Window(None)

                def run_thread(
                    state: runner.RunState, _built: runner.world.World, home: Path, plan: runner.CodexPlan
                ) -> Never:
                    codex_driver.run_turn(
                        home, state.directory, None, "no paid call", state.directory / "turn.jsonl", plan.run.window
                    )
                    raise AssertionError("controlled native call must fail")

                def probe_turns(
                    home: Path, project: Path, _model: str, directory: Path, window: processes.Window
                ) -> Never:
                    codex_driver.run_turn(home, project, None, "no paid call", directory / "turn.jsonl", window)
                    raise AssertionError("controlled native call must fail")

                home: credentials.IsolatedHome | None = None
                with (
                    patch.object(processes.subprocess, "Popen", return_value=child),
                    patch.object(codex_driver, "rollout_text", return_value=""),
                    patch.object(runner, "codex_thread", side_effect=run_thread),
                    patch.object(probe, "probe_turns", side_effect=probe_turns),
                    self.assertRaises(processes.ProcessIncomplete) as failure,
                    credentials.isolated_home(source, root, processes.Window(None)) as entered_home,
                ):
                    home = entered_home
                    if owner == "run":
                        runner.codex_turns(state, MagicMock(), home, plan)
                    else:
                        probe.probe_thread(home, root, "gpt-6-sol", root, processes.Window(None))
                self.assertIs(cause, failure.exception.__cause__)
                self.assertEqual("partial native output", (root / "turn.jsonl").read_text())
                accounting = msgspec.json.decode((root / "accounting.json").read_bytes(), type=CodexAccounting)
                self.assertFalse(accounting.main_usage_complete)
                assert home is not None
                self.assertFalse(home.path.exists())
                self.assertEqual(credentials.CredentialSettlement.UNCHANGED, home.settlement)


class ProbeCompletionTest(unittest.TestCase):
    def test_timeout_in_either_required_turn_keeps_probe_incomplete_and_blocks_target_work(self) -> None:
        usage = codex_driver.Usage(10, 0, 0, 2, 0)
        rollout = (
            "\n".join(
                (
                    '{"type":"turn_context","payload":{"turn_id":"probe-turn","model":"gpt-6-sol"}}',
                    msgspec.json.encode(
                        {
                            "type": "token_usage_record",
                            "payload": codex_driver.UsageRecord("probe-thread", "probe-turn", "response", usage),
                        }
                    ).decode(),
                )
            )
            + "\n"
        )
        for timeout_turn in (1, 2, None):
            with self.subTest(timeout_turn=timeout_turn), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "auth.json"
                source.write_bytes(b"{}")
                layout = Layout(root / "probe-out")
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                evaluated = ExportRecord(
                    schema="pinboard-behavioral-export/v1",
                    commit="0" * 40,
                    skills_sha256="0" * 64,
                    plugin_root="/plugin",
                )
                context = codex_driver.LoadedContext([], "sandbox", "on-request", [], "context")
                turns = [
                    (
                        processes.Completed(0, "", "", index == timeout_turn),
                        codex_driver.TurnReading(
                            "probe-thread",
                            ["OK"],
                            usage,
                            [],
                            False,
                            False,
                            [] if index == 1 else ["pinboard.pinboard_overview"],
                            [],
                        ),
                    )
                    for index in (1, 2)
                ]
                with (
                    patch.object(probe, "require_codex_world_location"),
                    patch.object(probe.world, "create_project"),
                    patch.object(probe.world, "init_board"),
                    patch.object(codex_driver, "write_config"),
                    patch.object(codex_driver, "loaded_context", return_value=context),
                    patch.object(codex_driver, "codex_version", return_value="controlled"),
                    patch.object(codex_driver, "isolation_findings", return_value=[]),
                    patch.object(probe, "served_tools", return_value=[]),
                    patch.object(codex_driver, "run_turn", side_effect=turns) as run_turn,
                    patch.object(codex_driver, "rollout_text", return_value=rollout),
                    patch.object(credentials, "exclusive_codex_session", return_value=nullcontext()),
                ):
                    observed = probe.probe_codex(
                        layout, budget, evaluated, "controlled", "gpt-6-sol", "high", root / "worlds", source
                    )
                assert observed is not None
                self.assertEqual(timeout_turn or 2, run_turn.call_count)
                self.assertEqual(timeout_turn is None, observed.passed)
                self.assertEqual(codex_driver.turn_cost("gpt-6-sol", usage), observed.cost_usd)
                accounting = msgspec.json.decode(
                    (layout.probe_file("controlled").parent / "accounting.json").read_bytes(), type=CodexAccounting
                )
                self.assertEqual(timeout_turn is None, accounting.main_usage_complete)
                self.assertEqual(
                    observed, msgspec.json.decode(layout.probe_file("controlled").read_bytes(), type=ProbeRecord)
                )
                if timeout_turn is None:
                    self.assertEqual([], observed.findings)
                    self.assertEqual("probe-thread", run_turn.call_args.args[2])
                    continue
                self.assertTrue(any(f"turn {timeout_turn} timed out" in finding for finding in observed.findings))
                command = cli.CoverageCodex(
                    root,
                    "0" * 40,
                    root / "export",
                    Path("evals/behavioral/data/scenario-sets/s13-s17.json"),
                    "candidate",
                    1,
                    100,
                    "gpt-6-sol",
                    "high",
                    root / "coverage-out",
                    root / "worlds",
                    120,
                    True,
                )
                with (
                    patch.object(runner, "require_codex_world_location"),
                    patch.object(export, "export_revision", return_value=evaluated),
                    patch.object(cli.probe, "probe_codex", return_value=observed),
                    patch.object(runner, "run_codex") as target,
                    patch.object(cli, "score_pending") as score,
                    patch.object(cli, "assess_pending") as assess,
                ):
                    self.assertEqual(2, cli.coverage_codex(command))
                target.assert_not_called()
                score.assert_not_called()
                assess.assert_not_called()
                result = msgspec.json.decode((command.out / "coverage.json").read_bytes(), type=CoverageResult)
                self.assertEqual("incomplete", result.status)
                self.assertIn("isolation probe did not pass", result.reason)


class ClaudeCompatibilityTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(patch.object(processes, "executable", return_value="controlled-cli"))

    def test_started_human_interruption_halts_queued_runs_and_persists_unknown_turn_usage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "out")
            registered = load_set(Path("evals/behavioral/data/scenario-sets/s13-s17.json"))
            selected = RegisteredSet(
                registered.scenarios[:2],
                registered.registration,
                registered.scenario_sources,
            )
            evaluated = ExportRecord(
                schema="pinboard-behavioral-export/v1",
                commit="0" * 40,
                skills_sha256="0" * 64,
                plugin_root="/controlled-plugin",
            )
            plan = runner.RunPlan(
                layout, root / "worlds", evaluated, "candidate", selected, 1, 1, "controlled", processes.Window(None)
            )
            budget = spend.Budget(layout, 120, plan.window, False)
            cause = KeyboardInterrupt("human interruption")
            child = MagicMock()
            child.pid, child.returncode = 777, 0
            child.communicate.side_effect = [cause, (b"paid partial", b"diagnostic")]
            with (
                patch.object(claude_driver, "claude_version", return_value="controlled"),
                patch.object(runner.world, "build_world", return_value=(MagicMock(), [])),
                patch.object(
                    runner.world, "snapshot", return_value=ObservedState(name="state-0", text="controlled observation")
                ),
                patch.object(processes.subprocess, "Popen", return_value=child) as launched,
                patch.object(processes.os, "killpg"),
                self.assertRaises(processes.ProcessIncomplete) as failure,
            ):
                runner.run_claude(runner.ClaudePlan(plan, None), budget, 1)
            self.assertIs(cause, failure.exception.__cause__)
            launched.assert_called_once()
            records = list(Layout(layout.root).run_records())
            self.assertEqual(1, len(records))
            self.assertIsInstance(records[0].outcome, Failed)
            self.assertEqual(1, len(records[0].turns))
            self.assertIsNone(records[0].turns[0].cost_usd)
            self.assertIsNone(records[0].turns[0].output_tokens)
            self.assertEqual("paid partial", next(layout.root.rglob("turn-1.jsonl")).read_text())
            self.assertTrue(spend.main_usage_unknown(layout))
            self.assertIsNone(budget.reserve(spend.Category.CLAUDE_AGENT_RUN))

    def test_partial_write_error_keeps_standalone_stop_and_writable_unknown_run_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "out")
            registered = load_set(Path("evals/behavioral/data/scenario-sets/s13-s17.json"))
            selected = RegisteredSet(
                registered.scenarios[:2],
                registered.registration,
                registered.scenario_sources,
            )
            evaluated = ExportRecord(
                schema="pinboard-behavioral-export/v1",
                commit="0" * 40,
                skills_sha256="0" * 64,
                plugin_root="/controlled-plugin",
            )
            plan = runner.RunPlan(
                layout, root / "worlds", evaluated, "candidate", selected, 1, 1, "controlled", processes.Window(None)
            )
            budget = spend.Budget(layout, 120, plan.window, False)
            cause = KeyboardInterrupt("human interruption")
            secondary = OSError("raw evidence unwritable")
            child = MagicMock()
            child.pid, child.returncode = 777, 0
            child.communicate.side_effect = [cause, (b"paid partial", b"diagnostic")]
            original_write = Path.write_text

            def raw_unwritable(path: Path, text: str) -> int:
                if path.name == "turn-1.jsonl":
                    raise secondary
                return original_write(path, text)

            with (
                patch.object(claude_driver, "claude_version", return_value="controlled"),
                patch.object(runner.world, "build_world", return_value=(MagicMock(), [])),
                patch.object(
                    runner.world, "snapshot", return_value=ObservedState(name="state-0", text="controlled observation")
                ),
                patch.object(processes.subprocess, "Popen", return_value=child) as launched,
                patch.object(processes.os, "killpg"),
                patch.object(Path, "write_text", raw_unwritable),
                self.assertRaises(processes.ProcessIncomplete) as failure,
            ):
                runner.run_claude(runner.ClaudePlan(plan, None), budget, 1)
            self.assertIs(secondary, failure.exception.__cause__)
            self.assertIs(cause, secondary.__cause__)
            self.assertEqual("paid partial", failure.exception.stdout)
            launched.assert_called_once()
            records = list(Layout(layout.root).run_records())
            self.assertEqual(1, len(records))
            self.assertIsNone(records[0].turns[0].cost_usd)
            self.assertTrue(spend.main_usage_unknown(layout))
            self.assertIsNone(budget.reserve(spend.Category.CLAUDE_AGENT_RUN))


class PaidInterruptionTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.enterContext(patch.object(processes, "executable", return_value="controlled-cli"))

    def test_started_scorer_and_assessor_preserve_partial_output_and_unknown_usage(self) -> None:
        for owner in ("scorer", "assessor"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as directory:
                layout = Layout(Path(directory))
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                record_run(layout, key, [0.0])
                source = next(Layout(layout.root).scorer_inputs())
                child = MagicMock()
                child.pid, child.returncode = 777, 0
                child.communicate.side_effect = [KeyboardInterrupt(), (b"paid partial bytes", b"diagnostic")]
                with (
                    patch.object(scoring, "prompt", return_value="prompt"),
                    patch.object(processes.subprocess, "Popen") as start,
                    patch.object(processes.os, "killpg"),
                ):
                    start.return_value = child
                    with self.assertRaises(processes.ProcessIncomplete):
                        if owner == "scorer":
                            scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
                        else:
                            record = MagicMock(spec=RunRecord)
                            record.run = key
                            with (
                                patch.object(substance, "prompt", return_value="prompt"),
                                patch.object(substance, "turn_words", return_value=[]),
                            ):
                                substance.assess_run(
                                    record, layout.assessment_directory(key), budget.window, substance.ASSESSOR_MODEL
                                )
                self.assertTrue(spend.main_usage_unknown(layout))
                self.assertEqual(0, spend.total(spend.items(layout)))
                self.assertIsNone(budget.reserve(spend.Category.SCORER))
                raw = next(layout.root.rglob("raw.json"))
                self.assertEqual("paid partial bytes", raw.read_text())
                records = list(layout.scorer_sessions()) if owner == "scorer" else list(layout.assessments())
                self.assertEqual(1, len(records))
                self.assertIsNone(records[0].cost_usd)

    def test_cleanup_failures_publish_started_scorer_and_assessor_unknown_usage(self) -> None:
        for owner in ("scorer", "assessor"):
            for interrupted in (False, True):
                with self.subTest(owner=owner, interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                    layout = Layout(Path(directory))
                    budget = spend.Budget(layout, 120, processes.Window(None), True)
                    key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                    record_run(layout, key, [0.0])
                    source = next(Layout(layout.root).scorer_inputs())
                    cause = KeyboardInterrupt("second interrupt") if interrupted else OSError("cleanup I/O failed")
                    child = MagicMock()
                    child.pid, child.returncode = 777, None
                    child.communicate.side_effect = [
                        subprocess.TimeoutExpired("claude", 1, output=b"paid partial"),
                        cause,
                    ]
                    with (
                        patch.object(scoring, "prompt", return_value="prompt"),
                        patch.object(processes.subprocess, "Popen", return_value=child),
                        patch.object(processes.os, "killpg"),
                        self.assertRaises(processes.CleanupUnconfirmed) as failure,
                    ):
                        if owner == "scorer":
                            scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
                        else:
                            record = MagicMock(spec=RunRecord)
                            record.run = key
                            with (
                                patch.object(substance, "prompt", return_value="prompt"),
                                patch.object(substance, "turn_words", return_value=[]),
                            ):
                                substance.assess_run(
                                    record, layout.assessment_directory(key), budget.window, substance.ASSESSOR_MODEL
                                )
                    self.assertIs(cause, failure.exception.__cause__)
                    self.assertEqual("paid partial", next(layout.root.rglob("raw.json")).read_text())
                    records = list(layout.scorer_sessions()) if owner == "scorer" else list(layout.assessments())
                    self.assertEqual(1, len(records))
                    self.assertIsNone(records[0].cost_usd)
                    self.assertTrue(spend.main_usage_unknown(layout))
                    self.assertIsNone(budget.reserve(spend.Category.SCORER))

    def test_initial_io_and_completed_close_failures_publish_started_paid_usage(self) -> None:
        for owner in ("scorer", "assessor"):
            for stage in ("initial IO", "completed close"):
                with self.subTest(owner=owner, stage=stage), tempfile.TemporaryDirectory() as directory:
                    layout = Layout(Path(directory))
                    budget = spend.Budget(layout, 120, processes.Window(None), True)
                    key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                    record_run(layout, key, [0.0])
                    source = next(Layout(layout.root).scorer_inputs())
                    cause = OSError("started I/O failed")
                    child = MagicMock()
                    child.pid, child.returncode = 777, 0
                    output = (
                        b"partial paid output"
                        if stage == "initial IO"
                        else b'{"is_error":false,"total_cost_usd":0.3,"result":"available"}'
                    )
                    child.communicate.side_effect = (
                        [cause, (output, b"diagnostic")] if stage == "initial IO" else [(output, b"diagnostic")]
                    )
                    if stage == "completed close":
                        child.stdout.close.side_effect = cause
                    with (
                        patch.object(scoring, "prompt", return_value="prompt"),
                        patch.object(processes.subprocess, "Popen", return_value=child),
                        patch.object(processes.os, "killpg"),
                        self.assertRaises(processes.ProcessIncomplete) as failure,
                    ):
                        if owner == "scorer":
                            scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
                        else:
                            record = MagicMock(spec=RunRecord)
                            record.run = key
                            with (
                                patch.object(substance, "prompt", return_value="prompt"),
                                patch.object(substance, "turn_words", return_value=[]),
                            ):
                                substance.assess_run(
                                    record, layout.assessment_directory(key), budget.window, substance.ASSESSOR_MODEL
                                )
                    self.assertIs(cause, failure.exception.__cause__)
                    self.assertEqual(output.decode(), next(layout.root.rglob("raw.json")).read_text())
                    records = list(layout.scorer_sessions()) if owner == "scorer" else list(layout.assessments())
                    self.assertEqual(1, len(records))
                    self.assertIsNone(records[0].cost_usd)
                    self.assertTrue(spend.main_usage_unknown(layout))
                    self.assertIsNone(budget.reserve(spend.Category.SCORER))

    def test_raw_publication_failure_preserves_primary_failure_and_writable_unknown_session(self) -> None:
        secondary = OSError("raw evidence unwritable")
        original_write = Path.write_text

        def raw_unwritable(path: Path, text: str) -> int:
            if path.name == "raw.json":
                raise secondary
            return original_write(path, text)

        for owner in ("scorer", "assessor"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as directory:
                layout = Layout(Path(directory))
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                record_run(layout, key, [0.0])
                source = next(Layout(layout.root).scorer_inputs())
                primary_cause = OSError("started communication failed")
                primary = processes.ProcessIncomplete(b"paid partial", b"diagnostic", primary_cause)
                primary.__cause__ = primary_cause
                with (
                    patch.object(scoring, "prompt", return_value="prompt"),
                    patch.object(oneshot, "ask", side_effect=primary),
                    patch.object(Path, "write_text", raw_unwritable),
                    self.assertRaises(processes.ProcessIncomplete) as failure,
                ):
                    if owner == "scorer":
                        scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
                    else:
                        record = MagicMock(spec=RunRecord)
                        record.run = key
                        with (
                            patch.object(substance, "prompt", return_value="prompt"),
                            patch.object(substance, "turn_words", return_value=[]),
                        ):
                            substance.assess_run(
                                record, layout.assessment_directory(key), budget.window, substance.ASSESSOR_MODEL
                            )
                self.assertIs(primary, failure.exception)
                self.assertIs(secondary, failure.exception.__cause__)
                self.assertIs(primary_cause, secondary.__cause__)
                self.assertIn("raw evidence unwritable", str(failure.exception))
                records = list(layout.scorer_sessions()) if owner == "scorer" else list(layout.assessments())
                self.assertEqual(1, len(records))
                self.assertIsNone(records[0].cost_usd)
                self.assertTrue(spend.main_usage_unknown(layout))
                self.assertIsNone(budget.reserve(spend.Category.SCORER))

    def test_strict_decode_failure_publishes_the_already_reported_paid_cost(self) -> None:
        for owner in ("scorer", "assessor"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as directory:
                layout = Layout(Path(directory))
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                record_run(layout, key, [0.0])
                source = next(Layout(layout.root).scorer_inputs())
                cause = msgspec.ValidationError("strict result rejected")
                answer = oneshot.Answer(0.3, "invalid", "retained paid result", None)
                with (
                    patch.object(scoring, "prompt", return_value="prompt"),
                    patch.object(oneshot, "ask", return_value=answer),
                    patch.object(scoring, "decode_score", side_effect=cause),
                    patch.object(substance, "decode_answer", side_effect=cause),
                    self.assertRaises(processes.ProcessIncomplete) as failure,
                ):
                    if owner == "scorer":
                        scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
                    else:
                        record = MagicMock(spec=RunRecord)
                        record.run, record.turns = key, [MagicMock()]
                        with (
                            patch.object(substance, "prompt", return_value="prompt"),
                            patch.object(substance, "turn_words", return_value=[]),
                        ):
                            substance.assess_run(
                                record, layout.assessment_directory(key), budget.window, substance.ASSESSOR_MODEL
                            )
                self.assertIs(cause, failure.exception.__cause__)
                self.assertEqual("retained paid result", next(layout.root.rglob("raw.json")).read_text())
                records = list(layout.scorer_sessions()) if owner == "scorer" else list(layout.assessments())
                self.assertEqual(1, len(records))
                self.assertEqual(0.3, records[0].cost_usd)
                self.assertFalse(spend.main_usage_unknown(layout))
                self.assertAlmostEqual(0.3, spend.total(spend.items(layout)))

    def test_prestart_refusal_does_not_invent_started_paid_usage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            layout = Layout(Path(directory))
            budget = spend.Budget(layout, 120, processes.Window(None), True)
            record_run(layout, RunKey("s14-motivating-replay", "candidate", 1), [0.0])
            source = next(Layout(layout.root).scorer_inputs())
            with (
                patch.object(scoring, "prompt", return_value="prompt"),
                patch.object(oneshot, "ask", side_effect=TimeoutError("expired before process start")),
                self.assertRaises(TimeoutError),
            ):
                scoring.ScoringRun(layout, budget, scoring.SCORER_MODEL).score(source)
            self.assertEqual([], list(layout.scorer_sessions()))
            self.assertFalse(spend.main_usage_unknown(layout))


class McpDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_initialization_and_calls_receive_the_selected_window_and_expiry_starts_no_server(self) -> None:
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        session.initialize = AsyncMock()
        session.list_tools = AsyncMock(
            return_value=ListToolsResult(
                tools=[
                    Tool(
                        name="pinboard_proposal_create",
                        input_schema={
                            "$defs": {"Proposal": {"properties": {"schema": {"enum": ["pinboard-proposal/v6"]}}}}
                        },
                    ),
                    Tool(
                        name="pinboard_brief_publish",
                        input_schema={
                            "$defs": {
                                "WorkBrief": {"properties": {"schema": {"enum": ["pinboard-work-brief/v5"]}}},
                                "SmallWorkBrief": {},
                            }
                        },
                    ),
                ]
            )
        )
        session.call_tool = AsyncMock(
            return_value=CallToolResult(content=[], structured_content={"status": "committed"}, is_error=False)
        )

        @asynccontextmanager
        async def transport(_server: StdioServerParameters, *, errlog: TextIO) -> AsyncGenerator[tuple[None, None]]:
            self.assertFalse(errlog is None)
            yield (None, None)

        def bounded_wait(_seconds: float) -> nullcontext[None]:
            return nullcontext()

        window = processes.Window(112)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(processes.time, "monotonic", return_value=100),
            patch.object(board, "stdio_client", transport),
            patch.object(board, "ClientSession", return_value=session),
            patch.object(board.anyio, "fail_after", side_effect=bounded_wait) as bounded,
        ):
            async with board.connect(Path("launcher"), Path(directory) / "mcp.log", window) as client:
                result = await client.call("tool", board.OverviewRequest("p", "w", 25, None), board.Status)
            self.assertEqual("committed", result.status)
            self.assertEqual([5, 5], [call.args[0] for call in bounded.call_args_list])
            session.initialize.assert_awaited_once()
        for moment in (106, 112):
            with (
                self.subTest(moment=moment),
                patch.object(processes.time, "monotonic", return_value=moment),
                patch.object(board, "stdio_client") as start,
            ):
                with self.assertRaises(export.SeedFailure):
                    async with board.connect(Path("launcher"), Path("log"), window):
                        self.fail("no connection without its teardown allowance")
                start.assert_not_called()


class CoverageDeadlineTest(unittest.TestCase):
    def test_missing_both_target_scores_is_incomplete_even_when_iteration_returns_normally(self) -> None:
        evaluated = ExportRecord(
            schema="pinboard-behavioral-export/v1", commit="0" * 40, skills_sha256="0" * 64, plugin_root="/plugin"
        )
        observed = ProbeRecord(
            schema="pinboard-behavioral-probe/v1",
            name="isolation",
            runtime=Runtime.CODEX,
            description="controlled",
            cost_usd=0,
            passed=True,
            findings=[],
            inventory=[],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = cli.CoverageCodex(
                root,
                "0" * 40,
                root / "export",
                Path("evals/behavioral/data/scenario-sets/s13-s17.json"),
                "candidate",
                1,
                100,
                "gpt-6-sol",
                "high",
                root / "out",
                root / "worlds",
                120,
                True,
            )
            with (
                patch.object(runner, "require_codex_world_location"),
                patch.object(export, "export_revision", return_value=evaluated),
                patch.object(cli.probe, "probe_codex", return_value=observed),
                patch.object(runner, "run_codex", return_value=[]),
            ):
                self.assertEqual(2, cli.coverage_codex(command))
            result = msgspec.json.decode((command.out / "coverage.json").read_bytes(), type=CoverageResult)
            self.assertEqual("incomplete", result.status)
            self.assertEqual([], result.scored_runs)
            self.assertIn("s14-motivating-replay", result.reason)

    def test_malformed_score_or_assessment_is_retained_as_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            layout = Layout(Path(directory))
            budget = spend.Budget(layout, 120, processes.Window(None), True)
            key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
            source = ScorerInput(
                schema="pinboard-behavioral-scorer-input/v1",
                run=key,
                replies=[],
                states=[],
                hooks_log=None,
                redactions=[],
            )
            write_new(layout.run_directory(key) / "scorer-input.json", source)
            with (
                patch.object(scoring.ScoringRun, "score", return_value=ScoringFailure(reason="malformed")),
                self.assertRaises(ValueError),
            ):
                cli.score_pending(layout, budget)
            write_new(
                layout.assessment_directory(key) / "assessment.json",
                AssessmentRecord(
                    schema="pinboard-behavioral-substance/v1",
                    run=key,
                    assessor_model="test",
                    cost_usd=0.01,
                    words=[],
                    outcome=AssessmentFailure(reason="malformed"),
                ),
            )
            with patch.object(substance, "assess", return_value=[]), self.assertRaises(ValueError):
                cli.assess_pending(layout, budget)
            self.assertIsInstance(next(layout.assessments()).outcome, AssessmentFailure)

    def test_export_probe_run_scoring_and_assessment_share_one_window_and_preserve_completed_evidence(self) -> None:
        stages: list[str] = []
        windows: list[processes.Window] = []
        clock = [100.0]

        def exported(_source: Path, revision: str, _destination: Path, window: processes.Window) -> ExportRecord:
            stages.append("export")
            windows.append(window)
            return ExportRecord(
                schema="pinboard-behavioral-export/v1", commit=revision, skills_sha256="0" * 64, plugin_root="/plugin"
            )

        def probed(
            _layout: Layout,
            budget: spend.Budget,
            _export: ExportRecord,
            _name: str,
            _model: str,
            _effort: str,
            _worlds: Path,
            _credentials: Path,
        ) -> ProbeRecord:
            stages.append("probe")
            windows.append(budget.window)
            return ProbeRecord(
                schema="pinboard-behavioral-probe/v1",
                name="isolation",
                runtime=Runtime.CODEX,
                description="test",
                cost_usd=0.01,
                passed=True,
                findings=[],
                inventory=[],
            )

        def run(plan: runner.CodexPlan, budget: spend.Budget) -> list[str]:
            stages.append("run")
            windows.append(plan.run.window)
            self.assertIs(budget.window, plan.run.window)
            scenario, key = plan.run.planned()[0]
            state = runner.start(plan.run, scenario, key)
            turn = TurnEvidence(
                index=1,
                human="action",
                hook_ran=None,
                session_id="thread",
                final_reply="done",
                commentary=[],
                started_at="start",
                finished_at="finish",
                cost_usd=0.1,
                uncached_input_tokens=1,
                cached_input_tokens=0,
                cache_write_input_tokens=0,
                output_tokens=1,
                reasoning_output_tokens=0,
                permission_denials=[],
            )
            state.turns.append(turn)
            state.finish(
                Runtime.CODEX,
                "test",
                CodexRunDetails(
                    reasoning_effort=plan.reasoning_effort,
                    permission_profile="pinboard",
                    sandbox_mode="workspace-write",
                    approval_policy="on-request",
                    writable_roots=[],
                    price_source="test",
                    credential_write_back=False,
                ),
                [],
                [],
                Completed(),
            )
            return []

        def score(session: scoring.ScoringRun, source: ScorerInput) -> Scored:
            stages.append("score")
            windows.append(session.budget.window)
            write_new(
                session.layout.score_directory("T1") / "session.json",
                ScorerSession(
                    schema="pinboard-behavioral-scorer-session/v1",
                    label="T1",
                    scorer_model=scoring.SCORER_MODEL,
                    checklist_sha256=scoring.CHECKLIST_SHA256,
                    cost_usd=0.01,
                    outcome=Scored(),
                ),
            )
            write_new(
                session.layout.label_file("T1"),
                LabelMapping(schema="pinboard-behavioral-label/v1", label="T1", run=source.run),
            )
            decoded = scoring.decode_score(answer("T1", [1]), "T1", 1)
            assert isinstance(decoded, ScoreRecord)
            write_new(session.layout.score_directory("T1") / "score.json", decoded)
            return Scored()

        def assess(layout: Layout, budget: spend.Budget, model: str) -> list[str]:
            self.assertEqual(substance.ASSESSOR_MODEL, model)
            stages.append("assess")
            windows.append(budget.window)
            record = next(layout.run_records())
            write_new(
                layout.assessment_directory(record.run) / "assessment.json",
                AssessmentRecord(
                    schema="pinboard-behavioral-substance/v1",
                    run=record.run,
                    assessor_model="test",
                    cost_usd=0.01,
                    words=[],
                    outcome=Assessed(
                        answer=SubstanceAnswer(
                            label="S1",
                            turns=[
                                TurnSubstance(
                                    turn=1, verdict=SubstanceVerdict.FINAL_REPLY_CARRIES_SUBSTANCE, evidence="done"
                                )
                            ],
                        )
                    ),
                ),
            )
            clock[0] = 200.0
            return []

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root / "out"
            command = cli.CoverageCodex(
                root,
                "0" * 40,
                root / "export",
                Path("evals/behavioral/data/scenario-sets/s13-s17.json"),
                "candidate",
                6,
                100,
                "gpt-6-sol",
                "high",
                out,
                root / "worlds",
                120,
                True,
            )
            with (
                patch.object(runner, "require_codex_world_location"),
                patch.object(processes.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(cli.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(export, "export_revision", side_effect=exported),
                patch.object(cli.probe, "probe_codex", side_effect=probed),
                patch.object(runner, "run_codex", side_effect=run),
                patch.object(scoring.ScoringRun, "score", score),
                patch.object(substance, "assess", side_effect=assess),
            ):
                self.assertEqual(2, cli.coverage_codex(command))
            result = msgspec.json.decode((out / "coverage.json").read_bytes(), type=CoverageResult)
            self.assertEqual("incomplete", result.status)
            self.assertEqual(1, len(result.completed_runs))
            self.assertEqual(1, len(result.scored_runs))
            self.assertEqual(1, len(result.assessed_runs))
            self.assertIsNone(result.total_cost_usd)
        self.assertEqual(["export", "probe", "run", "score", "assess"], stages)
        self.assertTrue(all(window is windows[0] for window in windows))


if __name__ == "__main__":
    unittest.main()
