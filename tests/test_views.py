import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.models import ViewRefreshResult
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import work_brief_models
from pinboard.application.artifacts import NewArtifact
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.application.work_brief_views import build_attempt_brief_views, build_selected_attempt_brief_views
from pinboard.application.work_briefs import canonical_work_brief_bytes
from pinboard.domain import work_models
from tests.artifact_support import write_revision
from tests.sqlite_support import (
    inspect_all_generated_view_facts,
    inspect_generated_view_facts,
    inspect_state,
)
from tests.support import (
    SQLITE_NOW,
    board_reader,
    complete_sqlite_state,
    derive_expected_view_bytes,
    initialize_store,
    loaded_board_history,
    rebuild_facts,
    refresh_facts,
)
from tests.work_brief_support import work_a_brief


def expect_work_brief_success[T](result: work_brief_models.WorkBriefResult[T]) -> T:
    if isinstance(result, work_brief_models.WorkBriefFailure):
        raise AssertionError(str(result))
    return result


class GeneratedViewsTest(unittest.TestCase):
    def _state(self) -> tuple[Path, SQLiteWorkStore]:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        return roots.work_root, store

    def test_generated_views_are_stable_across_unrelated_project_revisions(self) -> None:
        work_root, store = self._state()
        state = inspect_state(store)
        facts = inspect_all_generated_view_facts(store, SQLITE_NOW)

        result = rebuild_facts(facts, work_root, {}, board_reader(work_root, store), SQLITE_NOW)

        self.assertIsNone(result.warning)
        for selector in (
            "views/items/work-a.md",
            "views/attempts/work-a-1.md",
            f"views/history/{state.transition_receipts[0].history_id}.md",
        ):
            text = (work_root / selector).read_text(encoding="utf-8")
            self.assertNotIn("database_revision:", text)
        sparse_item = (work_root / "views" / "items" / "intake-work.md").read_text(encoding="utf-8")
        self.assertIn("- Source: none", sparse_item)
        self.assertIn("- Notes at intake: none", sparse_item)
        self.assertIn("- Current attempt: none", sparse_item)
        self.assertLess(sparse_item.index("## Current position"), sparse_item.index("## Record details"))
        populated_item = (work_root / "views" / "items" / "work-a.md").read_text(encoding="utf-8")
        self.assertIn("- Source: accepted requirement", populated_item)
        self.assertIn("- Notes at intake: Current work remains bounded.", populated_item)
        self.assertIn("### Scope\n\n- The state becomes explicit.", populated_item)
        self.assertIn("### Evidence\n\n- artifacts/design.md", populated_item)
        self.assertIn(
            "### Obligations\n\n- next-decision (deferral not allowed): The next decision can run.", populated_item
        )
        self.assertLess(populated_item.index("Make the state explicit."), populated_item.index("- Subject revision:"))
        ready_item = (work_root / "views" / "items" / "work-c.md").read_text(encoding="utf-8")
        self.assertIn("- Current attempt: none", ready_item)
        self.assertIn("- Dependency eligibility: yes", ready_item)
        terminal_item = (work_root / "views" / "items" / "work-b.md").read_text(encoding="utf-8")
        self.assertIn("- Queue position: none", terminal_item)
        self.assertIn("- Outcome evidence: work-b superseded", terminal_item)
        advanced = replace(
            state,
            lifecycle=replace(state.lifecycle, project=replace(state.lifecycle.project, revision=13)),
        )
        original_views = derive_expected_view_bytes(
            state, {}, loaded_board_history(work_root, state), now=SQLITE_NOW
        ).views
        advanced_views = derive_expected_view_bytes(
            advanced, {}, loaded_board_history(work_root, advanced), now=SQLITE_NOW
        ).views
        self.assertEqual(original_views, advanced_views)

    def test_item_view_labels_allowed_deferral(self) -> None:
        work_root, store = self._state()
        state = inspect_state(store)
        revisions = state.lifecycle.definition_revisions
        revision = next(value for value in revisions if value.item_id == work_models.WorkItemId("work-a"))
        assert isinstance(revision.definition, work_models.WorkItemDefinition)
        allowed = replace(
            revision,
            definition=replace(
                revision.definition,
                obligations=(
                    replace(
                        revision.definition.obligations[0],
                        deferral_policy=work_models.ObligationDeferralPolicy.ALLOWED,
                    ),
                ),
            ),
        )
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                definition_revisions=tuple(allowed if value is revision else value for value in revisions),
            ),
        )

        item = (
            derive_expected_view_bytes(state, {}, loaded_board_history(work_root, state), now=SQLITE_NOW)
            .views["items/work-a.md"]
            .decode()
        )
        self.assertIn("- next-decision (deferral allowed): The next decision can run.", item)

    def test_post_commit_refresh_failure_is_a_repairable_warning(self) -> None:
        work_root, store = self._state()
        with patch(
            "pinboard.adapters.files.views.atomic_replace",
            side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "disk full"),
        ):
            receipt = inspect_state(store).transition_receipts[0]
            result = refresh_facts(
                inspect_generated_view_facts(store, (), (), (receipt.history_id,), SQLITE_NOW),
                work_root,
                {},
                board_reader(work_root, store),
                AggregateViewScope.BOARD_ONLY,
                SQLITE_NOW,
            )

        assert isinstance(result, ViewRefreshResult)
        self.assertEqual(12, result.database_revision)
        self.assertIsNotNone(result.warning)
        assert result.warning is not None
        self.assertIn("generated views need repair", result.warning.message)
        self.assertIn("pinboard views rebuild", result.warning.repair)

    def test_rebuild_preserves_equal_projection_metadata(self) -> None:
        work_root, store = self._state()
        view_root = work_root / "views"

        first = rebuild_facts(
            inspect_all_generated_view_facts(store, SQLITE_NOW),
            work_root,
            {},
            board_reader(work_root, store),
            SQLITE_NOW,
        )

        self.assertIsNone(first.warning)
        paths = tuple(path for path in view_root.rglob("*.md") if path.is_file())
        before = {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}

        second = rebuild_facts(
            inspect_all_generated_view_facts(store, SQLITE_NOW),
            work_root,
            {},
            board_reader(work_root, store),
            SQLITE_NOW,
        )

        self.assertIsNone(second.warning)
        self.assertEqual(
            before, {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}
        )

    def test_live_v2_attempt_view_is_a_complete_rebuildable_projection(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        value = work_a_brief(project)
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.BRIEF, value.attempt_id, 1, ".json", canonical_work_brief_bytes(value)
            ),
        )
        state = complete_sqlite_state()
        reference = replace(
            state.artifact_references[0],
            key=published.key,
            revision=published.revision,
            selector=published.selector,
            content_sha256=published.content_sha256,
            size_bytes=published.size_bytes,
        )
        state = replace(state, artifact_references=(reference, *state.artifact_references[1:]))
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, state)
        facts = inspect_all_generated_view_facts(store, SQLITE_NOW)
        attempt_briefs = expect_work_brief_success(
            build_selected_attempt_brief_views(facts.attempts, ArtifactRepository(roots))
        )

        result = rebuild_facts(facts, roots.work_root, attempt_briefs, board_reader(roots.work_root, store), SQLITE_NOW)

        self.assertIsNone(result.warning)
        path = roots.work_root / "views" / "attempts" / "work-a-1.md"
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("database_revision:", text)
        self.assertIn("typed-json-cutover", text)
        path.unlink()
        facts = inspect_all_generated_view_facts(store, SQLITE_NOW)
        rebuild_facts(
            facts,
            roots.work_root,
            expect_work_brief_success(build_selected_attempt_brief_views(facts.attempts, ArtifactRepository(roots))),
            board_reader(roots.work_root, store),
            SQLITE_NOW,
        )
        self.assertEqual(text, path.read_text(encoding="utf-8"))

    def test_live_attempt_rejects_a_non_json_accepted_brief(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)

        failure = build_attempt_brief_views(complete_sqlite_state(), ArtifactRepository(roots))
        self.assertIsInstance(failure, work_brief_models.WorkBriefFailure)
        assert isinstance(failure, work_brief_models.WorkBriefFailure)
        self.assertEqual(work_brief_models.WorkBriefErrorCode.BRIEF_INVALID, failure.code)
        self.assertIn("work-a-1", failure.message)


if __name__ == "__main__":
    unittest.main()
