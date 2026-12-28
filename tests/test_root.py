import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp_types import Implementation

from pinboard.adapters.files.errors import RootError
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.root import (
    CurrentHeadCandidate,
    DesignAnchorBaseUnreachable,
    DesignAnchorComparison,
    DesignAnchorTargetUnresolved,
    LandingRange,
    LandingRangeUnavailable,
    MergeDeltaFacts,
    MergeDeltaUnavailable,
    TargetBaseCurrent,
    TargetBaseDiverged,
    TargetBaseLinearAdvance,
    TargetBaseUnknown,
    _resolve_merge_delta_revisions,
    classify_checkout,
    classify_rebind_checkout,
    ensure_git_exclude,
    observe_candidate_checkout_identity,
    observe_checkout_identity,
    observe_design_anchors,
    observe_merge_delta,
    observe_target_base_freshness,
    read_current_head_candidate,
    read_landing_range,
    read_working_tree_candidate,
    read_working_tree_candidate_at_head,
    resolve_checkout_roots,
    resolve_command_checkout_roots,
    resolve_shared_repository_root,
    resolve_source_checkout_root,
)
from pinboard.cli.entrypoint import main
from pinboard.domain import work_models
from pinboard.mcp import common as mcp_common
from pinboard.mcp import server
from tests.native_support import call_native_tool, native_tools
from tests.support import JsonObject


