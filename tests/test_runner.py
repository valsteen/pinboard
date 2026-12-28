import contextlib
import io
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from mcp_types import CallToolResult

from pinboard.mcp import tool_names
from tests import native_support, runner


class RunnerTest(unittest.TestCase):
    def test_selectors_run_only_named_modules_through_the_worker_pool(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tests"
        root.mkdir()
        (root / "__init__.py").touch()
        for name in ("test_by_name", "test_by_path"):
            (root / f"{name}.py").write_text(
                "import unittest\n\nclass PassingTest(unittest.TestCase):\n    def test_passes(self):\n        pass\n",
                encoding="utf-8",
            )
        (root / "test_unselected.py").write_text("raise AssertionError('unselected module ran')\n", encoding="utf-8")
        output = io.StringIO()
        with unittest.mock.patch.object(runner, "TEST_ROOT", root), contextlib.redirect_stdout(output):
            self.assertEqual(
                0,
                runner.main(["tests.test_by_name", "--jobs", "2", str(root / "test_by_path.py"), "test_by_path.py"]),
            )
        self.assertIn("[PASS] test_by_name.py", output.getvalue())
        self.assertEqual(1, output.getvalue().count("[PASS] test_by_path.py"))
        self.assertNotIn("test_unselected", output.getvalue())

    def test_invalid_module_selectors_never_start_tests_or_coverage(self) -> None:
        for arguments, diagnostic in (
            (["tests.test_unknown"], "tests.test_unknown"),
            (["elsewhere/test_runner.py"], "elsewhere/test_runner.py"),
            (["tests.test_runner", "--coverage"], "--coverage"),
            (["tests.test_runner", "--platform-contract"], "--platform-contract"),
        ):
            error = io.StringIO()
            with (
                self.subTest(arguments=arguments),
                unittest.mock.patch.object(runner, "run") as run,
                unittest.mock.patch.object(runner.subprocess, "run") as coverage,
                contextlib.redirect_stderr(error),
                self.assertRaises(SystemExit) as invalid,
            ):
                runner.main(arguments)
            self.assertEqual(2, invalid.exception.code)
            self.assertIn(diagnostic, error.getvalue())
            run.assert_not_called()
            coverage.assert_not_called()

    def test_full_and_platform_entry_modes_keep_their_coverage_behavior(self) -> None:
        with (
            unittest.mock.patch.object(runner, "run", return_value=0) as run,
            unittest.mock.patch.object(runner.subprocess, "run") as coverage,
        ):
            self.assertEqual(0, runner.main([]))
            self.assertIsNone(run.call_args.kwargs["modules"])
            self.assertFalse(run.call_args.kwargs["coverage"])
            self.assertEqual(0, runner.main(["--platform-contract"]))
            self.assertEqual(runner.PLATFORM_CONTRACT_MODULES, run.call_args.kwargs["modules"])
            self.assertFalse(run.call_args.kwargs["coverage"])
            coverage.assert_not_called()

            coverage.return_value.returncode = 0
            self.assertEqual(0, runner.main(["--coverage"]))
            self.assertIsNone(run.call_args.kwargs["modules"])
            self.assertTrue(run.call_args.kwargs["coverage"])
            self.assertEqual(["erase", "combine", "report"], [call.args[0][-1] for call in coverage.call_args_list])

    def test_success_failure_and_invalid_worker_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            test_root = Path(temporary_directory) / "tests"
            test_root.mkdir()
            (test_root / "__init__.py").touch()
            (test_root / "test_pass.py").write_text(
                "import unittest\n\nclass PassingTest(unittest.TestCase):\n    def test_passes(self):\n        pass\n",
                encoding="utf-8",
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, runner.run(test_root, jobs=2, coverage=False, modules=None))
            self.assertIn("[PASS] test_pass.py", output.getvalue())

            (test_root / "test_fail.py").write_text(
                "import os\nimport unittest\n\nclass FailingTest(unittest.TestCase):\n"
                "    def test_fails(self):\n        os.write(1, b'raw diagnostic\\n')\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(1, runner.run(test_root, jobs=2, coverage=False, modules=None))
            captured = output.getvalue()
            self.assertRegex(captured, r"\[FAIL\] test_fail\.py \(\d+\.\d{2}s\)")
            self.assertIn("[PASS] test_pass.py", captured)
            self.assertIn("raw diagnostic", captured)
            self.assertIn("AssertionError: 1 != 2", captured)

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, runner.run(test_root, jobs=2, coverage=False, modules=frozenset({"test_pass"})))
            self.assertIn("[PASS] test_pass.py", output.getvalue())
            self.assertNotIn("test_fail.py", output.getvalue())

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    1, runner.run(test_root, jobs=2, coverage=False, modules=frozenset({"test_pass", "test_renamed"}))
                )
            self.assertIn("missing", output.getvalue())
            self.assertIn("test_renamed", output.getvalue())
            self.assertNotIn("[PASS]", output.getvalue())

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as invalid_jobs:
            runner.main(["--jobs", "0"])
        self.assertEqual(2, invalid_jobs.exception.code)

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as partial_coverage:
            runner.main(["--platform-contract", "--coverage"])
        self.assertEqual(2, partial_coverage.exception.code)

    def test_worker_exit_fails_its_module_and_runs_the_next_module(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            test_root = root / "tests"
            test_root.mkdir()
            (test_root / "__init__.py").touch()
            marker = root / "independent-test-ran"
            (test_root / "test_crash.py").write_text(
                "import os\nimport unittest\n\n"
                "class CrashingTest(unittest.TestCase):\n"
                "    def test_exits_before_reporting(self):\n"
                "        os._exit(7)\n" + "# Run this larger module first.\n" * 10,
                encoding="utf-8",
            )
            (test_root / "test_independent.py").write_text(
                "from pathlib import Path\nimport unittest\n\n"
                "class IndependentTest(unittest.TestCase):\n"
                f"    def test_runs(self):\n        Path({str(marker)!r}).touch()\n",
                encoding="utf-8",
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(1, runner.run(test_root, jobs=1, coverage=False, modules=None))
            captured = output.getvalue()
            self.assertIn("[FAIL] test_crash.py", captured)
            self.assertIn("Test worker exited with status 7 before reporting a result.", captured)
            self.assertIn("[PASS] test_independent.py", captured)
            self.assertTrue(marker.is_file())

    def test_large_module_reports_once_after_all_chunks_finish(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            test_root = root / "tests"
            test_root.mkdir()
            (test_root / "__init__.py").touch()
            pid_dir = root / "pids"
            pid_dir.mkdir()
            method_count = runner.MAX_METHODS_PER_TARGET + 2
            methods = "\n".join(
                f"    def test_{index}(self) -> None:\n"
                f"        (Path({str(pid_dir)!r}) / f'test_{index}_{{os.getpid()}}').write_text(str(Path.cwd()), encoding='utf-8')\n"
                for index in range(method_count)
            )
            (test_root / "test_large.py").write_text(
                f"import os\nfrom pathlib import Path\nimport unittest\n\nclass LargeTest(unittest.TestCase):\n{methods}\n",
                encoding="utf-8",
            )
            (test_root / "test_small.py").write_text(
                "import unittest\n\nclass SmallTest(unittest.TestCase):\n    def test_ok(self) -> None:\n        pass\n",
                encoding="utf-8",
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, runner.run(test_root, jobs=2, coverage=False, modules=None))
            captured = output.getvalue()
            self.assertEqual(1, captured.count("[PASS] test_large.py"))
            self.assertEqual(1, captured.count("[PASS] test_small.py"))
            recorded_files = tuple(pid_dir.iterdir())
            self.assertEqual(method_count, len(recorded_files))
            self.assertEqual({str(root.resolve())}, {path.read_text(encoding="utf-8") for path in recorded_files})

            (test_root / "test_large.py").write_text(
                f"import os\nfrom pathlib import Path\nimport unittest\n\nclass LargeTest(unittest.TestCase):\n{methods}\n"
                "    def test_late_failure(self) -> None:\n"
                "        self.fail('split shard failed')\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(1, runner.run(test_root, jobs=2, coverage=False, modules=None))
            failed_output = output.getvalue()
            self.assertEqual(1, failed_output.count("[FAIL] test_large.py"))
            self.assertIn("split shard failed", failed_output)
            self.assertIn("[PASS] test_small.py", failed_output)

    def test_worker_reuses_one_process_and_runs_selected_module_in_a_fresh_process(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            test_root = root / "tests"
            test_root.mkdir()
            (test_root / "__init__.py").touch()
            for name in ("test_first", "test_second", "test_isolated"):
                pid = root / name
                (test_root / f"{name}.py").write_text(
                    "import os\nfrom pathlib import Path\nimport unittest\n\n"
                    "class ProcessTest(unittest.TestCase):\n"
                    f"    def test_process(self):\n        Path({str(pid)!r}).write_text(str(os.getpid()))\n",
                    encoding="utf-8",
                )
            with (
                contextlib.redirect_stdout(io.StringIO()),
                unittest.mock.patch.object(runner, "ISOLATED_MODULES", frozenset({"test_isolated"})),
            ):
                self.assertEqual(0, runner.run(test_root, jobs=1, coverage=False, modules=None))
            shared_pid = (root / "test_first").read_text()
            self.assertEqual(shared_pid, (root / "test_second").read_text())
            self.assertNotEqual(shared_pid, (root / "test_isolated").read_text())

    def test_reports_a_finished_module_before_waiting_for_other_modules(self) -> None:
        fast_reported = threading.Event()
        with tempfile.TemporaryDirectory() as temporary_directory:
            test_root = Path(temporary_directory) / "tests"
            test_root.mkdir()
            (test_root / "test_fast.py").touch()
            (test_root / "test_slow.py").touch()

            def run_target(path: Path, *_unused: object) -> runner.TestResult:
                finished = path.name == "test_fast.py" or fast_reported.wait(timeout=10)
                return runner.TestResult(finished, 1.0, 3.0, "")

            def print_result(line: str, *, flush: bool) -> None:
                if line == "[PASS] test_fast.py (2.00s)" and flush:
                    fast_reported.set()

            with (
                unittest.mock.patch.object(runner, "_run_target", side_effect=run_target),
                unittest.mock.patch("builtins.print", side_effect=print_result) as output,
            ):
                self.assertEqual(0, runner.run(test_root, jobs=2, coverage=False, modules=None))
            self.assertEqual(
                ["[PASS] test_fast.py (2.00s)", "[PASS] test_slow.py (2.00s)"],
                [call.args[0] for call in output.call_args_list],
            )

    def test_platform_contract_selection_names_existing_modules(self) -> None:
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            unittest.mock.patch.object(
                runner, "_run_target", return_value=runner.TestResult(True, 0.0, 0.0, "")
            ) as run_target,
        ):
            self.assertEqual(
                0, runner.run(runner.TEST_ROOT, jobs=2, coverage=False, modules=runner.PLATFORM_CONTRACT_MODULES)
            )
        self.assertEqual(runner.PLATFORM_CONTRACT_MODULES, {call.args[0].stem for call in run_target.call_args_list})
        self.assertGreater(len(run_target.call_args_list), len(runner.PLATFORM_CONTRACT_MODULES))
        self.assertIn(
            "test_contributor_traces.py",
            {call.args[0].name for call in run_target.call_args_list if call.args[1]},
        )

    def test_file_targets_splits_modules_above_three_methods_without_priority_penalty(self) -> None:
        self.assertEqual(3, runner.MAX_METHODS_PER_TARGET)
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tests"
        root.mkdir()
        (root / "__init__.py").touch()

        def write_suite(name: str, count: int) -> Path:
            methods = "\n".join(f"    def test_{index}(self) -> None:\n        pass\n" for index in range(count))
            path = root / f"{name}.py"
            path.write_text(f"import unittest\n\nclass Suite(unittest.TestCase):\n{methods}", encoding="utf-8")
            return path

        unchunked = write_suite("test_three", 3)
        unchunked_size = unchunked.stat().st_size
        self.assertEqual((unchunked_size * (unchunked_size // 3), ((),)), runner._file_targets(root, unchunked))

        for count, expected_lengths in ((4, (2, 2)), (5, (3, 2)), (10, (3, 3, 3, 1))):
            with self.subTest(method_count=count):
                module = write_suite(f"test_{count}", count)
                size = module.stat().st_size
                priority, targets = runner._file_targets(root, module)
                self.assertEqual(size * (size // count), priority)
                self.assertEqual(expected_lengths, tuple(len(chunk) for chunk in targets))
                self.assertTrue(all(len(chunk) <= runner.MAX_METHODS_PER_TARGET for chunk in targets))

        (root / "__init__.py").unlink()
        non_package = write_suite("test_non_package", 6)
        non_package_size = non_package.stat().st_size
        self.assertEqual((non_package_size * (non_package_size // 6), ((),)), runner._file_targets(root, non_package))

    def test_scheduling_orders_isolated_and_multi_chunk_modules_ahead_of_smaller_modules(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tests"
        root.mkdir()
        (root / "__init__.py").touch()

        def write_padded_suite(name: str, count: int, target_bytes: int) -> None:
            methods = "\n".join(f"    def test_{index:02d}(self) -> None:\n        pass\n" for index in range(count))
            body = f"import unittest\n\nclass Suite(unittest.TestCase):\n{methods}"
            padding = max(target_bytes - len(body.encode("utf-8")) - 2, 0)
            (root / f"{name}.py").write_text(f"{body}# {'x' * padding}\n", encoding="utf-8")

        # Priorities: isolated = 2_000 * 2_000 = 4_000_000; chunked (12 methods -> 4 chunks) = 6_000 * 500 = 3_000_000
        # (would have inverted to 1_500 * 500 = 750_000 under 1/len(targets)); medium (3 methods) = 2_400 * 800 =
        # 1_920_000; small (1 method) = 1_000 * 1_000 = 1_000_000 (would have beaten linear st_size = 2_000).
        write_padded_suite("test_isolated", 6, 2_000)
        write_padded_suite("test_chunked", 12, 6_000)
        write_padded_suite("test_medium", 3, 2_400)
        write_padded_suite("test_small", 1, 1_000)

        submitted: list[tuple[str, int]] = []

        def record_submission(path: Path, names: tuple[str, ...], *_unused: object) -> runner.TestResult:
            submitted.append((path.stem, len(names)))
            return runner.TestResult(True, 0.0, 0.0, "")

        with (
            contextlib.redirect_stdout(io.StringIO()),
            unittest.mock.patch.object(runner, "ISOLATED_MODULES", frozenset({"test_isolated"})),
            unittest.mock.patch.object(runner, "_run_target", side_effect=record_submission),
        ):
            self.assertEqual(0, runner.run(root, jobs=1, coverage=False, modules=None))

        first_seen = list(dict.fromkeys(stem for stem, _ in submitted))
        self.assertEqual(["test_isolated", "test_chunked", "test_medium", "test_small"], first_seen)
        self.assertEqual(
            [("test_isolated", 0), *[("test_chunked", 3)] * 4, ("test_medium", 0), ("test_small", 0)],
            submitted,
        )


class NativeToolsGuardrailTest(unittest.TestCase):
    def test_shared_helpers_reuse_one_process_session_and_validate_advertised_results(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shared = native_support.shared_native_tools()
        self.assertIs(shared, native_support.shared_native_tools())

        arguments: native_support.JsonObject = {"project_root": str(root), "work_root": None}
        direct = native_support.call_native_tool(tool_names.ROOT_DISCOVERY_TOOL, arguments)
        advertised = native_support.call_advertised_tool(tool_names.ROOT_DISCOVERY_TOOL, arguments)
        reply = native_support.advertised_reply(tool_names.ROOT_DISCOVERY_TOOL, arguments)
        self.assertEqual("ROOT_DISCOVERY_INVALID", direct["code"])
        self.assertEqual(direct, advertised)
        self.assertEqual(advertised, reply.structured_content)

        native_support.validate_advertised_result(tool_names.ROOT_DISCOVERY_TOOL, advertised)
        native_support.validate_advertised_result(tool_names.ROOT_DISCOVERY_TOOL, reply)
        with self.assertRaises(RuntimeError):
            native_support.validate_advertised_result(
                tool_names.ROOT_DISCOVERY_TOOL, advertised | {"state_changed": True}
            )
        with self.assertRaises(RuntimeError):
            native_support.validate_advertised_result(tool_names.ROOT_DISCOVERY_TOOL, CallToolResult(content=[]))

    def test_isolated_native_tools_requires_explicit_reason_and_owns_distinct_servers(self) -> None:
        shared = native_support.shared_native_tools()
        for reason in native_support.IsolationReason:
            with self.subTest(reason=reason), native_support.native_tools(reason) as isolated:
                self.assertIsNot(shared, isolated)
                self.assertIsNot(shared.server, isolated.server)


if __name__ == "__main__":
    unittest.main()
