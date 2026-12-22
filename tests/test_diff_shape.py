"""Analyze the patch and commit path dialects emitted by local Git."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from pinboard.adapters.files.root import (
    CurrentHeadCandidate,
    observe_commit_file_touches,
    read_current_head_candidate,
    read_working_tree_candidate,
)
from pinboard.application.diff_shape import (
    DiffShapeElevated,
    DiffShapeQuiet,
    DiffShapeSummary,
    DiffShapeTrigger,
    DirectoryCluster,
    RetouchHotspot,
    ScatteredFile,
    analyze_diff,
)
from tests.checkpoint_support import CheckpointPackageSupport


def _git(project: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Pinboard Tests", "-c", "user.email=pinboard@example.invalid", *arguments],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(project: Path, message: str) -> str:
    _git(project, "add", "--all")
    _git(project, "commit", "-m", message)
    return _git(project, "rev-parse", "HEAD")


def _repeated_hunks(path: str, count: int) -> bytes:
    header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    hunks = "".join(f"@@ -{number} +{number} @@\n-old\n+new\n" for number in range(1, count * 5, 5))
    return (header + hunks).encode()


class DiffShapeTest(unittest.TestCase):
    def git_checkout(self) -> Path:
        project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(project, "init", "-b", "main")
        return project

    def test_patch_counts_real_renames_binary_mode_and_text_that_resembles_headers(self) -> None:
        project = self.git_checkout()
        nested = project / "pkg" / "sub with b" / "next"
        nested.mkdir(parents=True)
        changed = nested / "header.txt"
        changed.write_bytes(b"-- prior\n++ prior\n")
        original = project / "pkg" / 'abcdefgh"wxyz'
        original.write_text("same line\n" * 25, encoding="utf-8")
        binary = project / "pkg" / "binary.dat"
        binary.write_bytes(b"\0old")
        mode = project / "top.txt"
        mode.write_bytes(b"mode only\n")
        removed = project / "gone.txt"
        removed.write_bytes(b"one\ntwo")
        base = _commit(project, "base")
        new_name = project / "pkg" / "\txy"
        _git(project, "mv", str(original), str(new_name))
        new_name.write_text("new line\n" + "same line\n" * 24, encoding="utf-8")
        changed.write_bytes(b"++ new\ndiff --git a/fake b/fake\r\vtext")
        (nested / "newé.txt").write_bytes(b"unrelated addition\n")
        removed.unlink()
        binary.write_bytes(b"\0new")
        _git(project, "update-index", "--chmod=+x", "top.txt")
        mode.chmod(0o755)
        candidate = _commit(project, "candidate")

        observed = read_current_head_candidate(project, candidate, base, excluded_untracked_paths=())
        assert isinstance(observed, CurrentHeadCandidate)
        analysis = analyze_diff(observed.diff, None, 0)
        self.assertEqual(
            (
                "gone.txt",
                "pkg/\txy",
                'pkg/abcdefgh"wxyz',
                "pkg/binary.dat",
                "pkg/sub with b/next/header.txt",
                "pkg/sub with b/next/newé.txt",
                "top.txt",
            ),
            analysis.changed_files,
        )
        self.assertEqual(
            DiffShapeSummary(
                7,
                4,
                4,
                5,
                0,
                (DirectoryCluster("pkg", 3), DirectoryCluster(".", 2), DirectoryCluster("pkg/sub with b/next", 2)),
                (),
                None,
                DiffShapeQuiet(),
            ),
            analysis.summary,
        )

    def test_gitlink_pointer_updates_count_outer_paths_in_all_captured_formats(self) -> None:
        project = self.git_checkout()
        nested_project = self.git_checkout()
        (nested_project / "content.txt").write_text("before\n", encoding="utf-8")
        _commit(nested_project, "first submodule revision")
        paths = ("pkg/first", "pkg/has b spaces", "pkg/line\nbreak", 'pkg/quote"é', "pkg/last")
        for number, path in enumerate(paths):
            _git(
                project,
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "add",
                "--name",
                f"link-{number}",
                str(nested_project),
                path,
            )
        # This real text patch starts with the same words as Git's synthetic pointer hunk.
        ordinary = project / "z.txt"
        ordinary.write_text("Subproject commit " + "1" * 40 + "\n", encoding="utf-8")
        base = _commit(project, "outer base")
        _git(nested_project, "mv", "content.txt", "renamed.txt")
        (nested_project / "new.txt").write_text("nested addition\n", encoding="utf-8")
        _commit(nested_project, "second submodule revision")
        for path in paths:
            _git(project / path, "fetch", "origin")
            _git(project / path, "checkout", "FETCH_HEAD")
        ordinary.write_text("Subproject commit " + "2" * 40 + "\n", encoding="utf-8")
        candidate = _commit(project, "outer updates")
        for submodule_format in ("short", "log", "diff"):
            with self.subTest(submodule_format=submodule_format):
                _git(project, "config", "diff.submodule", submodule_format)
                observed = read_current_head_candidate(project, candidate, base, excluded_untracked_paths=())
                assert isinstance(observed, CurrentHeadCandidate)
                analysis = analyze_diff(observed.diff, None, 0)
                self.assertEqual(tuple(sorted((*paths, "z.txt"))), analysis.changed_files)
                self.assertEqual(
                    DiffShapeSummary(
                        6,
                        1,
                        1,
                        1,
                        0,
                        (DirectoryCluster("pkg", 5),),
                        (),
                        None,
                        DiffShapeElevated((DiffShapeTrigger.SAME_DIRECTORY_FANOUT,)),
                    ),
                    analysis.summary,
                )

        _git(project, "config", "diff.submodule", "short")
        (project / paths[0] / "renamed.txt").write_text("dirty submodule\n", encoding="utf-8")
        analysis = analyze_diff(read_working_tree_candidate(project).diff, None, 0)
        self.assertEqual(paths[:1], analysis.changed_files)
        self.assertEqual(DiffShapeSummary(1, 0, 0, 0, 0, (), (), None, DiffShapeQuiet()), analysis.summary)

    def test_inline_patch_distinguishes_a_gitlink_from_a_replacement_directory(self) -> None:
        project = self.git_checkout()
        nested_project = self.git_checkout()
        (nested_project / "content.txt").write_text("nested\n", encoding="utf-8")
        gitlink_revision = _commit(nested_project, "nested revision")
        _git(project, "-c", "protocol.file.allow=always", "submodule", "add", str(nested_project), "pkg/link")
        link = _commit(project, "Gitlink")
        _git(project, "update-index", "--force-remove", "pkg/link")
        replacement = project / "pkg" / "link" / "content.txt"
        replacement.write_text("outer\n", encoding="utf-8")
        blob = _git(project, "hash-object", "-w", "pkg/link/content.txt")
        _git(project, "update-index", "--add", "--cacheinfo", f"100644,{blob},pkg/link/content.txt")
        _git(project, "config", "diff.submodule", "diff")
        _git(project, "commit", "-m", "replace Gitlink")
        directory = _git(project, "rev-parse", "HEAD")
        observed = read_current_head_candidate(project, directory, link, excluded_untracked_paths=())
        assert isinstance(observed, CurrentHeadCandidate), observed
        analysis = analyze_diff(observed.diff, None, 0)
        self.assertEqual(("pkg/link", "pkg/link/content.txt"), analysis.changed_files)
        self.assertEqual(DiffShapeSummary(2, 1, 1, 0, 0, (), (), None, DiffShapeQuiet()), analysis.summary)

        _git(project, "update-index", "--force-remove", "pkg/link/content.txt")
        replacement.write_text("nested\n", encoding="utf-8")
        _git(project, "update-index", "--add", "--cacheinfo", f"160000,{gitlink_revision},pkg/link")
        _git(project, "commit", "-m", "restore Gitlink")
        restored = _git(project, "rev-parse", "HEAD")
        observed = read_current_head_candidate(project, restored, directory, excluded_untracked_paths=())
        assert isinstance(observed, CurrentHeadCandidate), observed
        analysis = analyze_diff(observed.diff, None, 0)
        self.assertEqual(("pkg/link", "pkg/link/content.txt"), analysis.changed_files)
        self.assertEqual(DiffShapeSummary(2, 1, 0, 1, 0, (), (), None, DiffShapeQuiet()), analysis.summary)

    def test_thresholds_are_independent_and_report_ranked_evidence(self) -> None:
        below = (
            _repeated_hunks("pkg/z", 7)
            + _repeated_hunks("pkg/c", 3)
            + _repeated_hunks("pkg/b", 2)
            + _repeated_hunks("pkg/a", 3)
        )
        touches = (b"pkg/b", b"pkg/z", b"pkg/b", b"pkg/z")
        quiet = analyze_diff(below, touches, 1).summary
        self.assertIsInstance(quiet.signal, DiffShapeQuiet)
        self.assertEqual((DirectoryCluster("pkg", 4),), quiet.directory_clusters)
        self.assertEqual(
            (
                ScatteredFile("pkg/z", 7),
                ScatteredFile("pkg/a", 3),
                ScatteredFile("pkg/c", 3),
                ScatteredFile("pkg/b", 2),
            ),
            quiet.scattered_files,
        )
        self.assertEqual((RetouchHotspot("pkg/b", 2), RetouchHotspot("pkg/z", 2)), quiet.retouch_hotspots)
        extra = _repeated_hunks("pkg/d", 1)
        scattered = _repeated_hunks("pkg/z", 8) + below.removeprefix(_repeated_hunks("pkg/z", 7))
        for diff, paths, returns, triggers in (
            (below + extra, None, 1, (DiffShapeTrigger.SAME_DIRECTORY_FANOUT,)),
            (scattered, (), 1, (DiffShapeTrigger.FILE_HUNK_SCATTER,)),
            (below, (*touches, b"pkg/z"), 1, (DiffShapeTrigger.COMMIT_RETOUCH_CHURN,)),
            (below, None, 2, (DiffShapeTrigger.REPEATED_CORRECTION_RETURNS,)),
            (scattered + extra, (*touches, b"pkg/z"), 2, tuple(DiffShapeTrigger)),
        ):
            with self.subTest(triggers=triggers):
                signal = analyze_diff(diff, paths, returns).summary.signal
                assert isinstance(signal, DiffShapeElevated)
                self.assertEqual(triggers, signal.triggers)

    def test_ranked_lists_bound_the_evidence_without_changing_full_patch_counts(self) -> None:
        directories = ("f", "e", "d", "c", "b", "a")
        diff = b"".join(
            _repeated_hunks(f"{directory}/first", 2) + _repeated_hunks(f"{directory}/second", 1)
            for directory in directories
        )
        touched = tuple(f"{directory}/first".encode() for directory in directories)
        analysis = analyze_diff(diff, touched * 2, 0)
        self.assertEqual(12, len(analysis.changed_files))
        self.assertEqual(12, analysis.summary.changed_file_count)
        self.assertEqual(18, analysis.summary.total_hunks)
        self.assertEqual(
            tuple(DirectoryCluster(directory, 2) for directory in "abcde"), analysis.summary.directory_clusters
        )
        self.assertEqual(
            tuple(ScatteredFile(f"{directory}/first", 2) for directory in "abcde"), analysis.summary.scattered_files
        )
        self.assertEqual(
            tuple(RetouchHotspot(f"{directory}/first", 2) for directory in "abcde"), analysis.summary.retouch_hotspots
        )

    def test_git_touch_range_preserves_path_bytes_and_rejects_unavailable_ranges(self) -> None:
        project = self.git_checkout()
        repeated = project / "repeated.txt"
        repeated.write_bytes(b"base")
        base = _commit(project, "base")
        odd_path = project / "\nodd\tfile.txt"
        for content in (b"first", b"second", b"third"):
            repeated.write_bytes(content)
            odd_path.write_bytes(content)
            candidate = _commit(project, content.decode())
        paths = observe_commit_file_touches(project, base, candidate)
        assert paths is not None
        self.assertCountEqual([b"repeated.txt", b"\nodd\tfile.txt"] * 3, paths)
        self.assertEqual((), observe_commit_file_touches(project, base, base))
        self.assertIsNone(observe_commit_file_touches(project, candidate, base))
        self.assertIsNone(observe_commit_file_touches(project, "f" * 40, candidate))
        self.assertIsNone(observe_commit_file_touches(project / "missing", base, candidate))


class GitlinkReviewPacketTest(CheckpointPackageSupport):
    def test_native_review_job_elevates_gitlink_fanout_from_a_log_snapshot(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        history_id = self.return_for_correction(fixture, "Review the Gitlink update.", "gitlinks")
        (fixture.project / "return-gitlinks.json").unlink()
        _git(fixture.project, "config", "diff.submodule", "log")
        paths = [f"pkg/module-{number}" for number in range(5)]
        for path in paths:
            (fixture.project / path).mkdir(parents=True)
            _git(fixture.project, "update-index", "--add", "--cacheinfo", f"160000,{fixture.candidate_revision},{path}")
        (fixture.project / "tracked.txt").write_text("base\n", encoding="utf-8")
        _git(fixture.project, "add", "tracked.txt")
        _git(fixture.project, "commit", "-m", "Gitlink-only candidate against the base")
        candidate = self.submit_review(fixture, "base", "gitlink-worker")
        job = self.review_result(
            fixture, {"kind": "correction", "candidate_revision": candidate, "correction_history_id": history_id}
        )
        self.assertEqual("ready", job["status"], job)
        packet = self.json_object(job["verification_packet"])
        self.assertEqual(paths, packet["changed_files"])
        self.assertEqual(
            {
                "signal": {"kind": "elevated", "triggers": ["same-directory-fanout"]},
                "changed_file_count": 5,
                "total_hunks": 0,
                "total_added_lines": 0,
                "total_deleted_lines": 0,
                "correction_return_count": 1,
                "directory_clusters": [{"directory": "pkg", "changed_file_count": 5}],
                "scattered_files": [],
                "retouch_hotspots": [{"path": "tracked.txt", "touch_count": 2}],
            },
            packet["diff_shape"],
        )