class RootResolutionTest(unittest.TestCase):
    def run_git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            text=True,
            capture_output=True,
        ).stdout

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main(arguments)
        return result, stdout.getvalue(), stderr.getvalue()

    def commit_marker(self, repository: Path, message: str) -> str:
        self.run_git(
            repository,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            message,
        )
        return self.run_git(repository, "rev-parse", "HEAD").strip()

    def test_target_freshness_uses_the_non_main_default_and_prefers_the_furthest_ref(self) -> None:
        repository = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_git(repository, "init", "-b", "trunk")
        base = self.commit_marker(repository, "accepted base")
        nearer = self.commit_marker(repository, "nearer target")
        further = self.commit_marker(repository, "further target")
        self.run_git(repository, "update-ref", "refs/heads/main", further)
        self.run_git(repository, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")

        for local, remote, selected_ref in (
            (nearer, further, "refs/remotes/origin/trunk"),
            (further, further, "refs/remotes/origin/trunk"),
            (further, nearer, "refs/heads/trunk"),
        ):
            with self.subTest(local=local, remote=remote):
                self.run_git(repository, "update-ref", "refs/heads/trunk", local)
                self.run_git(repository, "update-ref", "refs/remotes/origin/trunk", remote)
                self.assertEqual(
                    TargetBaseLinearAdvance(selected_ref, further),
                    observe_target_base_freshness(
                        repository, attempt_branch="feature", base_revision=base, head_revision=base
                    ),
                )
        self.run_git(repository, "update-ref", "refs/heads/trunk", base)
        self.run_git(repository, "update-ref", "refs/remotes/origin/trunk", base)
        self.assertEqual(
            TargetBaseCurrent(),
            observe_target_base_freshness(repository, attempt_branch="feature", base_revision=base, head_revision=base),
        )

    def test_target_freshness_filters_the_attempts_own_default_branch_work(self) -> None:
        repository = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_git(repository, "init", "-b", "main")
        before_base = self.commit_marker(repository, "prior target")
        base = self.commit_marker(repository, "accepted base")
        head = self.commit_marker(repository, "attempt work on main")

        self.assertEqual(
            TargetBaseLinearAdvance("refs/heads/main", head),
            observe_target_base_freshness(repository, attempt_branch="feature", base_revision=base, head_revision=base),
        )
        self.assertEqual(
            TargetBaseUnknown(),
            observe_target_base_freshness(repository, attempt_branch="main", base_revision=base, head_revision=head),
        )
        for remote in (before_base, base, head):
            with self.subTest(remote=remote):
                self.run_git(repository, "update-ref", "refs/remotes/origin/main", remote)
                self.assertEqual(
                    TargetBaseCurrent(),
                    observe_target_base_freshness(
                        repository, attempt_branch="main", base_revision=base, head_revision=head
                    ),
                )
        self.run_git(repository, "switch", "-c", "upstream", base)
        advanced = self.commit_marker(repository, "upstream advance")
        self.run_git(repository, "update-ref", "refs/remotes/origin/main", advanced)
        self.assertEqual(
            TargetBaseLinearAdvance("refs/remotes/origin/main", advanced),
            observe_target_base_freshness(repository, attempt_branch="main", base_revision=base, head_revision=head),
        )

    def test_target_freshness_distinguishes_divergence_from_an_unavailable_ref_or_ancestry(self) -> None:
        repository = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_git(repository, "init", "-b", "feature")
        common = self.commit_marker(repository, "common")
        base = self.commit_marker(repository, "accepted base")
        self.assertEqual(
            TargetBaseUnknown(),
            observe_target_base_freshness(repository, attempt_branch="feature", base_revision=base, head_revision=base),
        )
        self.run_git(repository, "switch", "-c", "main", common)
        divergent = self.commit_marker(repository, "divergent target")
        self.assertEqual(
            TargetBaseDiverged("refs/heads/main", divergent),
            observe_target_base_freshness(repository, attempt_branch="feature", base_revision=base, head_revision=base),
        )
        self.assertEqual(
            TargetBaseUnknown(),
            observe_target_base_freshness(
                repository, attempt_branch="feature", base_revision="0" * 40, head_revision=base
            ),
        )

    def test_linked_worktree_owns_sources_while_the_repository_owns_the_default_ledger(self) -> None:  # noqa: PLR0915 - one linked-worktree journey
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repository = temporary / "repository"
        linked = temporary / "linked"
        repository.mkdir()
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

        self.assertEqual(repository.resolve(), resolve_source_checkout_root(repository))
        self.assertEqual(linked.resolve(), resolve_source_checkout_root(linked))
        self.assertEqual(repository.resolve(), resolve_shared_repository_root(repository))
        self.assertEqual(repository.resolve(), resolve_shared_repository_root(linked))
        self.assertEqual(work_models.CheckoutSelection.MAIN, classify_checkout(repository))
        self.assertEqual(work_models.CheckoutSelection.ISOLATED, classify_checkout(linked))
        repository_revision = self.run_git(repository, "rev-parse", "HEAD").strip()
        self.assertEqual(("main", repository_revision), observe_checkout_identity(repository))
        self.assertEqual(("linked", repository_revision), observe_checkout_identity(linked))
        self.run_git(repository, "switch", "-c", "primary-feature")
        self.assertEqual(work_models.CheckoutSelection.MAIN, classify_checkout(repository))

        with chdir(linked):
            result, stdout, stderr = self.run_cli("root")
        self.assertEqual((0, ""), (result, stderr))
        self.assertEqual(
            {
                "source_checkout_root": str(linked.resolve()),
                "shared_repository_root": str(repository.resolve()),
                "work_root": str(repository.resolve() / ".pinboard"),
            },
            json.loads(stdout),
        )

        with (
            native_tools() as native,
            patch.object(mcp_common, "compose_store", side_effect=AssertionError("Root discovery opened a store")),
        ):
            for checkout, selected, choice in (
                (repository, None, "default"),
                (linked, None, "default"),
                (linked, temporary / "custom-board", "explicit"),
            ):
                with self.subTest(checkout=checkout, work_root=selected):
                    discovered = native.call_advertised_tool(
                        "pinboard_root_discovery",
                        {"project_root": str(checkout), "work_root": None if selected is None else str(selected)},
                    )
                    self.assertEqual(str(checkout.resolve()), discovered["project_root"])
                    self.assertEqual(str(repository.resolve()), discovered["shared_repository"])
                    default = repository.resolve() / ".pinboard"
                    self.assertEqual(str(default), discovered["default_work_root"])
                    self.assertEqual(str(default if selected is None else selected.resolve()), discovered["work_root"])
                    self.assertEqual(choice, discovered["selection"])
                    self.assertEqual("unchanged", discovered["effect"])
                    self.assertFalse(default.exists())
            rejected = native.call_advertised_tool(
                "pinboard_root_discovery", {"project_root": str(temporary), "work_root": None}
            )
            self.assertEqual("ROOT_DISCOVERY_INVALID", rejected["code"])
        self.check_stdio_root_discovery(temporary, repository, linked)
        original_exclude = (repository / ".git" / "info" / "exclude").read_bytes()
        with chdir(linked):
            self.assertEqual(0, main(("init",)))
        exclude = repository / ".git" / "info" / "exclude"
        exclude_mtime = exclude.stat().st_mtime_ns
        self.assertEqual(0, main(("--project-root", str(linked), "init")))
        self.assertTrue((repository / ".pinboard" / "state.sqlite3").is_file())
        self.assertFalse((linked / ".pinboard").exists())
        with native_tools() as native:
            rejected = native.call_advertised_tool(
                "pinboard_overview",
                {
                    "project_root": str(linked),
                    "work_root": str(linked / ".pinboard"),
                    "max_items": 10,
                    "continuation": None,
                },
            )
            self.assertEqual("OVERVIEW_INVALID", rejected["code"])
            self.assertIn(str(repository.resolve() / ".pinboard"), str(rejected["message"]))
        self.assertEqual(
            original_exclude + b"/.pinboard/\n",
            exclude.read_bytes(),
        )
        self.assertEqual(exclude_mtime, exclude.stat().st_mtime_ns)
        (linked / ".codex").mkdir()
        (linked / ".codex" / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
        self.assertEqual("?? .codex/config.toml\n", self.run_git(linked, "status", "--short", "--untracked-files=all"))

    def test_combined_root_query_preserves_newlines_in_checkout_paths(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        primary = temporary / "primary\r\n--max-age=946684800 "
        linked = temporary / "linked\n--min-age=946684800"
        self.run_git(temporary, "init", "-b", "main", str(primary))
        self.run_git(
            primary,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
            "--allow-empty",
        )
        self.run_git(primary, "worktree", "add", "-b", "linked", str(linked))
        nested = linked / "nested"
        nested.mkdir()

        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            self.assertEqual((linked, primary), resolve_checkout_roots(nested))
            self.assertEqual(1, git.call_count)
        self.assertEqual((linked, primary), resolve_command_checkout_roots(nested, (), {}))
        self.assertEqual(primary, resolve_source_checkout_root(primary))
        self.assertEqual(primary, resolve_shared_repository_root(nested))
        for checkout, expected in (
            (primary, work_models.CheckoutSelection.MAIN),
            (nested, work_models.CheckoutSelection.ISOLATED),
        ):
            with self.subTest(checkout=checkout):
                self.assertEqual(expected, classify_checkout(checkout))

        full = self.run_git(primary, "rev-parse", "HEAD").strip()
        abbreviated = self.run_git(primary, "rev-parse", "--short=14", full).strip()
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            checkout, bases = classify_rebind_checkout(primary, full, abbreviated, previous_commit_id=full)
            self.assertEqual(1, git.call_count)
        self.assertEqual(work_models.CheckoutSelection.MAIN, checkout)
        self.assertEqual(work_models.ObservedBaseCommits(full, abbreviated, full, full), bases)
        self.assertEqual(
            (
                work_models.CheckoutSelection.ISOLATED,
                work_models.ObservedBaseCommits("missing", abbreviated, full, None),
            ),
            classify_rebind_checkout(nested, "missing", abbreviated, previous_commit_id=None),
        )
        self.assertEqual(
            (work_models.CheckoutSelection.ISOLATED, None),
            classify_rebind_checkout(nested, full, "missing", previous_commit_id=full),
        )

    def check_stdio_root_discovery(self, temporary: Path, repository: Path, linked: Path) -> None:
        external = temporary / "external"
        result, _, errors = self.run_cli("--project-root", str(linked), "--work-root", str(external), "init")
        self.assertEqual((0, ""), (result, errors))
        parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())

        async def check(name: str) -> None:
            async with (
                stdio_client(parameters) as streams,
                ClientSession(*streams, client_info=Implementation(name=name, version="test")) as session,
            ):
                await session.initialize()
                await self.check_stdio_root_paths(session, linked, repository.resolve() / ".pinboard", external)

        for name in ("codex-mcp-client", "claude-code", "antigravity-client"):
            with self.subTest(client=name):
                asyncio.run(check(name))

    async def stdio_discover_root(self, session: ClientSession, linked: Path, selected: Path | None) -> JsonObject:
        response = await session.call_tool(
            server.ROOT_DISCOVERY_TOOL,
            {"project_root": str(linked), "work_root": None if selected is None else str(selected)},
        )
        self.assertFalse(response.is_error)
        roots = response.structured_content
        assert isinstance(roots, dict)
        self.assertEqual("unchanged", roots["effect"])
        self.assertFalse(roots["state_changed"])
        self.assertEqual([], roots["changed_surfaces"])
        return roots

    async def check_stdio_root_paths(  # noqa: PLR0915 - one linked-checkout path matrix
        self, session: ClientSession, linked: Path, default: Path, external: Path
    ) -> None:
        absent_target = external.parent.resolve() / "absent-default"
        external_file = external.parent.resolve() / "external-file"

        async def expect_roots(selected: Path | None, available_default: Path | None) -> None:
            roots = await self.stdio_discover_root(session, linked, selected)
            self.assertEqual("ok", roots["status"], roots)
            self.assertEqual(str(linked.resolve()), roots["project_root"])
            self.assertEqual(str(default.parent), roots["shared_repository"])
            self.assertEqual("default" if selected is None else "explicit", roots["selection"])
            self.assertEqual(str(default if selected is None else selected.resolve()), roots["work_root"])
            expected_default = None if available_default is None else str(available_default)
            self.assertEqual(expected_default, roots["default_work_root"])

        async def expect_invalid(selected: Path | None, *diagnostic_paths: Path) -> None:
            roots = await self.stdio_discover_root(session, linked, selected)
            self.assertEqual("ROOT_DISCOVERY_INVALID", roots.get("code"), roots)
            for path in diagnostic_paths:
                self.assertIn(str(path), str(roots["message"]))

        with self.subTest(default="missing"):
            self.assertFalse(default.exists(follow_symlinks=False))
            await expect_roots(None, default)
            await expect_roots(external, default)
            self.assertFalse(default.exists(follow_symlinks=False))

        with self.subTest(default="directory"):
            default.mkdir()
            try:
                await expect_roots(None, default)
                await expect_roots(external, default)
            finally:
                default.rmdir()

        with self.subTest(default="regular file"):
            default.write_bytes(b"default")
            try:
                with self.subTest(selection="default"):
                    await expect_invalid(None, default)
                with self.subTest(selection="external"):
                    await expect_roots(external, None)
                self.assertEqual(b"default", default.read_bytes())
            finally:
                default.unlink()

        with self.subTest(selection="external file"):
            external_file.write_bytes(b"external")
            try:
                await expect_invalid(external_file, external_file)
                self.assertEqual(b"external", external_file.read_bytes())
            finally:
                external_file.unlink()

        with self.subTest(default="dangling link"):
            default.symlink_to(absent_target)
            try:
                await expect_roots(external, None)
                await expect_invalid(None, default, absent_target)
                await self.check_stdio_overview_root_selection(session, linked, external)
                self.assertEqual(absent_target, default.readlink())
                self.assertFalse(absent_target.exists())
            finally:
                default.unlink()

    async def check_stdio_overview_root_selection(self, session: ClientSession, linked: Path, external: Path) -> None:
        overview = {"project_root": str(linked), "max_items": 1, "continuation": None}
        selected_page = await session.call_tool(server.OVERVIEW_TOOL, overview | {"work_root": str(external)})
        self.assertFalse(selected_page.is_error)
        page = selected_page.structured_content
        assert isinstance(page, dict)
        self.assertEqual("pinboard-overview/v11", page["schema"])

        wrong = await session.call_tool(server.OVERVIEW_TOOL, overview | {"work_root": str(linked / ".pinboard")})
        self.assertFalse(wrong.is_error)
        wrong_root = wrong.structured_content
        assert isinstance(wrong_root, dict)
        self.assertEqual("OVERVIEW_INVALID", wrong_root["code"])
        self.assertEqual("unchanged", wrong_root["effect"])

    def test_rejects_non_git_directory(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with self.assertRaisesRegex(RootError, "PROJECT_GIT_ROOT_UNAVAILABLE"):
            resolve_source_checkout_root(directory)
        with self.assertRaisesRegex(RootError, "PROJECT_GIT_ROOT_UNAVAILABLE"):
            resolve_shared_repository_root(directory)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
                observe_checkout_identity(directory)
            self.assertEqual(1, git.call_count)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
                observe_candidate_checkout_identity(directory)
            self.assertEqual(1, git.call_count)

    def test_single_pass_checkout_identity_and_working_tree_candidate_at_head(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        unborn = base / "unborn"
        unborn.mkdir()
        self.run_git(unborn, "init", "-b", "main")
        (unborn / "HEAD^{commit}").write_text("decoy\n", encoding="utf-8")
        for observer in (observe_checkout_identity, observe_candidate_checkout_identity):
            with (
                self.subTest(state="unborn", observer=observer.__name__),
                patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git,
            ):
                with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
                    observer(unborn)
                self.assertEqual(1, git.call_count)

        dangling = base / "dangling-checkout"
        dangling.symlink_to(base / "missing-target", target_is_directory=True)
        for observer in (observe_checkout_identity, observe_candidate_checkout_identity):
            with (
                self.subTest(state="broken-symlink", observer=observer.__name__),
                patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git,
            ):
                with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
                    observer(dangling)
                git.assert_not_called()

        repo = base / "repo"
        repo.mkdir()
        self.run_git(repo, "init", "-b", "feature/sub")
        tracked = repo / "tracked.txt"
        tracked.write_text("v1\n", encoding="utf-8")
        self.run_git(repo, "add", "tracked.txt")
        head = self.commit_marker(repo, "v1")
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            self.assertEqual(("feature/sub", head), observe_checkout_identity(repo))
            self.assertEqual(1, git.call_count)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            self.assertEqual(("feature/sub", head), observe_candidate_checkout_identity(repo))
            self.assertEqual(1, git.call_count)

        tracked.write_text("v2\n", encoding="utf-8")
        index_path = repo / ".git" / "index"
        before_index = index_path.read_bytes()
        os.utime(tracked, (1, 1))
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            at_head = read_working_tree_candidate_at_head(repo, head)
            self.assertEqual(1, git.call_count)
        self.assertEqual(before_index, index_path.read_bytes())
        self.assertEqual(read_working_tree_candidate(repo), at_head)

        self.run_git(repo, "checkout", "--", "tracked.txt")
        self.run_git(repo, "switch", "--detach", head)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            self.assertEqual((None, head), observe_candidate_checkout_identity(repo))
            self.assertEqual(1, git.call_count)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
                observe_checkout_identity(repo)
            self.assertEqual(1, git.call_count)

    def _make_three_commit_repo(self) -> tuple[Path, Path, str, str, str]:
        base_dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        non_git = base_dir / "non-git"
        non_git.mkdir()
        repo = base_dir / "repo"
        repo.mkdir()
        self.run_git(repo, "init", "-b", "main")
        tracked = repo / "tracked.txt"
        commits: list[str] = []
        for label in ("c1", "c2", "c3"):
            tracked.write_text(f"{label}\n", encoding="utf-8")
            self.run_git(repo, "add", "tracked.txt")
            commits.append(self.commit_marker(repo, label))
        return non_git, repo, commits[0], commits[1], commits[2]

    def test_batched_merge_delta_revisions_use_one_rev_parse_and_preserve_label_fallbacks(self) -> None:
        _non_git, repo, c1, c2, c3 = self._make_three_commit_repo()
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            resolved = _resolve_merge_delta_revisions(
                repo, old_base=c1, new_base=c2, old_candidate=c2, new_candidate=c3
            )
            self.assertEqual((c1, c2, c2, c3), resolved)
            rev_parses = [call.args[0] for call in git.call_args_list if "rev-parse" in call.args[0]]
            self.assertEqual(1, len(rev_parses), rev_parses)
        for kwargs, expected_label in (
            ({"old_base": "deadbeef" * 5, "new_base": c2, "old_candidate": c2, "new_candidate": c3}, "prior base"),
            ({"old_base": c1, "new_base": "deadbeef" * 5, "old_candidate": c2, "new_candidate": c3}, "new base"),
            ({"old_base": c1, "new_base": c2, "old_candidate": "deadbeef" * 5, "new_candidate": c3}, "prior candidate"),
            ({"old_base": c1, "new_base": c2, "old_candidate": c2, "new_candidate": "deadbeef" * 5}, "new candidate"),
        ):
            with self.subTest(merge_delta_missing=expected_label):
                missing = _resolve_merge_delta_revisions(repo, **kwargs)
                self.assertIsInstance(missing, MergeDeltaUnavailable)
                assert isinstance(missing, MergeDeltaUnavailable)
                self.assertIn(f"for {expected_label} ", missing.message)
        non_full = _resolve_merge_delta_revisions(
            repo, old_base="main~2", new_base=c2, old_candidate=c2, new_candidate=c3
        )
        self.assertEqual(
            MergeDeltaUnavailable("unresolvable-revision", "Merge-delta requires the exact full base commit IDs."),
            non_full,
        )

    def test_batched_landing_range_and_design_anchors_use_one_rev_parse_and_preserve_fallbacks(self) -> None:
        non_git, repo, c1, c2, c3 = self._make_three_commit_repo()
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            landing = read_landing_range(repo, "main", c2, c3, None)
            self.assertIsInstance(landing, LandingRange)
            assert isinstance(landing, LandingRange)
            self.assertEqual(c3, landing.target_revision)
            rev_parses = [call.args[0] for call in git.call_args_list if "rev-parse" in call.args[0]]
            self.assertEqual(1, len(rev_parses), rev_parses)
        missing_target = read_landing_range(repo, "missing-branch", c2, c3, None)
        self.assertEqual(
            LandingRangeUnavailable("Cannot resolve local landing target 'missing-branch'."), missing_target
        )
        for depths, label in (
            (None, "First-parent depths 1 and 0"),
            (work_models.LandingTargetDepths(9, 0), "First-parent depths 9 and 0"),
        ):
            mismatch = read_landing_range(repo, "main", c1, c3, depths)
            self.assertIsInstance(mismatch, LandingRangeUnavailable)
            assert isinstance(mismatch, LandingRangeUnavailable)
            self.assertIn(label, mismatch.message)
        with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
            read_landing_range(non_git, "main", c2, c3, None)

        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git:
            anchors = observe_design_anchors(repo, c1, "main", ("tracked.txt",))
            self.assertEqual(DesignAnchorComparison(c3, ("tracked.txt",), 2), anchors)
            rev_parse_calls = [call for call in git.call_args_list if "rev-parse" in call.args[0]]
            self.assertEqual(1, len(rev_parse_calls))
            env = rev_parse_calls[0].kwargs["env"]
            self.assertEqual(("1", ""), (env["GIT_NO_LAZY_FETCH"], env["GIT_ALLOW_PROTOCOL"]))
        for bad_target in ("-flag", "a..b", "missing"):
            self.assertEqual(DesignAnchorTargetUnresolved(bad_target), observe_design_anchors(repo, c1, bad_target, ()))
        self.assertEqual(DesignAnchorBaseUnreachable(c3), observe_design_anchors(repo, "a" * 40, "main", ()))
        self.assertEqual(DesignAnchorBaseUnreachable(c1), observe_design_anchors(repo, c3, c1, ()))
        with self.assertRaisesRegex(RootError, "PROJECT_GIT_CHECKOUT_UNAVAILABLE"):
            observe_design_anchors(non_git, c1, "main", ())

    def test_current_head_candidate_reads_the_exact_base_diff(self) -> None:
        repository = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.run_git(repository, "init", "-b", "main")
        tracked = repository / "tracked.txt"
        tracked.write_text("base\n", encoding="utf-8")
        self.run_git(repository, "add", "tracked.txt")
        self.run_git(repository, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        base_revision = self.run_git(repository, "rev-parse", "HEAD").strip()
        tracked.write_text("candidate\n", encoding="utf-8")
        self.run_git(repository, "add", "tracked.txt")
        self.run_git(
            repository, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "candidate"
        )
        candidate_revision = self.run_git(repository, "rev-parse", "HEAD").strip()
        index = repository / ".git" / "index"
        original_index = index.read_bytes()
        os.utime(tracked, (1, 1))
        observed = read_current_head_candidate(
            repository, candidate_revision, base_revision, excluded_untracked_paths=()
        )

        self.assertIsInstance(observed, CurrentHeadCandidate)
        assert isinstance(observed, CurrentHeadCandidate)
        self.assertEqual(candidate_revision, observed.identity)
        self.assertIn(b"-base\n+candidate", observed.diff)
        self.assertEqual(original_index, index.read_bytes())

    def test_returning_initialization_reads_an_existing_exclusion_without_write_access(self) -> None:
        repository = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.run_git(repository, "init", "-b", "main")
        exclude = repository / ".git" / "info" / "exclude"
        exclude.write_bytes(b"/.pinboard/\n")
        exclude.chmod(0o400)
        try:
            self.assertIsNone(ensure_git_exclude(repository))
        finally:
            exclude.chmod(0o600)

    def test_concurrent_initialization_appends_the_shared_exclusion_once(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repository = (temporary / "repository").resolve()
        linked = (temporary / "linked").resolve()
        repository.mkdir()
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
        exclude = repository / ".git" / "info" / "exclude"
        original_open = Path.open
        readers_ready = Barrier(2)

        def synchronized_open(path: Path, mode: str = "r") -> io.BufferedIOBase:
            stream = original_open(path, mode)
            if not isinstance(stream, io.BufferedIOBase):
                raise AssertionError("Expected the Git exclude to be opened in binary mode.")
            if path == exclude and mode in {"rb", "a+b"}:
                readers_ready.wait(timeout=5)
            return stream

        with (
            patch.object(Path, "open", synchronized_open),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            results = tuple(executor.map(ensure_git_exclude, (repository, linked)))

        self.assertEqual(1, results.count(exclude))
        self.assertEqual(1, results.count(None))
        self.assertEqual(1, exclude.read_text(encoding="utf-8").splitlines().count("/.pinboard/"))

    def test_store_free_routes_do_not_validate_an_unused_external_work_root(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = project / "source.txt"
        source.write_text("selected authority\n", encoding="utf-8")
        unused_work_root = project / "missing-parent" / "work"

        root_result, root_stdout, root_stderr = self.run_cli(
            "--project-root", str(project), "--work-root", str(unused_work_root), "root"
        )
        self.assertEqual(0, root_result, root_stderr)
        self.assertEqual(str(unused_work_root), json.loads(root_stdout)["work_root"])

        self.run_git(project, "init", "--quiet")
        source_result = call_native_tool(
            server.BRIEF_SOURCES_TOOL,
            {
                "request": {
                    "project_root": str(project),
                    "work_root": str(unused_work_root),
                    "operation": "plan",
                    "max_batch_bytes": 24_000,
                    "manifest": {
                        "schema": "pinboard-brief-sources/v1",
                        "sources": [{"authority_id": "source", "selector": "source.txt", "families": ["contract"]}],
                    },
                }
            },
        )
        self.assertEqual("pinboard-brief-source-plan/v1", source_result["schema"])
        self.assertFalse(unused_work_root.exists())

    def test_symlinked_checkout_and_work_roots_resolve_canonically_and_broken_links_name_target_and_repair(
        self,
    ) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repository = base / "repository"
        repository.mkdir()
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

        relocated_board = base / "boards" / "project-board"
        relocated_board.mkdir(parents=True)
        (repository / ".pinboard").symlink_to(relocated_board, target_is_directory=True)
        repo_link = base / "repository-link"
        repo_link.symlink_to(repository, target_is_directory=True)
        board_link = base / "board-link"
        board_link.symlink_to(relocated_board, target_is_directory=True)

        self.assertEqual(0, main(("--project-root", str(repo_link), "init")))
        self.assertEqual(repository, resolve_source_checkout_root(repo_link))
        self.assertEqual(repository, resolve_shared_repository_root(repo_link))

        for resolved in (
            resolve_durable_roots(repository),
            resolve_durable_roots(repository, repository / ".pinboard"),
            resolve_durable_roots(repo_link),
            resolve_durable_roots(repo_link, board_link),
            mcp_common.resolve_mcp_roots(str(repo_link), str(board_link))[1],
            mcp_common.resolve_mcp_roots(str(repository), str(repository / ".pinboard"))[1],
        ):
            self.assertEqual(relocated_board, resolved.work_root)

        missing_target = base / "missing-checkout"
        dangling_link = base / "dangling-checkout"
        dangling_link.symlink_to(missing_target, target_is_directory=True)
        regular_file = base / "not-a-directory.txt"
        regular_file.write_text("file\n", encoding="utf-8")
        file_link = base / "file-checkout"
        file_link.symlink_to(regular_file)
        loop_link = base / "loop-checkout"
        loop_link.symlink_to(loop_link, target_is_directory=True)

        for broken_link, expected_target, expected_repair in (
            (
                dangling_link,
                missing_target,
                f"Create {missing_target}, or fix or remove the link {dangling_link}, then retry.",
            ),
            (
                file_link,
                regular_file,
                f"Fix or remove the link {file_link}, then retry.",
            ),
            (
                loop_link,
                loop_link,
                f"Fix or remove the link {loop_link}, then retry.",
            ),
        ):
            with self.subTest(broken_link=broken_link.name):
                with self.assertRaises(RootError) as error:
                    resolve_source_checkout_root(broken_link)
                self.assertIn(str(broken_link), str(error.exception))
                self.assertIn(str(expected_target), str(error.exception))
                self.assertIn(expected_repair, str(error.exception))

    def _make_merge_delta_repo(self) -> tuple[Path, str]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name) / "repo"
        repo.mkdir()
        for cmd in (
            ("init", "-b", "main"),
            ("config", "user.name", "Test"),
            ("config", "user.email", "test@example.com"),
        ):
            subprocess.run(["git", *cmd], cwd=repo, check=True, capture_output=True)
        (repo / "shared.txt").write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")
        (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
        old_base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        return repo, old_base

    def test_observe_merge_delta_handles_clean_disjoint_diverged_and_unavailable(self) -> None:
        repo, old_base = self._make_merge_delta_repo()

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

        git("checkout", "-b", "feat-disjoint", old_base)
        (repo / "branch.txt").write_text("branch work\n", encoding="utf-8")
        git("add", "branch.txt")
        git("commit", "-m", "branch work")
        old_cand = git("rev-parse", "HEAD")

        git("checkout", "main")
        (repo / "target.txt").write_text("target work\n", encoding="utf-8")
        git("add", "target.txt")
        git("commit", "-m", "target work")
        new_base = git("rev-parse", "HEAD")

        git("checkout", "feat-disjoint")
        git("merge", "--no-edit", "main")
        new_cand = git("rev-parse", "HEAD")

        objects_dir = repo / ".git" / "objects"
        before_objects = sorted(str(p.relative_to(objects_dir)) for p in objects_dir.rglob("*"))
        delta = observe_merge_delta(
            repo, old_base=old_base, new_base=new_base, old_candidate=old_cand, new_candidate=new_cand
        )
        after_objects = sorted(str(p.relative_to(objects_dir)) for p in objects_dir.rglob("*"))
        self.assertEqual(before_objects, after_objects)
        self.assertIsInstance(delta, MergeDeltaFacts)
        assert isinstance(delta, MergeDeltaFacts)
        self.assertTrue(delta.clean_auto_merge)
        self.assertEqual((), delta.conflict_paths)
        self.assertEqual((), delta.overlapping_files)
        self.assertEqual("matches-mechanical-merge", delta.branch_interdiff_status)
        self.assertEqual((), delta.interdiff_files)
        self.assertEqual(1, delta.target_commit_count)
        self.assertEqual(("target.txt",), delta.target_files)
        self.assertIn("target work", delta.target_commits[0])

        (repo / "extra.txt").write_text("manual edit\n", encoding="utf-8")
        git("add", "extra.txt")
        git("commit", "-m", "manual tweak after merge")
        diverged = observe_merge_delta(
            repo, old_base=old_base, new_base=new_base, old_candidate=old_cand, new_candidate=git("rev-parse", "HEAD")
        )
        self.assertIsInstance(diverged, MergeDeltaFacts)
        assert isinstance(diverged, MergeDeltaFacts)
        self.assertEqual("diverges-from-mechanical-merge", diverged.branch_interdiff_status)
        self.assertEqual(("extra.txt",), diverged.interdiff_files)

        wt = observe_merge_delta(
            repo,
            old_base=old_base,
            new_base=new_base,
            old_candidate="working-tree-state-sha256:" + "a" * 64,
            new_candidate=new_cand,
        )
        self.assertEqual(
            MergeDeltaUnavailable("unresolvable-revision", wt.message)
            if isinstance(wt, MergeDeltaUnavailable)
            else None,
            wt,
        )
        same = observe_merge_delta(
            repo, old_base=old_base, new_base=old_base, old_candidate=old_cand, new_candidate=new_cand
        )
        self.assertIsInstance(same, MergeDeltaUnavailable)
        assert isinstance(same, MergeDeltaUnavailable)
        self.assertEqual("base-unchanged", same.reason)
        non_linear = observe_merge_delta(
            repo, old_base=new_base, new_base=old_base, old_candidate=old_cand, new_candidate=new_cand
        )
        self.assertIsInstance(non_linear, MergeDeltaUnavailable)
        assert isinstance(non_linear, MergeDeltaUnavailable)
        self.assertEqual("non-linear-base", non_linear.reason)

    def test_observe_merge_delta_handles_overlapping_and_conflicted_merges(self) -> None:
        repo, old_base = self._make_merge_delta_repo()

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

        git("checkout", "-b", "feat-overlap", old_base)
        (repo / "shared.txt").write_text("line1-branch\nline2\nline3\nline4\nline5\n", encoding="utf-8")
        git("add", "shared.txt")
        git("commit", "-m", "branch top line")
        old_cand_overlap = git("rev-parse", "HEAD")

        git("checkout", "main")
        (repo / "shared.txt").write_text("line1\nline2\nline3\nline4\nline5-target\n", encoding="utf-8")
        git("add", "shared.txt")
        git("commit", "-m", "target bottom line")
        new_base_overlap = git("rev-parse", "HEAD")

        git("checkout", "feat-overlap")
        git("merge", "--no-edit", "main")
        overlap = observe_merge_delta(
            repo,
            old_base=old_base,
            new_base=new_base_overlap,
            old_candidate=old_cand_overlap,
            new_candidate=git("rev-parse", "HEAD"),
        )
        self.assertIsInstance(overlap, MergeDeltaFacts)
        assert isinstance(overlap, MergeDeltaFacts)
        self.assertTrue(overlap.clean_auto_merge)
        self.assertEqual(("shared.txt",), overlap.overlapping_files)
        self.assertEqual("matches-mechanical-merge", overlap.branch_interdiff_status)

        git("checkout", "-b", "feat-conflict", old_base)
        (repo / "conflict.txt").write_text("branch side\n", encoding="utf-8")
        git("add", "conflict.txt")
        git("commit", "-m", "branch conflict")
        old_cand_conflict = git("rev-parse", "HEAD")

        git("checkout", "main")
        (repo / "conflict.txt").write_text("target side\n", encoding="utf-8")
        git("add", "conflict.txt")
        git("commit", "-m", "target conflict")
        new_base_conflict = git("rev-parse", "HEAD")

        git("checkout", "feat-conflict")
        subprocess.run(["git", "merge", "main"], cwd=repo, check=False, capture_output=True)
        (repo / "conflict.txt").write_text("resolved both\n", encoding="utf-8")
        git("add", "conflict.txt")
        git("commit", "-m", "resolve conflict")
        conflict = observe_merge_delta(
            repo,
            old_base=old_base,
            new_base=new_base_conflict,
            old_candidate=old_cand_conflict,
            new_candidate=git("rev-parse", "HEAD"),
        )
        self.assertIsInstance(conflict, MergeDeltaFacts)
        assert isinstance(conflict, MergeDeltaFacts)
        self.assertFalse(conflict.clean_auto_merge)
        self.assertEqual(("conflict.txt",), conflict.conflict_paths)
        self.assertEqual(("conflict.txt",), conflict.overlapping_files)
        self.assertEqual("manual-conflict-resolution", conflict.branch_interdiff_status)


if __name__ == "__main__":
    unittest.main()
