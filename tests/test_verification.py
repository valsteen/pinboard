import contextlib
import io
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path, PurePosixPath
from typing import TextIO, override
from unittest.mock import patch

from scripts import verify


class ChangedVerificationTest(unittest.TestCase):
    def test_receipt_executes_proportional_checks_and_reports_widening(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = {
            # from-style, relative and ordinary imports all take part in the reverse closure.
            "src/pinboard/example/leaf.py": "VALUE = 1\n",
            "src/pinboard/example/consumer.py": "from . import leaf\n",
            "tests/test_consumer.py": "from pinboard.example import consumer\n",
            "tests/test_indirect.py": "import tests.test_consumer\n",
            "tests/test_unrelated.py": "import decimal\n",
        }
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        for paths, groups, modules, reason in (
            (("CONTRIBUTING.md",), ("verify-repo",), None, "no test consumers"),
            (
                ("CONTRIBUTING.md", "skills/example/SKILL.md"),
                ("verify-repo",),
                ("test_instruction_catalog",),
                "affected test modules",
            ),
            (
                ("docs/pinboard-guidance-classification.json",),
                ("verify-repo",),
                ("test_instruction_catalog",),
                "affected test modules",
            ),
            (
                ("src/pinboard/example/leaf.py",),
                ("verify-repo", "verify-types"),
                ("test_architecture_dependencies", "test_consumer", "test_indirect"),
                "affected test modules",
            ),
            (
                ("tests/test_consumer.py",),
                ("verify-repo", "verify-types"),
                ("test_consumer", "test_indirect"),
                "affected test modules",
            ),
            (
                (".codex-plugin/plugin.json",),
                ("verify-repo", "verify-package"),
                ("test_plugin_packaging",),
                "packaging inputs changed",
            ),
            (
                ("pyproject.toml",),
                ("verify-repo", "verify-types", "verify-package"),
                ("test_launcher", "test_plugin_packaging", "test_worktree_preparation"),
                "packaging inputs changed",
            ),
            (
                ("src/pinboard/instructions/catalog.json",),
                ("verify-repo", "verify-package"),
                ("test_instruction_catalog", "test_plugin_packaging"),
                "packaging inputs changed",
            ),
            (
                ("src/pinboard/adapters/sqlite/schema.sql",),
                ("verify-repo", "verify-package"),
                ("test_plugin_packaging", "test_predecessor_corpus", "test_sqlite_store", "test_storage_migration"),
                "packaging inputs changed",
            ),
            *(
                (
                    (f"src/pinboard/adapters/sqlite/migration/schema_compatibility_v{version}.sql",),
                    ("verify-repo", "verify-package"),
                    ("test_plugin_packaging", "test_predecessor_corpus", "test_storage_migration"),
                    "packaging inputs changed",
                )
                for version in (18, 19, 20)
            ),
            (("tests/support.py",), ("verify-repo", "verify-types"), (), "shared test input"),
            (("src/pinboard/example/removed.py",), ("verify-repo", "verify-types"), (), "removed Python input"),
            (("new-surface.data",), ("verify-repo", "verify-types"), (), "unmapped input"),
            (("docs/new-surface.json",), ("verify-repo", "verify-types"), (), "unmapped input"),
            ((), (), None, "no changed paths"),
        ):
            output = io.StringIO()
            with (
                self.subTest(paths=paths),
                patch.object(verify, "__file__", str(root / "scripts/verify.py")),
                patch.object(verify, "changed_paths", return_value=frozenset(map(PurePosixPath, paths))),
                patch.object(verify.tempfile, "mkdtemp", return_value=str(root)),
                patch.object(verify, "verify_group", return_value=0) as group,
                patch.object(verify, "run_command", return_value=0) as command,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(0, verify.main(["verify-changed", "--jobs", "2", "--sequential"]))
                self.assertEqual(groups, tuple(call.args[0].value for call in group.call_args_list))
                receipt = output.getvalue()
                if paths == ("CONTRIBUTING.md",):
                    self.assertEqual(
                        [
                            "[SELECT] verify-repo — repository checks apply to changed paths",
                            "[SKIP] verify-types — no Python or type-check environment changes",
                            "[SKIP] verify-package — no packaging inputs changed",
                            "[SKIP] verify-tests — full coverage is run in CI or on request",
                            "[SKIP] verify-platform — CI platform subset is selected separately",
                            "[SKIP] local-tests — no test consumers for the changed paths",
                        ],
                        [line for line in receipt.splitlines() if line.startswith(("[SELECT]", "[SKIP]"))],
                    )
                for selected in groups:
                    self.assertIn(f"[PASS] {selected}", receipt)
                self.assertIn("[SKIP] verify-tests", receipt)
                self.assertIn("[SKIP] verify-platform", receipt)
                if "verify-package" not in groups:
                    self.assertIn("[SKIP] verify-package", receipt)
                self.assertIn(reason, receipt)
                if modules is None:
                    command.assert_not_called()
                    self.assertIn("[SKIP] local-tests", receipt)
                else:
                    self.assertIn("[PASS] local-tests", receipt)
                    command.assert_called_once()
                    self.assertEqual(
                        ["uv", "run", "--locked", "python", "-m", "tests.runner", *modules, "--jobs", "2"],
                        command.call_args.args[0],
                    )

    def test_git_comparison_unions_committed_index_and_working_paths_and_rejects_bad_base(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def git(*args: str) -> None:
            log = io.StringIO()
            command = (
                "git",
                "-c",
                "user.name=Pinboard Tests",
                "-c",
                "user.email=pinboard@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            )
            status = verify.run_command(command, root, log, False)
            self.assertEqual(0, status, log.getvalue())

        def write(name: str, text: str) -> None:
            (root / name).write_text(text, encoding="utf-8")

        git("init", "-b", "work")
        write(".gitignore", "ignored.txt\n")
        for name in ("restored.txt", "unstaged.txt", "old name.txt"):
            write(name, "initial\n")
        git("add", "--all")
        git("commit", "-m", "initial")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        write("prior.txt", "default comparison includes this\n")
        git("add", "prior.txt")
        git("commit", "-m", "prior")

        git("switch", "-c", "comparison")
        write("base-side.txt", "only on comparison branch\n")
        git("add", "base-side.txt")
        git("commit", "-m", "comparison side")
        git("switch", "work")
        write("committed.txt", "on both comparisons\n")
        git("add", "committed.txt")
        git("commit", "-m", "committed")

        write("restored.txt", "staged edit\n")
        git("add", "restored.txt")
        write("restored.txt", "initial\n")
        write("unstaged.txt", "working edit\n")
        git("mv", "old name.txt", "new name.txt")
        write("untracked\nname.txt", "non-ignored file\n")
        write("ignored.txt", "ignored file\n")

        expected = {
            "committed.txt",
            "old name.txt",
            "new name.txt",
            "restored.txt",
            "unstaged.txt",
            "untracked\nname.txt",
        }
        self.assertEqual(
            frozenset(map(PurePosixPath, expected | {"prior.txt"})), verify.changed_paths(root, "origin/main")
        )
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch.object(verify, "__file__", str(root / "scripts/verify.py")),
            patch.object(verify, "run", return_value=0) as run,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(0, verify.main(["verify-changed", "comparison"]))
            receipt = output.getvalue()
            for name in expected:
                self.assertIn(repr(name), receipt)
            for name in ("base-side.txt", "prior.txt", "ignored.txt"):
                self.assertNotIn(name, receipt)
            self.assertEqual(1, verify.main(["verify-changed", "missing-ref"]))
            self.assertIn("Cannot determine changed paths for 'missing-ref'", errors.getvalue())
            self.assertEqual(1, verify.main(["verify-changed", ""]))
            self.assertIn("comparison ref is empty", errors.getvalue())
            run.assert_called_once()


class VerificationTest(unittest.TestCase):
    def run_verify_repo(self, readme: str, agents_md: bytes, match_source: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in verify.GUIDE_FILENAMES:
                (root / name).write_text("# Guide\n", encoding="utf-8")
            (root / "README.md").write_text(readme, encoding="utf-8")
            (root / verify.AGENTS_MD_FILENAME).write_bytes(agents_md)
            production = root / "src/pinboard"
            production.mkdir(parents=True)
            (production / "selector.py").write_text(match_source, encoding="utf-8")
            output = io.StringIO()
            with (
                patch.object(verify, "__file__", str(root / "scripts/verify.py")),
                patch.object(verify.tempfile, "mkdtemp", return_value=directory),
                patch.object(verify, "run_command", return_value=0),
                patch.object(verify, "check_production_tree", return_value=()),
                patch.object(verify.check_bare_wildcards, "EXEMPTIONS", ()),
                patch.object(verify.check_contract_post_init, "check_production_tree", return_value=()),
                patch.object(verify.check_persisted_schemas, "check_production_tree", return_value=()),
                patch.object(verify.check_file_size_budget, "check_repository", return_value=()),
                contextlib.redirect_stdout(output),
            ):
                status = verify.main(["verify-repo"])
            return status, output.getvalue()

    def verify_repo_with_readme(self, markdown: str) -> tuple[int, str]:
        return self.run_verify_repo(markdown, b"# Agents\n", "")

    def test_repo_verification_enforces_agents_md_utf8_byte_limit(self) -> None:
        self.assertNotIn(verify.AGENTS_MD_FILENAME, verify.GUIDE_FILENAMES)
        at_limit_text = "word " * 2799 + "éé "
        at_limit_bytes = at_limit_text.encode("utf-8")
        self.assertEqual(verify.AGENTS_MD_BYTE_LIMIT, len(at_limit_bytes))
        self.assertLess(len(at_limit_text), verify.AGENTS_MD_BYTE_LIMIT)
        for label, payload in (("below", b"# Agents\n"), ("at", at_limit_bytes)):
            with self.subTest(case=label):
                status, output = self.run_verify_repo("# Guide\n", payload, "")
                self.assertEqual(0, status, output)
                self.assertIn("[PASS] verify-repo (exit 0)", output)
        over_limit_bytes = at_limit_bytes + b"a"
        self.assertEqual(verify.AGENTS_MD_BYTE_LIMIT + 1, len(over_limit_bytes))
        status, output = self.run_verify_repo("# Guide\n", over_limit_bytes, "")
        self.assertEqual(1, status, output)
        self.assertIn("[FAIL] verify-repo (exit 1)", output)
        expected = f"AGENTS.md: {verify.AGENTS_MD_BYTE_LIMIT + 1} UTF-8 bytes (limit {verify.AGENTS_MD_BYTE_LIMIT})"
        self.assertIn(expected, output)

    def test_repo_verification_rejects_an_unexempted_bare_wildcard(self) -> None:
        status, output = self.run_verify_repo(
            "# Guide\n", b"# Agents\n", "match selector:\n    case _:\n        pass\n"
        )
        self.assertEqual(1, status, output)
        self.assertIn("src/pinboard/selector.py:2:", output)
        self.assertIn("Repair Card", output)

    def test_repo_verification_reports_the_start_and_size_of_a_wrapped_overlong_paragraph(self) -> None:
        first_line = " ".join(["word"] * 150)
        second_line = " ".join(["word"] * 151)
        for marker, indent in (("", ""), ("- ", "  ")):
            with self.subTest(marker=marker):
                status, output = self.verify_repo_with_readme(
                    f"# Guide\n\n{marker}{first_line}\n{indent}{second_line}\n"
                )
                self.assertEqual(1, status, output)
                self.assertIn("[FAIL] verify-repo (exit 1)", output)
                self.assertIn("README.md:3: paragraph has 301 words (limit 300)", output)

    def test_repo_verification_keeps_a_numeric_prose_continuation(self) -> None:
        line = " ".join(["word"] * 150)
        status, output = self.verify_repo_with_readme(f"{line}\n2026. {line}\n")
        self.assertEqual(1, status)
        self.assertIn("README.md:1: paragraph has 301 words (limit 300)", output)
        status, output = self.verify_repo_with_readme(f"{line}\n1. {line}\n2. {line}\n")
        self.assertEqual(0, status, output)

    def test_repo_verification_resumes_prose_after_an_unclosed_quoted_fence(self) -> None:
        long_line = " ".join(["word"] * 301)
        for quote, outer_quote in (("> ", ""), ("> > ", "> ")):
            with self.subTest(quote=quote):
                status, output = self.verify_repo_with_readme(
                    f"{quote}```text\n{quote}> {long_line}\n{outer_quote.rstrip()}\n{outer_quote}{long_line}\n"
                )
                self.assertEqual(1, status)
                self.assertIn("README.md:4: paragraph has 301 words (limit 300)", output)
                self.assertNotIn("README.md:2:", output)

    def test_repo_verification_excludes_fenced_code_inside_list_items(self) -> None:
        long_line = " ".join(["word"] * 301)
        for marker in ("- ", "1. "):
            with self.subTest(marker=marker):
                indent = " " * len(marker)
                status, output = self.verify_repo_with_readme(f"{marker}```text\n{indent}{long_line}\n{indent}```\n")
                self.assertEqual(0, status, output)
                status, output = self.verify_repo_with_readme(f"{marker}```text\n{indent}{long_line}\n\n{long_line}\n")
                self.assertEqual(1, status)
                self.assertIn("README.md:4: paragraph has 301 words (limit 300)", output)
                self.assertNotIn("README.md:2:", output)

    def test_repo_verification_resumes_prose_after_an_unclosed_list_continuation_fence(self) -> None:
        long_line = " ".join(["word"] * 301)
        for marker in ("- ", "1. "):
            with self.subTest(marker=marker):
                indent = " " * len(marker)
                status, output = self.verify_repo_with_readme(
                    f"{marker}Item text\n\n{indent}```text\n{indent}{long_line}\n\n{long_line}\n"
                )
                self.assertEqual(1, status, output)
                self.assertIn("[FAIL] verify-repo (exit 1)", output)
                self.assertIn("README.md:6: paragraph has 301 words (limit 300)", output)
                self.assertNotIn("README.md:4:", output)

    def test_repo_verification_excludes_a_top_level_fence_after_a_list(self) -> None:
        long_line = " ".join(["word"] * 301)
        status, output = self.verify_repo_with_readme(f"- Item text\n\n```text\n{long_line}\n```\n")
        self.assertEqual(0, status, output)

    def test_repo_verification_respects_code_fence_indentation(self) -> None:
        long_line = " ".join(["word"] * 301)
        status, output = self.verify_repo_with_readme(f"```text\n    ```\n{long_line}\n```\n")
        self.assertEqual(0, status, output)
        status, output = self.verify_repo_with_readme(f"    ```\n\n{long_line}\n")
        self.assertEqual(1, status, output)
        self.assertIn("README.md:3: paragraph has 301 words (limit 300)", output)

    def test_repo_verification_counts_lazy_quote_continuation_in_the_quoted_paragraph(self) -> None:
        quoted_line = " ".join(["word"] * 150)
        continuation = " ".join(["word"] * 151)
        status, output = self.verify_repo_with_readme(f"> {quoted_line}\n{continuation}\n")
        self.assertEqual(1, status, output)
        self.assertIn("README.md:1: paragraph has 301 words (limit 300)", output)

    def test_repo_verification_excludes_a_table_body_row_without_a_pipe(self) -> None:
        long_line = " ".join(["word"] * 301)
        status, output = self.verify_repo_with_readme(f"Column A | Column B\n--- | ---\n{long_line}\n")
        self.assertEqual(0, status, output)

    def test_repo_verification_checks_prose_with_a_pipe_when_there_is_no_matching_table_header(self) -> None:
        over_limit = "word " * 300 + "word|word"
        for divider in ("\n---", "--- | --- | ---"):
            with self.subTest(divider=divider):
                status, output = self.verify_repo_with_readme(f"{over_limit}\n{divider}\n")
                self.assertEqual(1, status)
                self.assertIn("README.md:1: paragraph has", output)

    def test_repo_verification_keeps_adjacent_markdown_blocks_separate(self) -> None:
        at_limit = " ".join(["word"] * 300)
        over_limit = at_limit + " word"
        status, output = self.verify_repo_with_readme(
            f"{at_limit}\n# Heading\n{at_limit}\n"
            f"- {at_limit}\n"
            f"- {at_limit}\n\n> {at_limit}\n\n"
            f"````text\n```\n{over_limit}\n````\n"
            f"Column A | Column B\n--- | ---\n{over_limit} | cell\n\n"
            f"| Column A | Column B |\n| --- | --- |\n| {over_limit} | cell |\n"
        )
        self.assertEqual(0, status, output)
        self.assertIn("[PASS] verify-repo (exit 0)", output)

    def test_entry_selects_focused_and_full_groups_and_preserves_test_workers(self) -> None:
        with patch.object(verify, "run", return_value=0) as run:
            self.assertEqual(0, verify.main(["verify-types"]))
            self.assertEqual((verify.Group.TYPES,), run.call_args.args[0])
            self.assertTrue(run.call_args.args[2])
            self.assertEqual(0, verify.main(["verify-platform"]))
            self.assertEqual((verify.Group.PLATFORM,), run.call_args.args[0])
            self.assertEqual(0, verify.main([]))
            full_groups = run.call_args.args[0]
            self.assertIn(verify.Group.TESTS, full_groups)
            self.assertNotIn(verify.Group.PLATFORM, full_groups)
            self.assertFalse(run.call_args.args[2])
            self.assertEqual(0, verify.main(["verify-all", "--sequential", "--jobs", "3"]))
            self.assertTrue(run.call_args.args[2])
            self.assertEqual(3, run.call_args.args[3])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as invalid_jobs:
            verify.main(["verify-tests", "--jobs", "0"])
        self.assertEqual(2, invalid_jobs.exception.code)

    def test_explicit_tests_and_platform_groups_keep_their_runner_flags(self) -> None:
        with patch.object(verify, "run_command", return_value=0) as run:
            for group, flag in ((verify.Group.TESTS, "--coverage"), (verify.Group.PLATFORM, "--platform-contract")):
                self.assertEqual(0, verify.verify_group(group, Path.cwd(), io.StringIO(), False, 2))
                self.assertEqual(
                    ["uv", "run", "--locked", "python", "-m", "tests.runner", flag, "--jobs", "2"],
                    run.call_args.args[0],
                )

    def test_parallel_groups_finish_independently_with_complete_separate_logs(self) -> None:
        barrier = threading.Barrier(len(verify.Group))

        def check(group: verify.Group, root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
            self.assertFalse(stream)
            self.assertIsNone(jobs)
            self.assertEqual(root, Path.cwd())
            log.write(f"begin {group.value}\n")
            barrier.wait(timeout=10)
            log.write(f"end {group.value}\n")
            return 7 if group == verify.Group.REPO else 0

        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with (
                patch.object(verify.tempfile, "mkdtemp", return_value=directory),
                patch.object(verify, "verify_group", side_effect=check),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(1, verify.run(tuple(verify.Group), Path.cwd(), False, None))
            for group in verify.Group:
                path = Path(directory) / f"{group.value}.log"
                self.assertEqual(f"begin {group.value}\nend {group.value}\n", path.read_text())
                self.assertIn(str(path), output.getvalue())
            self.assertIn("[FAIL] verify-repo (exit 7)", output.getvalue())
            for group in (verify.Group.TYPES, verify.Group.TESTS, verify.Group.PACKAGE):
                self.assertIn(f"[PASS] {group.value}", output.getvalue())
            self.assertIn("begin verify-repo\nend verify-repo\n", output.getvalue())

    def test_sequential_execution_streams_and_continues_after_group_failure(self) -> None:
        observed: list[verify.Group] = []
        output = io.StringIO()

        def check(group: verify.Group, root: Path, log: TextIO, stream: bool, jobs: int | None) -> int:
            self.assertTrue(stream)
            self.assertEqual(2, jobs)
            observed.append(group)
            return verify.run_command(
                (sys.executable, "-c", f"print('{group.value} output'); raise SystemExit(4)"), root, log, stream
            )

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(verify.tempfile, "mkdtemp", return_value=directory),
                patch.object(verify, "verify_group", side_effect=check),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(1, verify.run((verify.Group.REPO, verify.Group.TYPES), Path.cwd(), True, 2))
            self.assertEqual([verify.Group.REPO, verify.Group.TYPES], observed)
            captured = output.getvalue()
            self.assertLess(captured.index("verify-repo output\n"), captured.index("verify-types output\n"))
            self.assertLess(captured.index("verify-types output\n"), captured.index("Verification results:"))
            self.assertIn("verify-types output\n", (Path(directory) / "verify-types.log").read_text())

    def test_launch_and_log_failures_are_failures_with_resource_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log_path = root / "launch.log"
            output = io.StringIO()
            with patch.object(verify, "verify_group", side_effect=FileNotFoundError("missing-check-tool")):
                result = verify.run_group(verify.Group.REPO, root, log_path, False, None)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("missing-check-tool", result.diagnostic)
            result = verify.run_group(verify.Group.REPO, root, root, False, None)
            self.assertNotEqual(0, result.returncode)
            self.assertIn(str(root), result.diagnostic)
            with (
                patch.object(verify.tempfile, "mkdtemp", side_effect=PermissionError("temporary directory denied")),
                contextlib.redirect_stderr(output),
            ):
                self.assertEqual(1, verify.run(tuple(verify.Group), root, False, None))
            self.assertIn("temporary directory denied", output.getvalue())

    def test_process_output_and_failures_survive_logging_and_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = io.StringIO()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = verify.run_command(
                    (
                        sys.executable,
                        "-c",
                        "import sys; print('stdout'); print('stderr', file=sys.stderr); sys.exit(9)",
                    ),
                    Path(directory),
                    log,
                    True,
                )
            self.assertEqual(9, status)
            self.assertIn("stdout\n", log.getvalue())
            self.assertIn("stderr\n", log.getvalue())
            self.assertEqual(log.getvalue(), output.getvalue())
            with self.assertRaises(FileNotFoundError):
                verify.run_command((str(Path(directory) / "missing-tool"),), Path(directory), log, False)

    def test_failed_build_prevents_package_smoke_against_existing_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "dist").mkdir()
            (root / "dist/stale.whl").touch()
            with patch.object(verify, "run_command", return_value=5) as command:
                self.assertEqual(5, verify.verify_group(verify.Group.PACKAGE, root, io.StringIO(), False, None))
                command.assert_called_once()
            with patch.object(verify, "run_command", side_effect=(6, 0)) as command:
                self.assertEqual(6, verify.run_commands((("first",), ("dependent",)), root, io.StringIO(), False))
                command.assert_called_once()

    def test_package_smokes_current_build_with_older_dist_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "dist").mkdir()
            stale_wheel = root / "dist/pinboard-0.0.0-py3-none-any.whl"
            stale_wheel.touch()
            current_wheel: Path | None = None
            smoke_count = 0

            def command(arguments: list[str] | tuple[str, ...], _cwd: Path, _log: TextIO, _stream: bool) -> int:
                nonlocal current_wheel, smoke_count
                if arguments[:2] == ("uv", "build"):
                    build_directory = (
                        Path(arguments[arguments.index("--out-dir") + 1]) if "--out-dir" in arguments else root / "dist"
                    )
                    build_directory.mkdir(exist_ok=True)
                    current_wheel = build_directory / "pinboard-0.1.0-py3-none-any.whl"
                    current_wheel.touch()
                elif "--with" in arguments:
                    self.assertIsNotNone(current_wheel)
                    self.assertEqual(str(current_wheel), arguments[arguments.index("--with") + 1])
                    self.assertNotIn(str(stale_wheel), arguments)
                    smoke_count += 1
                    if "init" in arguments:
                        repository = Path(arguments[arguments.index("--project-root") + 1])
                        (repository / ".pinboard").mkdir()
                        (repository / ".pinboard/state.sqlite3").touch()
                return 0

            with patch.object(verify, "run_command", side_effect=command):
                self.assertEqual(0, verify.verify_group(verify.Group.PACKAGE, root, io.StringIO(), False, None))
            self.assertEqual(4, smoke_count)
            self.assertTrue(stale_wheel.is_file())

    def test_repo_verification_fails_on_persisted_schema_violation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in verify.GUIDE_FILENAMES:
                (root / name).write_text("# Guide\n", encoding="utf-8")
            (root / verify.AGENTS_MD_FILENAME).write_text("# Agents\n", encoding="utf-8")
            output = io.StringIO()
            with (
                patch.object(verify, "__file__", str(root / "scripts/verify.py")),
                patch.object(verify.tempfile, "mkdtemp", return_value=directory),
                patch.object(verify, "run_command", return_value=0),
                patch.object(verify, "check_production_tree", return_value=()),
                patch.object(verify.check_contract_post_init, "check_production_tree", return_value=()),
                patch.object(
                    verify.check_persisted_schemas,
                    "check_production_tree",
                    return_value=("Persisted schema 'pinboard-example/v1' mutated without bumping",),
                ),
                patch.object(verify.check_file_size_budget, "check_repository", return_value=()),
                contextlib.redirect_stdout(output),
            ):
                status = verify.main(["verify-repo"])
            self.assertEqual(1, status, output.getvalue())
            self.assertIn("Persisted schema 'pinboard-example/v1' mutated", output.getvalue())

    def test_repo_verification_fails_on_file_size_budget_violation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in verify.GUIDE_FILENAMES:
                (root / name).write_text("# Guide\n", encoding="utf-8")
            (root / verify.AGENTS_MD_FILENAME).write_text("# Agents\n", encoding="utf-8")
            output = io.StringIO()
            with (
                patch.object(verify, "__file__", str(root / "scripts/verify.py")),
                patch.object(verify.tempfile, "mkdtemp", return_value=directory),
                patch.object(verify, "run_command", return_value=0),
                patch.object(verify, "check_production_tree", return_value=()),
                patch.object(verify.check_contract_post_init, "check_production_tree", return_value=()),
                patch.object(verify.check_persisted_schemas, "check_production_tree", return_value=()),
                patch.object(
                    verify.check_file_size_budget,
                    "check_repository",
                    return_value=("src/pinboard/new.py: exceeds standard ceiling",),
                ),
                contextlib.redirect_stdout(output),
            ):
                status = verify.main(["verify-repo"])
            self.assertEqual(1, status, output.getvalue())
            self.assertIn("src/pinboard/new.py: exceeds standard ceiling", output.getvalue())

    def test_log_write_failure_stops_child_and_fails_group(self) -> None:
        class BrokenLog(io.StringIO):
            @override
            def write(self, text: str) -> int:
                if text.startswith("$ "):
                    return super().write(text)
                raise OSError("log disk full")

        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.Popen(
                (sys.executable, "-c", "print('child output', flush=True)"),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            with (
                patch.object(verify.subprocess, "Popen", return_value=process),
                self.assertRaisesRegex(OSError, "log disk full"),
            ):
                verify.run_command(("check",), Path(directory), BrokenLog(), False)
            self.assertIsNotNone(process.returncode)


if __name__ == "__main__":
    unittest.main()
