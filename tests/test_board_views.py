import contextlib
import fcntl
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import assert_never
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters import generated_views
from pinboard.adapters.files import map_page
from pinboard.adapters.files import views as views_module
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.adapters.files.models import AffectedViews
from pinboard.adapters.files.views import derive_expected_view_bytes
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    authority_operations,
    definition_compatibility,
    hotspot_map,
    ports,
    query_models,
    roadmap,
    stored_state,
    work_brief_models,
)
from pinboard.application import (
    initiatives as initiative_app,
)
from pinboard.application.artifacts import NewArtifact
from pinboard.application.service import create_proposal
from pinboard.cli import transitions, work_views
from pinboard.cli.entrypoint import main
from pinboard.domain import authority_models, decision_models, history, initiatives, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.history import work_item_definition_digest
from pinboard.domain.identifiers import (
    ActionId,
    AttemptId,
    CheckpointId,
    HistoryId,
    HistorySubjectId,
    HostId,
    LeaseId,
    ProposalId,
    TaskId,
    WorkItemId,
)
from pinboard.domain.proposal_models import CreateProposalOperation, ProposalIntake
from pinboard.mcp import contracts as mcp_contracts
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import initiative_operations
from pinboard.mcp import read_operations as mcp_reads
from pinboard.mcp import server as mcp_server
from tests.artifact_support import write_revision
from tests.checkpoint_support import CheckpointFixture
from tests.domain_support import expect_success
from tests.native_support import call_advertised_tool, call_native_tool
from tests.support import (
    HOLD_UNBLOCKER,
    SQLITE_NOW,
    TEST_ROUTE_FACTS,
    JsonObject,
    JsonValue,
    board_reader,
    complete_sqlite_state,
    initialize_store,
    loaded_board_history,
    rebuild_facts,
    refresh_facts,
    test_definition,
    with_definition_dependencies,
    work_root_durable,
)
from tests.test_item_status_facts import ItemLifecycleSupport
from tests.test_proposals import proposal as proposal_input

HOSTILE_TITLE = "</script><img src=x onerror=alert(1)> & <!-- -->"
HOSTILE_INTAKE = "</SCRIPT>\u2028<b>next</b>\u2029&amp;"
BOARD_FILES = ("board.md", "board.html")
AGGREGATE_FILES = (*BOARD_FILES, "map.html")
LATER = SQLITE_NOW + timedelta(days=3)


def _item(
    item_id: WorkItemId,
    state: stored_state.StoredWorkItemState,
    position: int,
    *,
    source: str | None = None,
) -> stored_state.StoredWorkItem:
    return stored_state.StoredWorkItem(
        item_id,
        state,
        None,
        source,
        None,
        "activate",
        None,
        7,
        SQLITE_NOW,
        SQLITE_NOW,
        position,
    )


def _definition(
    item_id: WorkItemId, dependencies: tuple[work_models.Dependency, ...], title: str | None = None
) -> stored_state.ItemDefinitionRevision:
    definition, _digest = test_definition(item_id)
    definition = replace(definition, dependencies=dependencies, title=definition.title if title is None else title)
    digest = work_item_definition_digest(definition)
    assert isinstance(digest, str)
    return stored_state.ItemDefinitionRevision(
        item_id, 1, digest, definition, "Accepted test definition.", TaskId("test-source"), None, digest, 3, SQLITE_NOW
    )


def _every_state() -> stored_state.StoredWorkState:
    """Live items in every state, a terminal item, retained receipts, and both proposal-derived reasons."""

    state = complete_sqlite_state()
    paused = WorkItemId("paused-work")
    review = WorkItemId("review-work")
    blocked = WorkItemId("blocked-work")
    set_aside = WorkItemId("set-aside-work")
    needed = WorkItemId("needed-first")
    paused_definition = _definition(paused, ())
    review_definition = _definition(review, ())
    lifecycle = state.lifecycle
    proposal = stored_state.StoredProposal(
        ProposalId(needed),
        SQLITE_NOW,
        SQLITE_NOW,
        TaskId("source-task"),
        "Needed first",
        "Blocked work needs it.",
        "Blocked work cannot start without it.",
        work_models.PrerequisiteProposalRelation(blocked),
        "Record the prerequisite.",
        "Blocked work can start.",
        "Required before blocked work.",
        None,
        4,
    )
    return replace(
        state,
        lifecycle=replace(
            lifecycle,
            work_items=(
                *lifecycle.work_items,
                _item(review, stored_state.StoredWorkItemState.REVIEW, 5),
                _item(paused, stored_state.StoredWorkItemState.PAUSED, 6),
                _item(needed, stored_state.StoredWorkItemState.READY, 7, source="proposal:needed-first"),
                _item(blocked, stored_state.StoredWorkItemState.BLOCKED, 8),
                _item(set_aside, stored_state.StoredWorkItemState.BLOCKED, 9),
            ),
            unblockers=(
                stored_state.StoredUnblocker(
                    paused, work_models.WaitingForHumanDecision("Which audience should the guide address first?")
                ),
                stored_state.StoredUnblocker(blocked, work_models.WaitingForItemsToFinish((needed,))),
                stored_state.StoredUnblocker(
                    set_aside, work_models.WaitingForOutsideCondition("The vendor publishes its v2 API.")
                ),
            ),
            dependencies=(
                *lifecycle.dependencies,
                stored_state.ItemDependency(
                    blocked,
                    needed,
                    0,
                    checkpoint_id=None,
                ),
            ),
            attempts=(
                *lifecycle.attempts,
                replace(
                    lifecycle.attempts[0],
                    attempt_id=AttemptId("paused-work-1"),
                    item_id=paused,
                    state=work_models.AttemptState.PAUSED,
                    branch="codex/paused-work",
                    accepted_scope_digest=paused_definition.digest,
                ),
                replace(
                    lifecycle.attempts[0],
                    attempt_id=AttemptId("review-work-1"),
                    item_id=review,
                    state=work_models.AttemptState.REVIEW,
                    branch="codex/review-work",
                    candidate_revision="candidate-review",
                    candidate_recorded_at=SQLITE_NOW,
                    accepted_scope_digest=review_definition.digest,
                ),
            ),
            definition_revisions=(
                *lifecycle.definition_revisions,
                review_definition,
                paused_definition,
                _definition(needed, ()),
                _definition(blocked, (needed,)),
                _definition(set_aside, ()),
            ),
        ),
        proposals=replace(
            state.proposals,
            proposals=(*state.proposals.proposals, proposal),
            evidence=(*state.proposals.evidence, stored_state.ProposalEvidence(ProposalId(needed), 0, "source:local")),
            freshness=(
                *state.proposals.freshness,
                stored_state.ProposalFreshness(ProposalId(needed), 0, "Blocked work remains live."),
            ),
        ),
    )


def _with_hostile_text(state: stored_state.StoredWorkState, item_id: WorkItemId) -> stored_state.StoredWorkState:
    revisions = tuple(
        _definition(
            item_id,
            tuple(
                WorkItemId(dependency) if isinstance(dependency, str) else dependency
                for dependency in value.definition.dependencies
            ),
            HOSTILE_TITLE,
        )
        if value.item_id == item_id
        else value
        for value in state.lifecycle.definition_revisions
    )
    items = tuple(
        replace(value, next_action=HOSTILE_INTAKE) if value.item_id == item_id else value
        for value in state.lifecycle.work_items
    )
    return replace(state, lifecycle=replace(state.lifecycle, definition_revisions=revisions, work_items=items))


def _prerequisite_intake() -> ProposalIntake:
    return ProposalIntake(
        ProposalId("required-before-work-c"),
        SQLITE_NOW,
        TaskId("discovering-task"),
        "Required before Work C",
        "Work C needs one newly discovered prerequisite.",
        "The dependency must be preserved before activation.",
        "Record the prerequisite and relationship.",
        "A task can evaluate it.",
        work_models.PrerequisiteProposalRelation(WorkItemId("work-c")),
        "The relationship is current.",
        ("source:local",),
        ("Work C remains ready.",),
        work_models.CheckoutPolicy.COORDINATOR_SELECTED,
        (
            work_models.WorkObligation(
                work_models.ObligationId("proposal-outcome"),
                "A task can evaluate it.",
                work_models.ObligationDeferralPolicy.FORBIDDEN,
            ),
        ),
        (),
        route_facts=TEST_ROUTE_FACTS,
        membership_intent=initiatives.NoInitiativesIntent(),
        related_disposition=initiatives.NoRelatedDisposition(),
    )


def _validatable_state() -> stored_state.StoredWorkState:
    """Live items without attempts, receipts, or artifact references, so full validation can check the ledger."""

    state = complete_sqlite_state()
    return replace(
        state,
        lifecycle=replace(
            state.lifecycle,
            work_items=tuple(
                replace(value, state=stored_state.StoredWorkItemState.READY)
                if value.item_id == WorkItemId("work-a")
                else value
                for value in state.lifecycle.work_items
            ),
            attempts=(),
        ),
        artifact_references=(),
        authority=replace(state.authority, attempt_counters=(), attempt_generations=(), attempt_leases=()),
        transition_receipts=(),
    )


def _with_solved_dependencies() -> stored_state.StoredWorkState:
    """Give the set-aside item solved and live dependencies interleaved, and the review item only a solved one."""

    state = with_definition_dependencies(
        _every_state(),
        WorkItemId("set-aside-work"),
        (WorkItemId("work-b"), WorkItemId("work-c"), WorkItemId("needed-first")),
    )
    return with_definition_dependencies(state, WorkItemId("review-work"), (WorkItemId("work-b"),))


def _map_data(html: str) -> map_page._Page:
    payload = html.split('<script type="application/json" id="map-data">', 1)[1].split("</script>", 1)[0]
    return msgspec.json.decode(payload, type=map_page._Page)


def _page_data(html: str) -> views_module._BoardPage:
    match = re.search(r'<script id="board-data" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match is not None
    return msgspec.json.decode(match.group(1), type=views_module._BoardPage)


def _page_items(html: str) -> list[views_module._BoardPageItem]:
    return list(_page_data(html).items)


def _page_dependencies(item: views_module._BoardPageItem) -> list[tuple[str, bool]]:
    return [(value.item_id, value.on_board) for value in item.dependencies]


def _markdown_groups(markdown: str) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for section in markdown.split("\n## ")[1:]:
        heading, _, body = section.partition("\n")
        if heading == "Initiatives":
            continue
        group_name = re.sub(r" \(\d+\)$", "", heading)
        groups[group_name] = re.findall(
            r"^- \[`([^`]+)`\]\(items/[^)]+\.md\) \([^)]*\) · changed \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC$",
            body,
            re.MULTILINE,
        )
    return groups


def _with_change_times(state: stored_state.StoredWorkState) -> tuple[stored_state.StoredWorkState, dict[str, datetime]]:
    """Give every item, including terminal ones, a distinct change time that the project record never matches."""

    times = {
        str(value.item_id): SQLITE_NOW + timedelta(hours=index, seconds=index)
        for index, value in enumerate(state.lifecycle.work_items, start=1)
    }
    items = tuple(replace(value, updated_at=times[str(value.item_id)]) for value in state.lifecycle.work_items)
    project = replace(state.lifecycle.project, updated_at=SQLITE_NOW + timedelta(days=30))
    return replace(state, lifecycle=replace(state.lifecycle, work_items=items, project=project)), times


def _utc_label(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _utc_instant(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_identity(path: Path) -> tuple[bytes, int, int]:
    return path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns


class _GatedBoard:
    """Delegate composed board reads while letting a test hold a refresh between its read and its writes."""

    def __init__(self, board: ports.BoardReader, read: threading.Event, release: threading.Event) -> None:
        self.board = board
        self.read = read
        self.release = release

    def read_aggregate_snapshot(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> query_models.AggregateViewSnapshot:
        facts = self.board.read_aggregate_snapshot(scope, now)
        self.read.set()
        if not self.release.wait(10):
            raise AssertionError("The held refresh was never released.")
        return facts


def _stored_state_for_work_state(state: work_models.WorkState) -> stored_state.StoredWorkItemState:
    match state:
        case work_models.WorkState.READY:
            return stored_state.StoredWorkItemState.READY
        case work_models.WorkState.ACTIVE:
            return stored_state.StoredWorkItemState.ACTIVE
        case work_models.WorkState.PAUSED:
            return stored_state.StoredWorkItemState.PAUSED
        case work_models.WorkState.REVIEW:
            return stored_state.StoredWorkItemState.REVIEW
        case work_models.WorkState.BLOCKED:
            return stored_state.StoredWorkItemState.BLOCKED
        case _ as unreachable:
            assert_never(unreachable)


class _FixedBoard:
    """A board reader returning one already projected board, for presentation tests."""

    def __init__(self, board: query_models.BoardPortfolio) -> None:
        self.board = board

    def read_aggregate_snapshot(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> query_models.AggregateViewSnapshot:
        items = tuple(
            roadmap.Item(
                WorkItemId(item.overview.item_id),
                item.overview.label,
                _stored_state_for_work_state(item.overview.state),
                tuple(
                    work_models.CheckpointDependency(WorkItemId(dep.item), CheckpointId(dep.checkpoint))
                    if isinstance(dep, history.CheckpointDependencyPayload)
                    else WorkItemId(dep)
                    for dep in item.overview.unsatisfied_dependencies
                ),
                index,
                item.attempt is not None,
                item.overview.state == work_models.WorkState.READY
                and item.overview.preparation is not None
                and item.overview.preparation.status == authority_models.PreparationLeaseStatus.ACTIVE
                and datetime.fromisoformat(item.overview.preparation.expires_at) > now,
                None,
                None,
            )
            for index, item in enumerate(self.board.items)
        )
        projection = roadmap.project(roadmap.Facts(0, (), items, frozenset(), ()))
        if scope is hotspot_map.AggregateViewScope.BOARD_ONLY:
            return query_models.BoardOnlySnapshot(self.board, projection)
        return query_models.BoardAndMapSnapshot(self.board, projection, hotspot_map.Facts((), ()))


class BoardProjectionTest(unittest.TestCase):
    def _ledger(self, state: stored_state.StoredWorkState) -> tuple[Path, DurableRoots, SQLiteWorkStore]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        subprocess.run(("git", "init", "--quiet", str(project)), check=True)
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, state)
        return project, roots, store

    def _rebuild(self, roots: DurableRoots, store: SQLiteWorkStore, now: datetime = SQLITE_NOW) -> None:
        result = rebuild_facts(
            store.read_all_generated_view_facts(now), roots.work_root, {}, board_reader(roots.work_root, store), now
        )
        self.assertIsNone(result.warning)

    def _board(self, roots: DurableRoots) -> tuple[str, str]:
        view_root = roots.work_root / "views"
        return (
            (view_root / "board.md").read_text(encoding="utf-8"),
            (view_root / "board.html").read_text(encoding="utf-8"),
        )

    def _run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main(arguments)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_markdown_groups_live_items_in_saved_order_with_reasons_and_resolving_links(self) -> None:
        _project, roots, store = self._ledger(_every_state())

        self._rebuild(roots, store)

        markdown, html = self._board(roots)
        self.assertIn(views_module.NOTICE, markdown)
        self.assertIn(views_module.NOTICE, html)
        self.assertEqual(
            {
                "In progress": ["work-a", "review-work"],
                "Can start now": ["intake-work", "work-c", "needed-first"],
                "Waiting on other work": ["zz-proposal-a"],
                "On hold": ["paused-work", "blocked-work", "set-aside-work"],
                "Cannot proceed": [],
            },
            _markdown_groups(markdown),
        )
        self.assertIn("  - Waits for:\n    - [`work-c`](items/work-c.md) (can start now)\n", markdown)
        self.assertIn("  - Unlocks 2 items:\n", markdown)
        self.assertIn(
            "  - Work has not started. It waits for [needed-first](items/needed-first.md) to finish.\n", markdown
        )
        self.assertIn("It waits for this outside condition: The vendor publishes its v2 API.", markdown)
        self.assertIn("Work started, but nobody is working on it now because it is on hold.", markdown)
        self.assertIn('"Can start now" means every prerequisite is finished and nothing holds the item', markdown)
        links = re.findall(r"\]\((items/[^)]+)\)", markdown)
        self.assertGreaterEqual(len(links), 10)
        for link in links:
            self.assertTrue((roots.work_root / "views" / link).is_file(), link)

    def test_held_attempt_views_carry_the_hold_sentence_beside_the_brief_or_summary(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        attempt_view = roots.work_root / "views" / "attempts" / "paused-work-1.md"
        brief = b"# Accepted brief bytes\n"
        no_briefs: dict[AttemptId, bytes] = {}
        for briefs in (no_briefs, {AttemptId("paused-work-1"): brief}):
            with self.subTest(brief_backed=bool(briefs)):
                result = rebuild_facts(
                    store.read_all_generated_view_facts(SQLITE_NOW),
                    roots.work_root,
                    briefs,
                    board_reader(roots.work_root, store),
                    SQLITE_NOW,
                )
                self.assertIsNone(result.warning)
                rendered = attempt_view.read_bytes()
                text = rendered.decode()
                if briefs:
                    self.assertTrue(rendered.startswith(brief))
                else:
                    self.assertIn("- State: paused\n", text)
                self.assertIn("## On hold", text)
                self.assertIn("Work started, but nobody is working on it now because it is on hold.", text)
                expected = derive_expected_view_bytes(
                    store.validated_snapshot(),
                    briefs,
                    loaded_board_history(roots.work_root, store.validated_snapshot()),
                    now=SQLITE_NOW,
                ).views
                self.assertEqual(expected["attempts/paused-work-1.md"], rendered)
                self.assertNotIn("## On hold", (attempt_view.parent / "review-work-1.md").read_text())

    def test_board_derives_only_live_items_and_is_independent_of_operation_time(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        self._rebuild(roots, store, SQLITE_NOW)
        first = self._board(roots)

        self._rebuild(roots, store, LATER)

        self.assertEqual(first, self._board(roots))
        markdown, html = first
        self.assertNotIn("`work-b`", markdown)
        self.assertNotIn("items/work-b.md", markdown)
        self.assertNotIn('"work-b"', html)
        self.assertEqual(
            [
                "intake-work",
                "work-a",
                "work-c",
                "zz-proposal-a",
                "review-work",
                "paused-work",
                "needed-first",
                "blocked-work",
                "set-aside-work",
            ],
            [value.item_id for value in _page_items(html)],
        )
        state = store.validated_snapshot()
        self.assertEqual(
            {
                name: derive_expected_view_bytes(
                    state, {}, loaded_board_history(roots.work_root, state), now=SQLITE_NOW
                ).views[name]
                for name in BOARD_FILES
            },
            {
                name: derive_expected_view_bytes(
                    state, {}, loaded_board_history(roots.work_root, state), now=LATER
                ).views[name]
                for name in BOARD_FILES
            },
        )

    def test_both_projections_show_item_times_and_the_latest_live_item_time_as_the_board_time(self) -> None:
        state, times = _with_change_times(_every_state())
        times["work-b"] = SQLITE_NOW + timedelta(days=60)
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(value, updated_at=times[str(value.item_id)]) for value in state.lifecycle.work_items
                ),
            ),
        )
        _project, roots, store = self._ledger(state)

        self._rebuild(roots, store)

        markdown, html = self._board(roots)
        live = {value for groups in _markdown_groups(markdown).values() for value in groups}
        self.assertEqual(9, len(live))
        self.assertNotIn("work-b", live)
        latest = max(times[value] for value in live)
        self.assertLess(latest, times["work-b"])
        self.assertLess(latest, state.lifecycle.project.updated_at)
        self.assertIn(f"Updated {_utc_label(latest)}", markdown)
        self.assertNotIn(_utc_label(times["work-b"]), markdown)
        self.assertNotIn(_utc_label(state.lifecycle.project.updated_at), markdown)
        lines = {
            match.group(1): match.group(2)
            for match in re.finditer(
                r"^- \[`([^`]+)`\]\(items/[^)]+\.md\) \([^)]*\) · changed (.*)$", markdown, re.MULTILINE
            )
        }
        self.assertEqual(live, set(lines))
        for item_id in live:
            self.assertEqual(_utc_label(times[item_id]), lines[item_id])
        self.assertEqual(_utc_instant(latest), _page_data(html).updated_at)
        items = _page_items(html)
        self.assertEqual(live, {value.item_id for value in items})
        for value in items:
            self.assertEqual(_utc_instant(times[value.item_id]), value.updated_at)

    def test_a_board_without_live_items_shows_no_board_time(self) -> None:
        state = _validatable_state()
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(
                        value,
                        state=stored_state.StoredWorkItemState.SUPERSEDED,
                        outcome_evidence="superseded for the test",
                        queue_position=None,
                    )
                    for value in state.lifecycle.work_items
                ),
            ),
        )
        _project, roots, store = self._ledger(state)

        self._rebuild(roots, store)

        markdown, html = self._board(roots)
        self.assertNotIn("Updated ", markdown)
        self.assertNotRegex(markdown, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC")
        self.assertIsNone(_page_data(html).updated_at)
        self.assertEqual([], _page_items(html))

    def test_unrelated_artifact_acceptance_leaves_aggregate_views_current(self) -> None:
        project, roots, store = self._ledger(_validatable_state())
        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        self._rebuild(roots, store)
        view_root = roots.work_root / "views"
        before = {name: _file_identity(view_root / name) for name in AGGREGATE_FILES}
        published = write_revision(
            roots, NewArtifact(work_models.ArtifactKind.EVIDENCE, "later-evidence", 1, ".md", b"later\n")
        )

        accepted = expect_success(store.accept_artifact_reference(roots.work_root, published, LATER, ownership=None))
        self.assertIs(hotspot_map.AggregateViewScope.BOARD_ONLY, accepted.aggregate_scope)

        reloaded = store.validated_snapshot()
        self.assertEqual(LATER, reloaded.lifecycle.project.updated_at)
        expected = derive_expected_view_bytes(
            reloaded, {}, loaded_board_history(roots.work_root, reloaded), now=LATER
        ).views
        self.assertEqual(
            {name: identity[0] for name, identity in before.items()}, {name: expected[name] for name in before}
        )
        self.assertEqual(before, {name: _file_identity(view_root / name) for name in before})
        result, stdout, stderr = self._run_cli(*common, "validate")
        self.assertEqual(0, result, stderr)
        self.assertNotIn("VIEW_REFRESH_REQUIRED", stdout)

    def test_markdown_lists_only_dependencies_that_still_apply(self) -> None:
        _project, roots, store = self._ledger(_with_solved_dependencies())

        self._rebuild(roots, store)

        markdown, _html = self._board(roots)
        self.assertNotIn("`work-b`", markdown)
        self.assertIn("Waits for:\n    - [`work-c`](items/work-c.md)", markdown)

    def test_page_data_orders_dependencies_that_still_apply_before_solved_ones(self) -> None:
        _project, roots, store = self._ledger(_with_solved_dependencies())

        self._rebuild(roots, store)

        _markdown, html = self._board(roots)
        items = {value.item_id: value for value in _page_items(html)}
        self.assertEqual(
            [("work-c", True), ("needed-first", True), ("work-b", False)],
            _page_dependencies(items["set-aside-work"]),
        )
        self.assertEqual(
            [("work-b", False)],
            _page_dependencies(items["review-work"]),
        )

    def test_board_bytes_do_not_depend_on_the_writing_process_timezone(self) -> None:
        state, _times = _with_change_times(_every_state())
        _project, roots, store = self._ledger(state)
        view_root = roots.work_root / "views"
        outputs: list[dict[str, bytes]] = []

        def restore_timezone(previous: str | None) -> None:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

        self.addCleanup(restore_timezone, os.environ.get("TZ"))
        for zone in ("Pacific/Kiritimati", "America/Los_Angeles"):
            os.environ["TZ"] = zone
            time.tzset()
            self._rebuild(roots, store)
            outputs.append({name: (view_root / name).read_bytes() for name in BOARD_FILES})
            expected = derive_expected_view_bytes(
                store.validated_snapshot(),
                {},
                loaded_board_history(roots.work_root, store.validated_snapshot()),
                now=SQLITE_NOW,
            ).views
            self.assertEqual(outputs[-1], {name: expected[name] for name in BOARD_FILES})

        self.assertEqual(outputs[0], outputs[1])

    def test_committed_reorder_refreshes_the_board_order_without_changing_any_time(self) -> None:
        project, roots, store = self._ledger(complete_sqlite_state())
        self._rebuild(roots, store)
        before = {value.item_id: value.updated_at for value in _page_items(self._board(roots)[1])}
        before_board = _page_data(self._board(roots)[1]).updated_at
        current = ["intake-work", "work-a", "work-c", "zz-proposal-a"]
        requested = [*current[1:], current[0]]

        result = mcp_reads._order(
            {
                "request": {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                    "actor_task_id": "priority-owner",
                    "actor_host_id": "local",
                    "order": {
                        "schema": "pinboard-live-order/v1",
                        "expected_order": list(current),
                        "requested_order": list(requested),
                    },
                }
            },
            mcp_execution.CancellationToken(),
        ).record

        self.assertEqual("committed", result.status)
        markdown, html = self._board(roots)
        self.assertEqual(
            ["work-c", "intake-work"],
            _markdown_groups(markdown)["Can start now"],
        )
        self.assertEqual(
            ["zz-proposal-a"],
            _markdown_groups(markdown)["Waiting on other work"],
        )
        self.assertEqual(requested, [value.item_id for value in _page_items(html)])
        self.assertEqual(before, {value.item_id: value.updated_at for value in _page_items(html)})
        self.assertEqual(before_board, _page_data(html).updated_at)

    def test_refresh_rebuild_and_validate_derive_identical_aggregate_bytes(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        view_root = roots.work_root / "views"
        self._rebuild(roots, store)
        rebuilt = {name: (view_root / name).read_bytes() for name in AGGREGATE_FILES}
        for name in AGGREGATE_FILES:
            (view_root / name).unlink()

        for selector in ("roadmap.html", "roadmap.md", "unrelated.md"):
            (view_root / selector).write_text(selector)

        refreshed = refresh_facts(
            store.read_generated_view_facts((), (), (), SQLITE_NOW),
            roots.work_root,
            {},
            board_reader(roots.work_root, store),
            hotspot_map.AggregateViewScope.BOARD_ONLY,
            SQLITE_NOW,
        )

        self.assertIsNone(refreshed.warning)
        self.assertEqual(rebuilt, {name: (view_root / name).read_bytes() for name in AGGREGATE_FILES})
        expected = derive_expected_view_bytes(
            store.validated_snapshot(),
            {},
            loaded_board_history(roots.work_root, store.validated_snapshot()),
            now=SQLITE_NOW,
        ).views
        self.assertEqual(rebuilt, {name: expected[name] for name in AGGREGATE_FILES})
        self.assertEqual("unrelated.md", (view_root / "unrelated.md").read_text())
        self.assertFalse((view_root / "roadmap.html").exists())
        self.assertFalse((view_root / "roadmap.md").exists())

    def test_unchanged_refresh_preserves_aggregate_bytes_inode_and_modification_time(self) -> None:
        _project, roots, store = self._ledger(complete_sqlite_state())
        self._rebuild(roots, store)
        paths = tuple(roots.work_root / "views" / name for name in AGGREGATE_FILES)
        before = {path: _file_identity(path) for path in paths}

        refreshed = refresh_facts(
            store.read_generated_view_facts((), (), (), LATER),
            roots.work_root,
            {},
            board_reader(roots.work_root, store),
            hotspot_map.AggregateViewScope.BOARD_ONLY,
            LATER,
        )

        self.assertIsNone(refreshed.warning)
        self.assertEqual(before, {path: _file_identity(path) for path in paths})

    def test_map_graph_keeps_delivered_edges_and_live_status_while_reducing_redundant_edges(self) -> None:
        state = _validatable_state()
        base = WorkItemId("work-b")
        middle = WorkItemId("work-c")
        top = WorkItemId("work-a")
        state = with_definition_dependencies(state, middle, (base,))
        state = with_definition_dependencies(state, top, (base, middle))
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(item, state=stored_state.StoredWorkItemState.DONE) if item.item_id == base else item
                    for item in state.lifecycle.work_items
                ),
            ),
        )
        _project, roots, store = self._ledger(state)
        self._rebuild(roots, store)
        view_root = roots.work_root / "views"
        html = (view_root / "map.html").read_text()
        data = _map_data(html)
        values = {item.item_id: item for item in data.items}
        self.assertEqual("delivered", values[base].status)
        self.assertEqual("waiting", values[top].status)
        self.assertEqual("items/work-b.md", values[base].target)
        self.assertEqual("board.html#item-work-a", values[top].target)
        self.assertTrue((view_root / values[base].target).is_file())
        self.assertIn((top, middle), data.dependencies)
        self.assertIn((middle, base), data.dependencies)
        self.assertNotIn((top, base), data.dependencies)
        self.assertLess(values[base].column, data.delivered_columns)
        self.assertEqual(data.delivered_columns, values[middle].column)
        self.assertEqual(values[middle].column + 1, values[top].column)
        self.assertIsNone(values[base].delivered_at)
        self.assertEqual((hotspot_map.DeliveryPeriod(None, 0),), data.delivery_periods)
        self.assertTrue(values[base].without_attempts)
        self.assertFalse(values[middle].without_attempts)
        self.assertIn('href="board.html"', html)
        self.assertIn('href="map.html"', (view_root / "board.html").read_text())

    def test_map_inspection_keeps_the_boards_hold_sentence_and_link_parts(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        self._rebuild(roots, store)
        _markdown, board = self._board(roots)
        map_html = (roots.work_root / "views" / "map.html").read_text(encoding="utf-8")
        board_items = {item.item_id: item for item in _page_items(board)}
        map_items = {item.item_id: item for item in _map_data(map_html).items}
        for item_id in ("paused-work", "blocked-work", "set-aside-work"):
            with self.subTest(item_id=item_id):
                board_hold = board_items[item_id].hold
                assert board_hold is not None
                self.assertEqual("on hold", map_items[item_id].status)
                self.assertTrue(map_items[item_id].hold)
                self.assertEqual(board_hold.parts, map_items[item_id].hold)
        self.assertEqual((), map_items["work-c"].hold)

    def test_map_counts_each_owned_document_once_without_artifact_reads_or_unrelated_rows(self) -> None:
        state = complete_sqlite_state()
        brief, requirements, evidence = state.artifact_references
        attempt_id = AttemptId("work-a-1")
        evidence = replace(
            evidence,
            owners=(
                artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
                artifact_identity.CheckpointAddress(
                    attempt_id, CheckpointId("first"), artifact_identity.CheckpointRole.CANDIDATE, 1
                ),
            ),
        )
        _project, roots, store = self._ledger(replace(state, artifact_references=(brief, requirements, evidence)))
        connection = sqlite_store.open_database(roots.database_path, OpenMode.READ_ONLY)
        self.addCleanup(connection.close)
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("Map metadata opened a file")):
            first = sqlite_map.read(connection)
        self.assertEqual(2, len(statements))
        work = next(item for item in first.items if item.item_id == "work-a")
        self.assertEqual(
            (2, brief.size_bytes + evidence.size_bytes), (work.recorded.artifacts, work.recorded.artifact_bytes)
        )
        self.assertNotIn(WorkItemId("work-b"), {item.item_id for item in first.items})

        with store.write() as transaction:
            transaction.connection.executemany(
                "INSERT INTO work_items VALUES (?, 'dropped', NULL, NULL, 'unrelated', NULL, NULL, 0, ?, ?, NULL)",
                ((f"unrelated-{n}", SQLITE_NOW.isoformat(), SQLITE_NOW.isoformat()) for n in range(500)),
            )
        statements.clear()
        self.assertEqual(first, sqlite_map.read(connection))
        self.assertEqual(2, len(statements))

    def test_map_area_and_landmarks_follow_delivered_recorded_shares(self) -> None:
        little = hotspot_map.Item(
            WorkItemId("little"), "Little", hotspot_map.Delivery(None), 1, hotspot_map.RecordedEffort(1, 1, 0, 1, 1)
        )
        large = replace(
            little,
            item_id=WorkItemId("large"),
            recorded=hotspot_map.RecordedEffort(2, 99, 1, 99, 999),
        )
        documents_only = replace(
            little,
            item_id=WorkItemId("documents-only"),
            recorded=hotspot_map.RecordedEffort(1, 0, 0, 0, 1000),
        )
        live = replace(large, item_id=WorkItemId("live"), delivery=None)
        no_attempts = replace(
            little, item_id=WorkItemId("no-attempts"), recorded=hotspot_map.RecordedEffort(0, 0, 0, 0, 0)
        )

        sizes = hotspot_map.recorded_sizes((little, large, documents_only, live, no_attempts))
        self.assertAlmostEqual((0.99 + 0.4995 + 0.99) / 3, sizes[large.item_id].effort.share)
        self.assertAlmostEqual((0.99 + 0.4995) / 2, sizes[large.item_id].documents.share)
        self.assertEqual(0.99, sizes[large.item_id].iterations.share)
        self.assertEqual(0, sizes[documents_only.item_id].iterations.share)
        self.assertEqual(64, sizes[large.item_id].effort.area)
        self.assertEqual(1, sizes[little.item_id].effort.area)
        self.assertTrue(sizes[large.item_id].effort.landmark)
        self.assertFalse(sizes[documents_only.item_id].effort.landmark)
        for key in (live.item_id, no_attempts.item_id):
            self.assertEqual(hotspot_map.LensSize(0, 1, False), sizes[key].effort)
        for size in sizes.values():
            self.assertEqual(hotspot_map.LensSize(0, 1, False), size.uniform)

    def test_map_equal_effort_breaks_landmark_ties_by_id_and_empty_lenses_have_no_landmarks(self) -> None:
        sample = hotspot_map.Item(
            WorkItemId("alpha"), "Sample", hotspot_map.Delivery(None), 1, hotspot_map.RecordedEffort(1, 0, 0, 2, 9)
        )
        items = (replace(sample, item_id=WorkItemId("kilo")), sample, replace(sample, item_id=WorkItemId("bravo")))
        sizing = hotspot_map.recorded_sizes(items)
        self.assertEqual({"alpha", "bravo"}, {key for key, size in sizing.items() if size.effort.landmark})
        self.assertEqual({1 / 3}, {size.effort.share for size in sizing.values()})
        self.assertEqual({64}, {size.effort.area for size in sizing.values()})
        self.assertEqual({hotspot_map.LensSize(0, 1, False)}, {size.iterations for size in sizing.values()})

    def test_latest_successful_receipt_sets_the_period_while_undated_items_lead(self) -> None:
        work_a = WorkItemId("work-a")
        work_c = WorkItemId("work-c")
        state = with_definition_dependencies(_validatable_state(), work_a, ())
        state = with_definition_dependencies(state, work_c, (work_a,))
        later_timestamp = datetime(2026, 11, 1, tzinfo=UTC)
        latest_delivery = datetime(2026, 9, 15, tzinfo=UTC)
        other_delivery = datetime(2026, 10, 15, tzinfo=UTC)

        def close(
            revision: int, item_id: WorkItemId, outcome: str, at: datetime
        ) -> stored_state.StoredTransitionReceipt:
            return stored_state.StoredTransitionReceipt(
                HistoryId(revision),
                revision,
                ActionId(f"close:{item_id}"),
                decision_models.ActionKind.CLOSE,
                HistorySubjectId(item_id),
                None,
                decision_models.AuthorizationKind.PROJECT,
                None,
                None,
                "decision/v1",
                work_models.CanonicalJson(b"{}"),
                "transition-receipt/v1",
                work_models.CanonicalJson(
                    history.encode_transition_receipt_outcome(evidence="Closed.", outcome=outcome)
                ),
                at,
            )

        receipts = (
            close(13, work_c, "done", later_timestamp),
            close(14, work_a, "done", other_delivery),
            close(15, work_c, "done", latest_delivery),
            close(16, work_c, "superseded", later_timestamp),
        )
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                project=replace(state.lifecycle.project, revision=16),
                work_items=tuple(
                    replace(
                        item,
                        state=stored_state.StoredWorkItemState.DONE,
                        outcome_evidence="Delivered.",
                        queue_position=None,
                        updated_at=later_timestamp,
                    )
                    if item.item_id != "zz-proposal-a"
                    else replace(item, queue_position=1)
                    for item in state.lifecycle.work_items
                ),
            ),
            transition_receipts=receipts,
        )
        project, roots, store = self._ledger(state)
        fresh = SQLiteWorkStore(roots.database_path)
        with contextlib.closing(sqlite_store.open_database(roots.database_path, OpenMode.READ_ONLY)) as connection:
            self.assertEqual(hotspot_map.from_state(fresh.validated_snapshot()), sqlite_map.read(connection))
        self._rebuild(roots, store)
        path = roots.work_root / "views" / "map.html"
        rendered = path.read_bytes()
        page = _map_data(rendered.decode())
        values = {item.item_id: item for item in page.items}

        self.assertEqual(latest_delivery, values[work_c].delivered_at)
        self.assertEqual(other_delivery, values[work_a].delivered_at)
        self.assertEqual((None, "2026-09", "2026-10"), tuple(period.month for period in page.delivery_periods))
        self.assertLess(values["intake-work"].column, values["work-b"].column)
        self.assertLess(values["work-b"].column, values[work_c].column)
        self.assertLess(values[work_c].column, values[work_a].column)
        self.assertIn((work_c, work_a), page.dependencies)
        for item_id in ("intake-work", "work-b"):
            self.assertIsNone(values[item_id].delivered_at)
            self.assertEqual("No initiative", page.lanes[values[item_id].lanes[0]].label)
        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])
        self.assertEqual(0, self._run_cli(*common, "views", "rebuild")[0])
        self.assertEqual(rendered, path.read_bytes())

    def test_later_planned_replacement_does_not_redate_a_direct_delivery(self) -> None:
        state = _validatable_state()
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(item, state=stored_state.StoredWorkItemState.DONE) if item.item_id == "work-b" else item
                    for item in state.lifecycle.work_items
                ),
            ),
        )
        project, roots, store = self._ledger(state)
        item_id = WorkItemId("intake-work")
        delivered_at = datetime(2026, 9, 15, tzinfo=UTC)
        plan_at = datetime(2026, 10, 15, tzinfo=UTC)

        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        with patch.object(transitions, "datetime") as clock:
            clock.now.return_value = delivered_at
            result, _stdout, stderr = self._run_cli(
                *common,
                "close",
                item_id,
                "--outcome",
                "done",
                "--reason",
                "Delivered.",
                "--task-id",
                "project-task",
                "--host-id",
                "studio",
                "--json",
            )
        self.assertEqual(0, result, stderr)
        path = roots.work_root / "views" / "map.html"
        initial = _map_data(path.read_text())
        self.assertEqual(delivered_at, next(item.delivered_at for item in initial.items if item.item_id == item_id))

        initiative_started = datetime(2026, 10, 1, tzinfo=UTC)
        initiative = initiative_app.change(
            store,
            initiatives.InitiativeId("current"),
            initiatives.Create(
                initiatives.Definition("Current initiative", "Ship the work", "Group new work", "Work delivered", ())
            ),
            initiatives.HumanReason("Owner", initiative_started.date(), "Group future work."),
            TaskId("project-task"),
            HostId("studio"),
            initiative_started,
        )
        self.assertIsInstance(initiative, int)
        intake = replace(
            _prerequisite_intake(),
            proposal_id=ProposalId("planned-alternative"),
            created_at=plan_at,
            relation=work_models.PlannedReplacementProposalRelation(item_id, "Compare future options."),
            membership_intent=initiatives.OffRoadmapIntent(
                initiatives.HumanReason("Owner", plan_at.date(), "Compare an independent alternative.")
            ),
            related_disposition=initiatives.ExpectedRelatedDisposition(item_id, (), False),
        )
        expect_success(
            create_proposal(
                store,
                CreateProposalOperation(intake),
                plan_at,
                actor_task_id=TaskId("project-task"),
                actor_host_id=HostId("studio"),
            )
        )
        fresh = SQLiteWorkStore(roots.database_path).validated_snapshot()
        delivered = next(item for item in fresh.lifecycle.work_items if item.item_id == item_id)
        self.assertIs(stored_state.StoredWorkItemState.DONE, delivered.state)
        self.assertEqual(plan_at, delivered.updated_at)
        self.assertEqual(0, self._run_cli(*common, "views", "rebuild")[0])
        rebuilt = _map_data(path.read_text())
        self.assertEqual(initial.delivery_periods, rebuilt.delivery_periods)
        nodes = {item.item_id: item for item in rebuilt.items}
        self.assertEqual(delivered_at, nodes[item_id].delivered_at)
        self.assertEqual("Before initiatives", rebuilt.lanes[nodes[item_id].lanes[0]].label)
        self.assertIsNone(nodes["work-b"].delivered_at)
        self.assertEqual("No initiative", rebuilt.lanes[nodes["work-b"].lanes[0]].label)
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])

    def test_hostile_item_text_stays_inert_and_round_trips(self) -> None:
        state = _with_hostile_text(complete_sqlite_state(), WorkItemId("work-c"))
        _project, roots, store = self._ledger(state)

        self._rebuild(roots, store)

        _markdown, html = self._board(roots)
        for raw in ("</script><img", "<img src=x", "<!-- -->", "</SCRIPT>", "<b>next", "\u2028", "\u2029", "&amp;"):
            self.assertNotIn(raw, html)
        self.assertEqual(2, html.lower().count("</script"))
        work_c = next(value for value in _page_items(html) if value.item_id == "work-c")
        self.assertEqual(HOSTILE_TITLE, work_c.title)
        self.assertEqual(HOSTILE_INTAKE, work_c.intake_next_action)
        script = html.rpartition("<script>")[2]
        self.assertNotIn("innerHTML", script)
        self.assertNotIn("insertAdjacentHTML", script)
        self.assertNotIn("document.write", script)

    def test_board_page_is_self_contained_and_offline(self) -> None:
        _project, roots, store = self._ledger(_every_state())

        self._rebuild(roots, store)

        _markdown, html = self._board(roots)
        self.assertNotRegex(html, r"https?://")
        self.assertNotRegex(html, r"<script\b[^>]*\bsrc\s*=")
        self.assertNotRegex(html, r"<link\b")
        self.assertNotRegex(html, r"\bimport\b")
        self.assertNotIn("url(", html)

    def test_page_data_carries_state_chosen_detail_without_action_prompts(self) -> None:
        _project, roots, store = self._ledger(_every_state())

        self._rebuild(roots, store)

        markdown, html = self._board(roots)
        data = _page_data(html)
        self.assertEqual("pinboard-board-page/v4", data.schema)
        self.assertEqual(
            ("In progress", "Can start now", "Waiting on other work", "On hold", "Cannot proceed"),
            data.groups,
        )
        items = {value.item_id: value for value in _page_items(html)}
        attempts = {"work-a", "paused-work", "review-work"}
        for item_id, value in items.items():
            raw_item = msgspec.to_builtins(value)
            self.assertNotIn("prompt", raw_item)
            self.assertNotIn("attempt_id", raw_item)
            self.assertNotIn("item_view", raw_item)
            self.assertTrue(value.effect and value.unlock)
            standing = value.standing
            if item_id in attempts:
                assert isinstance(standing, views_module._BoardPageStanding)
                assert isinstance(standing.checkpoint, views_module._BoardPageUnreadableBrief)
                self.assertEqual(f"{item_id}-1" if item_id != "work-a" else "work-a-1", standing.checkpoint.attempt_id)
            else:
                assert isinstance(standing, views_module._BoardPageNextStep)
                self.assertTrue(standing.text)
        self.assertNotIn("prompt", markdown.lower())
        self.assertNotIn("<textarea", html)
        self.assertNotIn("clipboard", html.lower())
        self.assertEqual("continue", items["work-a"].intake_next_action)
        self.assertEqual("Current work remains bounded.", items["work-a"].intake_notes)
        self.assertEqual(
            [
                {
                    "item_id": "needed-first",
                    "reason": "Inferred prerequisite needed-first: Blocked work cannot start without it.",
                    "on_board": True,
                    "unsatisfied": True,
                }
            ],
            list(msgspec.to_builtins(items["blocked-work"].dependencies)),
        )
        self.assertIn("Original intake context", html)

    def test_page_presents_every_condition_with_its_time_record_and_named_absence(self) -> None:
        _project, roots, store = self._ledger(complete_sqlite_state())
        board = (
            board_reader(roots.work_root, store)
            .read_aggregate_snapshot(hotspot_map.AggregateViewScope.BOARD_ONLY, SQLITE_NOW)
            .board
        )
        receipt_at = SQLITE_NOW + timedelta(hours=1)
        ready_at = SQLITE_NOW + timedelta(hours=2)
        kinds = decision_models.ActionKind
        cases: tuple[tuple[query_models.BoardCondition, tuple[str, datetime | None, str | None, bool]], ...] = (
            (query_models.ActivatedCondition(receipt_at), ("activated", receipt_at, None, False)),
            (query_models.ResumedCondition(receipt_at), ("resumed", receipt_at, None, False)),
            (query_models.PausedCondition(receipt_at, "Wait."), ("paused", receipt_at, "Wait.", False)),
            (query_models.PausedCondition(receipt_at, None), ("paused", receipt_at, None, True)),
            (query_models.BlockedCondition(receipt_at, False), ("blocked", receipt_at, None, True)),
            (query_models.BlockedCondition(receipt_at, True), ("blocked", receipt_at, None, False)),
            (
                query_models.ReboundCondition(receipt_at, work_models.AttemptState.PAUSED, None),
                ("rebound", receipt_at, None, True),
            ),
            (
                query_models.ReboundCondition(receipt_at, work_models.AttemptState.ACTIVE, None),
                ("rebound", receipt_at, None, False),
            ),
            (query_models.SubmittedForReviewCondition(receipt_at), ("submitted", receipt_at, None, False)),
            (query_models.ReviewedReadyCondition(receipt_at, ready_at), ("reviewed-ready", ready_at, None, False)),
            (query_models.ReturnedCondition(receipt_at, "Rework."), ("returned", receipt_at, "Rework.", False)),
            (query_models.RetainedReturnedCondition(receipt_at, None), ("returned", receipt_at, None, True)),
            (query_models.ContinuedCondition(receipt_at, None), ("continued", receipt_at, None, True)),
            (
                query_models.CheckpointAcceptedCondition(receipt_at, "first-step", "Done."),
                ("checkpoint-accepted", receipt_at, "Done.", False),
            ),
            (
                query_models.RetainedCheckpointAcceptedCondition(receipt_at, None, None),
                ("checkpoint-accepted", receipt_at, None, True),
            ),
            (
                query_models.RecordedActionCondition(receipt_at, kinds.DISPATCH),
                ("recorded-action", receipt_at, None, False),
            ),
            (
                query_models.UnreadableCondition(HistoryId(7), receipt_at, "Bad outcome."),
                ("unreadable", receipt_at, None, True),
            ),
            (query_models.NoReceiptCondition(), ("no-receipt", None, None, False)),
        )
        for condition, (kind, at, text, absent) in cases:
            with self.subTest(kind=kind, condition=condition):
                items = tuple(
                    replace(
                        value,
                        attempt=query_models.BoardAttemptProgress(
                            query_models.UnreadableBrief(AttemptId("work-a-1"), "opaque"),
                            condition,
                            (),
                            decision_batch=None,
                        ),
                    )
                    if value.overview.item_id == "work-a"
                    else value
                    for value in board.items
                )
                result = rebuild_facts(
                    store.read_all_generated_view_facts(SQLITE_NOW),
                    roots.work_root,
                    {},
                    _FixedBoard(query_models.BoardPortfolio(items)),
                    SQLITE_NOW,
                )
                self.assertIsNone(result.warning)
                work_a = next(value for value in _page_items(self._board(roots)[1]) if value.item_id == "work-a")
                standing = work_a.standing
                assert isinstance(standing, views_module._BoardPageStanding)
                page = standing.condition
                self.assertEqual(
                    (kind, None if at is None else _utc_instant(at), text, absent),
                    (page.kind, page.at, page.text, page.absence is not None),
                )
                self.assertEqual(at is not None, page.time_source is not None)
                self.assertTrue(page.label)

    def test_page_names_every_changed_definition_field_and_a_retained_definition_schema(self) -> None:
        _project, roots, store = self._ledger(complete_sqlite_state())
        board = (
            board_reader(roots.work_root, store)
            .read_aggregate_snapshot(hotspot_map.AggregateViewScope.BOARD_ONLY, SQLITE_NOW)
            .board
        )
        obligation = work_models.WorkObligation(
            work_models.ObligationId("kept"), "Kept.", work_models.ObligationDeferralPolicy.FORBIDDEN
        )
        changes = query_models.ScopeRevisionChanges(
            tuple(query_models.TextFieldChange(field, None, field.value) for field in query_models.DefinitionTextField),
            tuple(
                query_models.ListFieldChange(field, (field.value,), ()) for field in query_models.DefinitionListField
            ),
            (obligation,),
            (obligation,),
            (query_models.ObligationChange(obligation, replace(obligation, statement="Changed.")),),
        )
        work_a = next(value for value in board.items if value.overview.item_id == "work-a")
        definition = work_a.definition
        assert isinstance(definition, history.ClassifiedWorkItemDefinitionPayload)
        retained = definition_compatibility.HistoricalDefinitionV1(
            definition.acceptance_criteria,
            tuple(value for value in definition.dependencies if isinstance(value, str)),
            definition.effect,
            definition.evidence,
            definition.hypothesis,
            definition.non_scope,
            definition.objective,
            definition.scope,
            definition.title,
            definition.unlock,
        )
        revisions = (*work_a.scope_revisions, query_models.BoardScopeRevision(2, LATER, "Every field.", changes))
        items = tuple(
            replace(value, scope_revisions=revisions, definition=retained) if value is work_a else value
            for value in board.items
        )

        rebuild_facts(
            store.read_all_generated_view_facts(SQLITE_NOW),
            roots.work_root,
            {},
            _FixedBoard(query_models.BoardPortfolio(items)),
            SQLITE_NOW,
        )

        page = next(value for value in _page_items(self._board(roots)[1]) if value.item_id == "work-a")
        latest = page.scope_revisions[-1].changes
        assert isinstance(latest, views_module._BoardPageScopeChanges)
        self.assertEqual(len(query_models.DefinitionTextField), len({value.field for value in latest.texts}))
        self.assertEqual(len(query_models.DefinitionListField), len({value.field for value in latest.lists}))
        self.assertEqual(1, len(latest.obligations_added))
        self.assertEqual(1, len(latest.obligations_changed))
        scope = page.scope
        self.assertEqual((2, None, None), (scope.revision, scope.obligations, scope.checkout_policy))

    def test_order_skips_map_reads_until_the_map_is_missing(self) -> None:
        project, roots, store = self._ledger(_validatable_state())
        self._rebuild(roots, store)
        views = roots.work_root / "views"
        map_path = views / "map.html"
        original = _file_identity(map_path)
        queue = [item.item_id for item in store.read_overview_page(0, 25).items]
        reordered = [*queue[1:], queue[0]]

        def reorder(expected: list[str], requested: list[str]) -> JsonObject:
            return call_advertised_tool(
                mcp_server.ORDER_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "actor_task_id": "priority-owner",
                        "actor_host_id": "local",
                        "order": {
                            "schema": "pinboard-live-order/v1",
                            "expected_order": list[JsonValue](expected),
                            "requested_order": list[JsonValue](requested),
                        },
                    }
                },
            )

        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            self.assertEqual("committed", reorder(queue, reordered)["status"])
            map_reads.assert_not_called()
        self.assertEqual(original, _file_identity(map_path))
        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])

        map_path.unlink()
        for name in ("roadmap.html", "roadmap.md"):
            (views / name).write_text("Retired view.", encoding="utf-8")
        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            self.assertEqual("committed", reorder(reordered, queue)["status"])
            map_reads.assert_called_once()
        self.assertEqual(original[0], map_path.read_bytes())
        self.assertFalse((views / "roadmap.html").exists())
        self.assertFalse((views / "roadmap.md").exists())
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])

    def test_installed_proposal_intake_refreshes_existing_map_and_keeps_its_receipt(self) -> None:
        project, roots, store = self._ledger(_validatable_state())
        self._rebuild(roots, store)
        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])
        map_path = roots.work_root / "views" / "map.html"
        item_id = "new-map-proposal"
        self.assertNotIn(item_id, [item.item_id for item in _map_data(map_path.read_text(encoding="utf-8")).items])

        created = call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(project),
                "work_root": str(roots.work_root),
                "proposal": {**proposal_input(), "proposal_id": item_id},
                "actor_task_id": "proposal-author",
                "actor_host_id": "local",
            },
        )

        self.assertEqual("committed", created["status"], created)
        self.assertEqual("ready", created["item_state"])
        self.assertEqual("committed", created["effect"])
        self.assertEqual("do-not-retry", created["retry"])
        self.assertEqual(["ledger"], created["changed_surfaces"])
        receipts = SQLiteWorkStore(roots.database_path).validated_snapshot().transition_receipts
        receipt = next(receipt for receipt in receipts if receipt.history_id == created["history_id"])
        self.assertEqual(decision_models.ActionKind.INSPECT, receipt.action_kind)
        self.assertEqual(f"inspect:proposal:{item_id}", receipt.action_id)
        self.assertEqual("proposal-intake/v1", receipt.input_schema)
        self.assertEqual(b"{}", receipt.input_payload)
        map_items = [item.item_id for item in _map_data(map_path.read_text(encoding="utf-8")).items]
        self.assertIn(item_id, map_items)
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])

    def test_board_write_failure_is_a_view_warning_with_the_commit_intact(self) -> None:
        project, roots, store = self._ledger(complete_sqlite_state())
        current = ["intake-work", "work-a", "work-c", "zz-proposal-a"]
        requested = [*current[1:], current[0]]
        original_open = os.open

        def refuse_board_lock(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
            if Path(path).name == "board.lock":
                raise PermissionError("board lock denied")
            return original_open(path, flags, mode)

        with patch.object(views_module.os, "open", refuse_board_lock):
            result = mcp_reads._order(
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "actor_task_id": "priority-owner",
                        "actor_host_id": "local",
                        "order": {
                            "schema": "pinboard-live-order/v1",
                            "expected_order": list(current),
                            "requested_order": list(requested),
                        },
                    }
                },
                mcp_execution.CancellationToken(),
            ).record

        assert isinstance(result, mcp_contracts.OrderCommittedWithWarning)
        self.assertEqual("committed-with-warning", result.status)
        assert result.warning is not None
        self.assertIn("generated views need repair", result.warning.message)
        self.assertIn("views rebuild", result.warning.recovery)
        self.assertEqual(
            requested,
            [value.item_id for value in store.read_overview_page(0, 25).items],
        )
        with patch(
            "pinboard.adapters.files.views.atomic_replace",
            side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "disk full"),
        ):
            refreshed = refresh_facts(
                store.read_generated_view_facts((), (), (), SQLITE_NOW),
                roots.work_root,
                {},
                board_reader(roots.work_root, store),
                hotspot_map.AggregateViewScope.BOARD_ONLY,
                SQLITE_NOW,
            )
        self.assertIsNotNone(refreshed.warning)
        with patch.object(views_module.fcntl, "flock", side_effect=OSError("no locks available")):
            unlocked = rebuild_facts(
                store.read_all_generated_view_facts(SQLITE_NOW),
                roots.work_root,
                {},
                board_reader(roots.work_root, store),
                SQLITE_NOW,
            )
        assert unlocked.warning is not None
        self.assertIn("Board lock could not be acquired", unlocked.warning.message)

    def test_cli_close_and_committed_proposal_refresh_the_board(self) -> None:
        project, roots, store = self._ledger(complete_sqlite_state())
        self._rebuild(roots, store)
        retired = roots.work_root / "views" / "roadmap.html"
        retired.mkdir()

        result, _stdout, stderr = self._run_cli(
            "--project-root",
            str(project),
            "--work-root",
            str(roots.work_root),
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

        self.assertEqual(0, result, stderr)
        self.assertIn(f"Retired view could not be removed: {retired}", stderr)
        self.assertIn("pinboard views rebuild", stderr)
        map_html = (roots.work_root / "views" / "map.html").read_text()
        self.assertEqual(
            "delivered", next(item.status for item in _map_data(map_html).items if item.item_id == "intake-work")
        )
        retired.rmdir()
        self._rebuild(roots, store)
        markdown, html = self._board(roots)
        self.assertNotIn("intake-work", markdown)
        self.assertNotIn("intake-work", html)
        committed = create_proposal(
            store,
            CreateProposalOperation(_prerequisite_intake()),
            SQLITE_NOW,
            actor_task_id=TaskId("discovering-task"),
            actor_host_id=HostId("host-a"),
        )
        assert not isinstance(committed, DecisionFailure)

        refreshed = work_views.refresh_effect(roots, store, committed.effect, SQLITE_NOW)

        self.assertIsNone(refreshed.warning)
        markdown, html = self._board(roots)
        self.assertIn("[`required-before-work-c`](items/required-before-work-c.md)", markdown)
        self.assertIn(
            "  - Waits for:\n    - [`required-before-work-c`](items/required-before-work-c.md) (can start now)",
            markdown,
        )
        self.assertIn("required-before-work-c", [value.item_id for value in _page_items(html)])

    def test_rebuild_repairs_all_aggregate_files_and_removes_retired_views(self) -> None:
        project, roots, _store = self._ledger(_validatable_state())
        common = ("--project-root", str(project), "--work-root", str(roots.work_root))
        view_root = roots.work_root / "views"

        view_root.mkdir(exist_ok=True)
        (view_root / "roadmap.md").write_text("retired")
        (view_root / "roadmap.html").write_text("retired")
        (view_root / "roadmap.local.md").write_text("keep this")

        rebuilt, _stdout, rebuild_error = self._run_cli(*common, "views", "rebuild")

        self.assertEqual(0, rebuilt, rebuild_error)
        self.assertTrue(all((view_root / name).is_file() for name in AGGREGATE_FILES))
        self.assertFalse((view_root / "roadmap.md").exists())
        self.assertFalse((view_root / "roadmap.html").exists())
        self.assertEqual("keep this", (view_root / "roadmap.local.md").read_text())
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])
        (view_root / "board.md").unlink()
        (view_root / "board.html").write_text("edited\n", encoding="utf-8")
        (view_root / "map.html").write_text("edited\n", encoding="utf-8")

        result, stdout, stderr = self._run_cli(*common, "validate")

        self.assertEqual(0, result, stderr)
        drift = [line for line in stdout.splitlines() if "VIEW_REFRESH_REQUIRED" in line]
        self.assertEqual(3, len(drift), stdout)
        self.assertTrue(any("board.md" in line for line in drift))
        self.assertTrue(any("board.html" in line for line in drift))
        self.assertTrue(any("map.html" in line for line in drift))
        self.assertEqual(0, self._run_cli(*common, "views", "rebuild")[0])
        self.assertEqual((0, "OK WORK_STATE_VALID\n"), self._run_cli(*common, "validate")[:2])

    def test_overlapping_refreshes_leave_the_board_on_the_later_commit(self) -> None:
        _project, roots, store = self._ledger(complete_sqlite_state())
        self._rebuild(roots, store)
        earlier_read = threading.Event()
        release_earlier = threading.Event()
        # Set when the later refresh either waits for the board lock or, without one, has already written.
        later_progress = threading.Event()
        failures: list[BaseException] = []
        real_flock = fcntl.flock

        def refresh(portfolio: ports.BoardReader) -> None:
            try:
                result = refresh_facts(
                    store.read_generated_view_facts((), (), (), SQLITE_NOW),
                    roots.work_root,
                    {},
                    portfolio,
                    hotspot_map.AggregateViewScope.BOARD_ONLY,
                    SQLITE_NOW,
                )
                if result.warning is not None:
                    raise AssertionError(result.warning.message)
            except BaseException as error:  # Report thread failures to the test thread.
                failures.append(error)
            finally:
                if threading.current_thread() is later_thread:
                    later_progress.set()

        earlier_thread = threading.Thread(
            target=refresh, args=(_GatedBoard(board_reader(roots.work_root, store), earlier_read, release_earlier),)
        )
        later_thread = threading.Thread(target=refresh, args=(board_reader(roots.work_root, store),))

        def observed_flock(descriptor: int, operation: int) -> None:
            if threading.current_thread() is later_thread:
                later_progress.set()
            real_flock(descriptor, operation)

        with patch.object(views_module.fcntl, "flock", observed_flock):
            earlier_thread.start()
            self.assertTrue(earlier_read.wait(10))
            committed = create_proposal(
                store,
                CreateProposalOperation(_prerequisite_intake()),
                SQLITE_NOW,
                actor_task_id=TaskId("discovering-task"),
                actor_host_id=HostId("host-a"),
            )
            assert not isinstance(committed, DecisionFailure)
            later_thread.start()
            self.assertTrue(later_progress.wait(10))
            release_earlier.set()
            earlier_thread.join(10)
            later_thread.join(10)

        self.assertFalse(earlier_thread.is_alive() or later_thread.is_alive())
        self.assertEqual([], failures)
        markdown, html = self._board(roots)
        self.assertIn("required-before-work-c", markdown)
        self.assertIn("required-before-work-c", [value.item_id for value in _page_items(html)])
        expected = derive_expected_view_bytes(
            store.validated_snapshot(),
            {},
            loaded_board_history(roots.work_root, store.validated_snapshot()),
            now=SQLITE_NOW,
        ).views
        self.assertEqual(expected["board.md"], markdown.encode())

    def test_lock_left_by_an_exited_refresher_does_not_block_a_later_refresh(self) -> None:
        _project, roots, store = self._ledger(complete_sqlite_state())
        self._rebuild(roots, store)
        lock_path = roots.work_root / "views" / "board.lock"
        holder = subprocess.Popen(
            (
                sys.executable,
                "-c",
                "import fcntl, os, sys\n"
                "descriptor = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
                "fcntl.flock(descriptor, fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "sys.stdin.read()\n",
                str(lock_path),
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(holder.wait)
        assert holder.stdout is not None
        self.assertEqual("locked\n", holder.stdout.readline())
        probe = os.open(lock_path, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        (roots.work_root / "views" / "board.md").unlink()

        holder.kill()
        holder.wait()
        holder.stdout.close()
        if holder.stdin is not None:
            holder.stdin.close()
        refreshed = refresh_facts(
            store.read_generated_view_facts((), (), (), SQLITE_NOW),
            roots.work_root,
            {},
            board_reader(roots.work_root, store),
            hotspot_map.AggregateViewScope.BOARD_ONLY,
            SQLITE_NOW,
        )

        self.assertIsNone(refreshed.warning)
        self.assertTrue((roots.work_root / "views" / "board.md").is_file())

    def test_initialization_writes_both_board_files(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        subprocess.run(("git", "init", "--quiet", str(project)), check=True)

        result, _stdout, stderr = self._run_cli("--project-root", str(project), "init", "--json")

        self.assertEqual(0, result, stderr)
        markdown = (project / ".pinboard" / "views" / "board.md").read_text(encoding="utf-8")
        self.assertIn("## Can start now (0)\n\n- None.\n", markdown)
        self.assertEqual([], _page_items((project / ".pinboard" / "views" / "board.html").read_text(encoding="utf-8")))

    def test_paused_and_blocked_attempts_omit_being_worked_on_lead_and_keep_hold_sentence(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        self._rebuild(roots, store)

        markdown, html = self._board(roots)
        by_id = {item.item_id: item for item in _page_data(html).items}
        self.assertEqual(("active", "in-progress"), (by_id["work-a"].state, by_id["work-a"].status_key))
        self.assertEqual(("review", "in-progress"), (by_id["review-work"].state, by_id["review-work"].status_key))
        paused = by_id["paused-work"]
        self.assertEqual(("paused", "on-hold"), (paused.state, paused.status_key))
        assert isinstance(paused.standing, views_module._BoardPageStanding)
        self.assertIsNotNone(paused.hold)
        blocked = by_id["blocked-work"]
        self.assertEqual(("blocked", "on-hold"), (blocked.state, blocked.status_key))
        self.assertIsNotNone(blocked.hold)
        self.assertNotIn('item.state === "review" ? "In review" : "Being worked on"', html)
        self.assertIn('item.state === "active" ? "Being worked on" : item.state === "review" ? "In review" : ""', html)
        self.assertNotIn("Being worked on", markdown)

    def test_board_renderers_require_shared_projection_status_without_fallback(self) -> None:
        _project, roots, store = self._ledger(_every_state())
        snapshot = board_reader(roots.work_root, store).read_aggregate_snapshot(
            hotspot_map.AggregateViewScope.BOARD_ONLY, SQLITE_NOW
        )
        empty_projection = roadmap.project(roadmap.Facts(0, (), (), frozenset(), ()))
        with self.assertRaises(KeyError):
            views_module._render_board_markdown(snapshot.board, empty_projection)
        with self.assertRaises(KeyError):
            views_module._render_board_html(snapshot.board, empty_projection)


class BoardPagePathTest(unittest.TestCase):
    def _git(self, repository: Path, *arguments: str) -> None:
        subprocess.run(
            ("git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=test@example.com", *arguments),
            check=True,
            capture_output=True,
        )

    def test_overview_and_item_status_name_board_pages_under_the_selected_work_root(self) -> None:
        for layout in ("linked-worktree", "external-work-root"):
            with self.subTest(layout=layout):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                base = Path(temporary.name).resolve()
                repository = base / "repository"
                subprocess.run(("git", "init", "--quiet", str(repository)), check=True)
                (repository / "tracked.txt").write_text("tracked\n", encoding="utf-8")
                self._git(repository, "add", "tracked.txt")
                self._git(repository, "commit", "--quiet", "-m", "initial")
                if layout == "linked-worktree":
                    project_root = base / "linked"
                    self._git(repository, "worktree", "add", "--quiet", "-b", "linked", str(project_root))
                    work_root = repository / ".pinboard"
                    roots = resolve_durable_roots(repository)
                else:
                    project_root = repository
                    work_root = base / "external-work"
                    roots = resolve_durable_roots(repository, work_root)
                initialize_database(roots, SQLITE_NOW)
                initialize_store(SQLiteWorkStore(roots.database_path), complete_sqlite_state())
                expected = {
                    "markdown": str(work_root / "views" / "board.md"),
                    "html": str(work_root / "views" / "board.html"),
                }
                selected: JsonObject = {"project_root": str(project_root), "work_root": str(work_root)}

                overview = call_advertised_tool("pinboard_overview", selected | {"max_items": 25, "continuation": None})
                status = call_advertised_tool(
                    "pinboard_item_status", {"request": selected | {"operation": "item", "item_id": "work-c"}}
                )

                self.assertEqual("pinboard-overview/v11", overview["schema"])
                self.assertEqual(expected, overview["board"])
                self.assertEqual("pinboard-item-status/v7", status["schema"])
                self.assertEqual(expected, status["board"])
                self.assertNotEqual(project_root, work_root.parent)
                self.assertFalse((work_root / "views" / "board.md").exists())
                self.assertFalse((work_root / "views" / "board.html").exists())


class BoardHistoryTest(ItemLifecycleSupport):
    """The board shows where long-running work stands from records committed through the native workflow."""

    def board_item(self, fixture: CheckpointFixture, item_id: str = "work-a") -> JsonObject:
        html = (fixture.work / "views" / "board.html").read_text(encoding="utf-8")
        match = re.search(r'<script id="board-data" type="application/json">(.*?)</script>', html, re.DOTALL)
        assert match is not None
        items = self.json_array(self.json_object(json.loads(match.group(1)))["items"])
        return next(self.json_object(value) for value in items if self.json_object(value)["item_id"] == item_id)

    def standing(self, fixture: CheckpointFixture) -> JsonObject:
        standing = self.json_object(self.board_item(fixture)["standing"])
        self.assertEqual("attempt", standing["kind"])
        return standing

    def condition(self, fixture: CheckpointFixture) -> JsonObject:
        return self.json_object(self.standing(fixture)["condition"])

    def committed_at(self, fixture: CheckpointFixture, history_id: int) -> str:
        receipts = fixture.store.validated_snapshot().transition_receipts
        return _utc_instant(next(value for value in receipts if int(value.history_id) == history_id).committed_at)

    def rebuild(self, fixture: CheckpointFixture) -> None:
        rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")

    def test_delivered_attempt_revoke_rejects_current_token_and_fences_stale_token(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.close_prerequisite(fixture)
        self.complete(fixture, "The reviewed work was delivered.")
        views_root = fixture.work / "views"
        path = views_root / "map.html"
        before_map = _map_data(path.read_text(encoding="utf-8"))
        delivered = next(item for item in before_map.items if item.item_id == "work-a")
        self.assertEqual("delivered", delivered.status)
        self.rebuild(fixture)
        self.assertEqual(before_map, _map_data(path.read_text(encoding="utf-8")))
        before = fixture.store.validated_snapshot()
        attempt_ids = {entry.attempt_id for entry in before.lifecycle.attempts if entry.item_id == WorkItemId("work-a")}
        generations = sum(entry.attempt_id in attempt_ids for entry in before.authority.attempt_generations)
        self.assertGreater(generations, 0)
        self.assertEqual(generations, delivered.lease_generations)
        outputs = {p: _file_identity(p) for p in views_root.rglob("*") if p.is_file()}
        authority = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_AUTHORITY_TOOL,
            {"request": {**self.roots(fixture), "attempt_id": "work-a-1", "operation": "status"}},
        )
        self.assertEqual("present", authority["status"], authority)
        request: JsonObject = {
            **self.roots(fixture),
            "attempt_id": "work-a-1",
            "operation": "revoke",
            "lease_id": authority["lease_id"],
            "generation": authority["generation"],
            "actor_task_id": "review-owner",
            "actor_host_id": "local",
        }
        generation = authority["generation"]
        assert isinstance(generation, int) and generation > 1
        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            stale = fixture.call_advertised_tool(
                mcp_server.ATTEMPT_AUTHORITY_TOOL, {"request": request | {"generation": generation - 1}}
            )
            self.assertEqual("LEASE_FENCED", stale["code"], stale)
            rejected = fixture.call_advertised_tool(mcp_server.ATTEMPT_AUTHORITY_TOOL, {"request": request})
            self.assertEqual("ACTION_NOT_AVAILABLE", rejected.get("code"), rejected)
            map_reads.assert_not_called()
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual("do-not-retry", rejected["retry"])
        self.assertIs(False, rejected["state_changed"])
        self.assertEqual("unchanged", rejected["effect"])
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertIn(
            {"field": "matching_nonterminal_attempt", "expected": True, "observed": False},
            self.json_array(rejected["mismatches"]),
        )
        observations = {
            entry["field"]: entry["value"] for entry in map(self.json_object, self.json_array(rejected["observed"]))
        }
        self.assertEqual(mcp_server.ATTEMPT_INSPECT_TOOL, observations["next_step_tool"])
        next_input = observations["next_step_input"]
        assert isinstance(next_input, str)
        inspected = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL, self.json_object(json.loads(next_input))
        )
        self.assertIs(True, self.json_object(inspected["continuation"])["terminal"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        self.assertEqual(outputs, {p: _file_identity(p) for p in views_root.rglob("*") if p.is_file()})
        self.assertEqual((0, "OK WORK_STATE_VALID\n", ""), self.run_cli(*fixture.common, "validate"))

    def test_nonterminal_attempt_revoke_records_a_generation_and_skips_the_map(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.rebuild(fixture)
        path = fixture.work / "views" / "map.html"
        before_map = _file_identity(path)
        live = next(item for item in _map_data(before_map[0].decode()).items if item.item_id == "work-a")
        self.assertEqual(0, live.lease_generations)
        subject = {**self.roots(fixture), "attempt_id": "work-a-1"}
        authority = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_AUTHORITY_TOOL, {"request": {**subject, "operation": "status"}}
        )
        self.assertEqual("present", authority["status"], authority)
        generation = authority["generation"]
        assert isinstance(generation, int)
        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            revoked = fixture.call_advertised_tool(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                {
                    "request": {
                        **subject,
                        "operation": "revoke",
                        "lease_id": authority["lease_id"],
                        "generation": generation,
                        "actor_task_id": "review-owner",
                        "actor_host_id": "local",
                    }
                },
            )
            self.assertEqual("committed", revoked["status"], revoked)
            map_reads.assert_not_called()
        self.assertEqual("revoked", revoked["authority_status"])
        self.assertEqual(generation + 1, revoked["generation"])
        reopened = SQLiteWorkStore(fixture.work / "state.sqlite3")
        current = reopened.read_attempt_authority_status(AttemptId("work-a-1"))
        assert current is not None
        self.assertEqual(revoked["generation"], current.generation)
        history_id = revoked["history_id"]
        self.assertIn(history_id, {receipt.history_id for receipt in reopened.validated_snapshot().transition_receipts})
        self.assertEqual(before_map, _file_identity(path))
        self.assertEqual((0, "OK WORK_STATE_VALID\n", ""), self.run_cli(*fixture.common, "validate"))

    def test_revising_a_live_definition_refreshes_the_map_title(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.rebuild(fixture)
        path = fixture.work / "views" / "map.html"
        before = path.read_bytes()
        title = "Describe the revised outcome"
        with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
            self.revise_title(fixture, title)
            map_reads.assert_called_once()
        after = path.read_bytes()
        self.assertNotEqual(before, after)
        data = _map_data(after.decode())
        self.assertEqual(title, next(item.title for item in data.items if item.item_id == "work-a"))
        code, stdout, stderr = self.run_cli(*fixture.common, "validate")
        self.assertEqual(0, code, stderr)
        self.assertNotIn(str(path), stdout)

    def assert_board_parity(self, fixture: CheckpointFixture) -> dict[str, bytes]:
        """Require refresh, rebuild, validation and diagnosis to agree on the board bytes of this ledger."""

        view_root = fixture.work / "views"
        refreshed = {name: (view_root / name).read_bytes() for name in BOARD_FILES}
        for command in ("validate", "diagnose"):
            _status, stdout, stderr = self.run_cli(*fixture.common, command, "--json")
            report = self.json_object(json.loads(stdout))
            if command == "diagnose":
                report = self.json_object(report["validation"])
            drifted = [
                diagnostic
                for diagnostic in self.json_array(report["diagnostics"])
                if self.json_object(diagnostic)["code"] == "VIEW_REFRESH_REQUIRED"
                and str(self.json_object(diagnostic)["path"]).endswith(BOARD_FILES)
            ]
            self.assertEqual([], drifted, f"{command}: {stdout}\n{stderr}")
        self.rebuild(fixture)
        self.assertEqual(refreshed, {name: (view_root / name).read_bytes() for name in BOARD_FILES})
        return refreshed

    def publish_rebind(self, fixture: CheckpointFixture, brief: work_brief_models.WorkBrief) -> None:
        published = call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {**self.roots(fixture), "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(brief)))},
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        self.transition(
            fixture,
            "rebind-attempt:work-a-1",
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )

    def traced_board_read(self, fixture: CheckpointFixture) -> tuple[query_models.BoardPortfolio, list[str], set[str]]:
        """Compose one board read while recording every SQLite statement and table it touches."""

        statements: list[str] = []
        tables: set[str] = set()
        original_open = sqlite_store.open_database

        def recording_open(path: Path, mode: OpenMode) -> sqlite3.Connection:
            connection = original_open(path, mode)

            def authorize(
                action: int, argument: str | None, _second: str | None, _database: str | None, _trigger: str | None
            ) -> int:
                if action == sqlite3.SQLITE_READ and argument is not None:
                    tables.add(argument)
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorize)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(sqlite_store, "open_database", recording_open):
            board = (
                board_reader(fixture.work, fixture.store)
                .read_aggregate_snapshot(hotspot_map.AggregateViewScope.BOARD_ONLY, LATER)
                .board
            )
        return board, [value for value in statements if value.lstrip().upper().startswith("SELECT")], tables

    def grow_unrelated_history(self, fixture: CheckpointFixture, count: int) -> None:
        """Add retained receipts, acceptances and finished attempts that no live card shows."""

        snapshot = fixture.store.validated_snapshot()
        brief_id = next(
            value.artifact_ref_id
            for value in snapshot.artifact_references
            if value.kind == work_models.ArtifactKind.BRIEF
        )
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            revision = connection.execute("SELECT revision FROM project_meta").fetchone()[0]
            for index in range(count):
                subject = f"finished-{index}-1"
                connection.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, item_id, state, branch, base_revision, provenance, brief_artifact_ref_id,
                        brief_artifact_kind, candidate_revision, candidate_recorded_at, accepted_scope_revision,
                        accepted_scope_digest, subject_revision, recorded_at, updated_at
                    ) VALUES (?, 'work-b', 'done', 'old', 'base', 'test', ?, 'brief', NULL, NULL, 1, ?, 1, ?, ?)
                    """,
                    (subject, brief_id, "0" * 64, SQLITE_NOW.isoformat(), SQLITE_NOW.isoformat()),
                )
                for schema in ("checkpoint-acceptance/v2", "transition-receipt/v1"):
                    revision += 1
                    connection.execute(
                        """
                        INSERT INTO transition_history (
                            project_revision, action_id, action_kind, subject_id, authorization_kind, input_schema,
                            input_json, outcome_schema, outcome_json, committed_at
                        ) VALUES (?, 'accept-checkpoint:old', 'accept-checkpoint', ?, 'project', 'decision/v1', '{}',
                                  ?, '{}', ?)
                        """,
                        (revision, subject, schema, SQLITE_NOW.isoformat()),
                    )
            connection.execute("UPDATE project_meta SET revision = ?", (revision,))

    def test_board_read_stays_selected_and_bounded_as_unrelated_history_grows(self) -> None:
        fixture = self.checkpoint_fixture()
        self.return_for_review(fixture, "Rework.")
        candidate = self.submit_candidate(fixture, "reviewed")
        self.record_ready(fixture, candidate)
        before, before_statements, tables = self.traced_board_read(fixture)

        self.grow_unrelated_history(fixture, 30)
        after, after_statements, _tables = self.traced_board_read(fixture)

        self.assertEqual(before, after)
        self.assertEqual(len(before_statements), len(after_statements))
        keyed = [value for value in after_statements if "artifact_key = '" in value]
        self.assertEqual(1, len(keyed), keyed)
        self.assertTrue(
            {"transition_history", "artifact_refs", "work_item_definition_revisions", "preparation_leases"} <= tables
        )
        self.assertNotIn("attempt_leases", tables)
        records = fixture.store.read_board_records(LATER).records
        self.assertEqual(["work-a-1"], [str(value.attempt_id) for value in records.attempts])
        self.assertTrue(
            all(str(value.subject_id) == "work-a-1" for value in records.attempts[0].checkpoint_acceptances)
        )
        live = {value.overview.item_id for value in after.items}
        self.assertEqual(live, {str(value.item_id) for value in records.definition_histories})
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection:
            plans = {
                statement: " ".join(row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}"))
                for statement in after_statements
            }
        expected_indexes = {
            "FROM attempts INDEXED BY one_live_attempt_per_item": "one_live_attempt_per_item",
            "WHERE project_revision IN": "project_revision",
            "outcome_schema = 'checkpoint-acceptance/v2'": "checkpoint_history_by_subject",
            "FROM work_item_definition_revisions": "sqlite_autoindex_work_item_definition_revisions_1",
            "FROM artifact_refs WHERE artifact_ref_id IN": "INTEGER PRIMARY KEY",
            "FROM artifact_ownership WHERE artifact_ref_id IN": "sqlite_autoindex_artifact_ownership",
            "kind = 'evidence' AND artifact_key IN": "sqlite_autoindex_artifact_refs",
        }
        for marker, index in expected_indexes.items():
            selected = [plan for statement, plan in plans.items() if marker in statement]
            self.assertTrue(selected, marker)
            self.assertTrue(all(index in plan for plan in selected), (marker, selected))

    def test_where_it_stands_follows_the_current_brief_and_latest_receipt_through_the_workflow(self) -> None:
        fixture = self.checkpoint_fixture()
        reason = "Missing: `views` evidence for criterion 2."
        returned = self.return_for_review(fixture, reason)

        standing = self.standing(fixture)
        checkpoint = self.json_object(standing["checkpoint"])
        brief_reference = fixture.store.read_latest_artifact_reference(work_models.ArtifactKind.BRIEF, "work-a-1")
        assert brief_reference is not None
        self.assertEqual(
            {
                "kind": "checkpoint",
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "title": fixture.brief.checkpoint.title,
                "brief_revision": brief_reference.revision,
                "brief_accepted_at": _utc_instant(brief_reference.created_at),
            },
            {key: value for key, value in checkpoint.items() if key != "remaining_work"},
        )
        disposition = fixture.brief.checkpoint.disposition
        assert isinstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        self.assertEqual({"kind": "recorded", "text": disposition.remaining_work}, checkpoint["remaining_work"])
        condition = self.condition(fixture)
        self.assertEqual(
            ("returned", self.committed_at(fixture, returned), reason),
            (condition["kind"], condition["at"], condition["text"]),
        )
        self.assertEqual([], standing["milestones"])
        self.assert_board_parity(fixture)

        self.close_prerequisite(fixture)
        self.transition(fixture, "pause:work-a-1", {"reason": "Wait for the maintainer.", "unblocker": HOLD_UNBLOCKER})
        paused = self.condition(fixture)
        self.assertEqual(
            ("paused", self.committed_at(fixture, self.latest_history_id(fixture)), "Wait for the maintainer."),
            (paused["kind"], paused["at"], paused["text"]),
        )
        self.update_receipt(
            fixture,
            self.latest_history_id(fixture),
            outcome_json=json.dumps({"evidence": None, "outcome": "pause"}, separators=(",", ":")),
        )
        self.rebuild(fixture)
        unrecorded = self.condition(fixture)
        self.assertEqual(("paused", None), (unrecorded["kind"], unrecorded["text"]))
        self.assertIsNotNone(unrecorded["absence"])

        self.transition(fixture, "resume:work-a", {})
        self.assertEqual("resumed", self.condition(fixture)["kind"])
        rebound = replace_struct(
            fixture.brief,
            artifact_revision=2,
            checkpoint=replace_struct(
                fixture.brief.checkpoint,
                title="Second checkpoint title",
                disposition=work_brief_models.TerminalCheckpointDisposition(),
            ),
        )
        self.publish_rebind(fixture, rebound)
        checkpoint = self.json_object(self.standing(fixture)["checkpoint"])
        self.assertEqual(("Second checkpoint title", 2), (checkpoint["title"], checkpoint["brief_revision"]))
        self.assertEqual({"kind": "final"}, checkpoint["remaining_work"])
        self.assertEqual(("rebound", None), (self.condition(fixture)["kind"], self.condition(fixture)["text"]))

        candidate = self.submit_candidate(fixture, "resubmitted")
        submitted = self.condition(fixture)
        self.assertEqual(
            ("submitted", self.committed_at(fixture, self.latest_history_id(fixture))),
            (submitted["kind"], submitted["at"]),
        )
        recorded = self.record_ready(fixture, candidate)
        ready = self.condition(fixture)
        ready_reference = next(
            value
            for value in fixture.store.validated_snapshot().artifact_references
            if value.artifact_ref_id == self.json_object(recorded["candidate_review"])["artifact_ref_id"]
        )
        self.assertEqual(("reviewed-ready", _utc_instant(ready_reference.created_at)), (ready["kind"], ready["at"]))
        self.assertIsNone(recorded["warning"])
        self.assert_board_parity(fixture)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(
            (fixture.work / "views" / "board.html").read_bytes(),
            derive_expected_view_bytes(
                reloaded, {}, loaded_board_history(fixture.work, reloaded), now=SQLITE_NOW
            ).views["board.html"],
        )

        (fixture.work / "attempts" / "work-a-1" / "review.md").write_text("A later review.\n", encoding="utf-8")
        _status, stdout, _stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertIn("board.html", stdout)
        self.rebuild(fixture)
        self.assertEqual("submitted", self.condition(fixture)["kind"])
        self.assert_board_parity(fixture)

    def test_ready_record_leaf_refresh_failure_is_a_view_warning_with_the_record_intact(self) -> None:
        fixture = self.checkpoint_fixture()
        self.return_for_review(fixture, "Rework.")
        candidate = self.submit_candidate(fixture, "reviewed")
        original_open = os.open

        def refuse_board_lock(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
            if Path(path).name == "board.lock":
                raise PermissionError("board lock denied")
            return original_open(path, flags, mode)

        with patch.object(views_module.os, "open", refuse_board_lock):
            recorded = self.record_ready(fixture, candidate)

        warning = self.json_object(recorded["warning"])
        self.assertIn("views rebuild", str(warning["recovery"]))
        self.assertEqual("submitted", self.condition(fixture)["kind"])
        self.assertEqual("ready", self.verdict(fixture)["kind"])
        self.rebuild(fixture)
        self.assertEqual("reviewed-ready", self.condition(fixture)["kind"])

    def test_absent_evidence_or_an_unreadable_ready_record_leaves_the_attempt_submitted_for_review(self) -> None:
        fixture = self.checkpoint_fixture()
        self.return_for_review(fixture, "Rework.")
        candidate = self.submit_candidate(fixture, "reviewed")
        recorded = self.record_ready(fixture, candidate)
        self.assertEqual("reviewed-ready", self.condition(fixture)["kind"])
        result = fixture.work / "attempts" / "work-a-1" / "result.md"
        kept = result.read_bytes()
        result.unlink()
        _board, statements, _tables = self.traced_board_read(fixture)
        self.assertEqual([], [value for value in statements if "artifact_key = '" in value])
        self.rebuild(fixture)
        self.assertEqual("submitted", self.condition(fixture)["kind"])
        result.write_bytes(kept)
        selector = str(self.json_object(recorded["candidate_review"])["selector"])
        (fixture.work / selector).write_bytes(b"damaged\n")
        self.rebuild(fixture)
        self.assertEqual("submitted", self.condition(fixture)["kind"])

    def test_milestones_list_only_the_open_attempts_acceptances_newest_first(self) -> None:
        fixture = self.accepted_package_fixture()
        accepted = self.latest_history_id(fixture)
        accepted_at = self.committed_at(fixture, accepted)
        condition = self.condition(fixture)
        self.assertEqual(("checkpoint-accepted", "Accepted evidence."), (condition["kind"], condition["text"]))
        self.assert_board_parity(fixture)
        outcome = json.dumps(
            {
                "candidate": "c",
                "checkpoint": "later-checkpoint",
                "evidence": "Later evidence.",
                "outcome": "accept-checkpoint",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            revision = connection.execute("SELECT revision FROM project_meta").fetchone()[0]
            for offset, subject in enumerate(("work-a-1", "other-attempt-1", "done-attempt-1", "work-a-1")):
                connection.execute(
                    """
                    INSERT INTO transition_history (
                        project_revision, action_id, action_kind, subject_id, authorization_kind, input_schema,
                        input_json, outcome_schema, outcome_json, committed_at
                    ) VALUES (?, ?, 'accept-checkpoint', ?, 'project', 'decision/v1', '{}',
                              'checkpoint-acceptance/v2', ?, ?)
                    """,
                    (
                        revision + 1 + offset,
                        f"accept-checkpoint:{subject}",
                        subject,
                        outcome if offset < 3 else '{"not":"an acceptance"}',
                        (LATER + timedelta(minutes=offset)).isoformat(),
                    ),
                )
            connection.execute("UPDATE project_meta SET revision = ?", (revision + 4,))
        self.rebuild(fixture)

        milestones = [self.json_object(value) for value in self.json_array(self.standing(fixture)["milestones"])]
        self.assertEqual(
            [
                ("unreadable", _utc_instant(LATER + timedelta(minutes=3))),
                ("accepted", _utc_instant(LATER)),
                ("accepted", accepted_at),
            ],
            [(value["kind"], value.get("accepted_at", value.get("committed_at"))) for value in milestones],
        )
        self.assertEqual(
            [("later-checkpoint", "Later evidence."), (fixture.brief.checkpoint.checkpoint_id, "Accepted evidence.")],
            [(value["checkpoint_id"], value["evidence"]) for value in milestones if value["kind"] == "accepted"],
        )
        context = fixture.store.read_completion_context(AttemptId("work-a-1"))
        assert context is not None
        self.assertEqual(
            [value["history_id"] for value in reversed(milestones)],
            [int(value.receipt.history_id) for value in context.checkpoints],
        )

    def test_scope_changes_list_each_revision_with_its_reason_and_mechanical_differences(self) -> None:
        fixture = self.checkpoint_fixture()
        current = call_native_tool(
            mcp_server.ITEM_DEFINITION_TOOL,
            {"request": {**self.roots(fixture), "operation": "current", "item_id": "work-a"}},
        )
        definition = self.json_object(current["definition"])
        scope = [str(value) for value in self.json_array(definition["scope"])]
        obligations = [self.json_object(value) for value in self.json_array(definition["obligations"])]
        revised: JsonObject = {
            **definition,
            "title": "Revised title",
            "scope": [scope[0] + " Edited.", *scope[1:]],
            "obligations": [
                {**obligations[0], "statement": "Changed statement."},
                {"obligation_id": "added-obligation", "statement": "Added.", "deferral_policy": "allowed"},
            ],
        }
        self.transition(
            fixture,
            "revise-item:work-a",
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current["definition_revision"],
                "expected_digest": current["definition_digest"],
                "source_task": "review-owner",
                "reason": "Narrow the scope.",
                "definition": revised,
            },
        )

        item = self.board_item(fixture)
        revisions = [self.json_object(value) for value in self.json_array(item["scope_revisions"])]
        history = fixture.store.read_item_definition_history(WorkItemId("work-a"), limit=10, before_revision=None)
        self.assertEqual(
            [(value.revision, _utc_instant(value.accepted_at), value.reason) for value in reversed(history.revisions)],
            [(value["revision"], value["accepted_at"], value["reason"]) for value in revisions],
        )
        self.assertEqual({"kind": "original"}, revisions[0]["changes"])
        changes = self.json_object(revisions[-1]["changes"])
        self.assertEqual(
            [{"field": "Title", "before": definition["title"], "after": "Revised title"}], changes["texts"]
        )
        self.assertEqual(
            [{"field": "Scope", "added": [scope[0] + " Edited."], "removed": [scope[0]]}], changes["lists"]
        )
        self.assertEqual(["added-obligation (deferral allowed): Added."], changes["obligations_added"])
        self.assertEqual([], changes["obligations_removed"])
        changed = [self.json_object(value) for value in self.json_array(changes["obligations_changed"])]
        self.assertEqual(
            [obligations[0]["statement"], "Changed statement."],
            [str(changed[0][key]).partition("): ")[2] for key in ("before", "after")],
        )
        scope_page = self.json_object(item["scope"])
        self.assertEqual(revisions[-1]["revision"], scope_page["revision"])
        self.assertEqual(revised["scope"], scope_page["scope"])
        self.assertNotIn(
            "work-c", [str(self.json_object(value)["reason"]) for value in self.json_array(item["scope_revisions"])]
        )
        self.assert_board_parity(fixture)

    def test_hostile_record_text_round_trips_and_multiline_remaining_work_stays_verbatim(self) -> None:
        fixture = self.checkpoint_fixture()
        hostile_reason = "Label: `</script>` & <b>bold</b> \u2028 next"
        self.return_for_review(fixture, hostile_reason)
        self.assertEqual(hostile_reason, self.condition(fixture)["text"])
        remaining = "Lead </SCRIPT> line\n\n- Item with `code` & <i>tag</i>\n1. Numbered\u2029item\nReferences: a.md"
        checkpoint = fixture.brief.checkpoint
        self.publish_rebind(
            fixture,
            replace_struct(
                fixture.brief,
                artifact_revision=2,
                checkpoint=replace_struct(
                    checkpoint,
                    title=HOSTILE_TITLE,
                    disposition=work_brief_models.ContinueCheckpointDisposition(remaining),
                ),
            ),
        )
        definition = call_native_tool(
            mcp_server.ITEM_DEFINITION_TOOL,
            {"request": {**self.roots(fixture), "operation": "current", "item_id": "work-a"}},
        )
        self.transition(
            fixture,
            "revise-item:work-a",
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": definition["definition_revision"],
                "expected_digest": definition["definition_digest"],
                "source_task": "review-owner",
                "reason": hostile_reason,
                "definition": {**self.json_object(definition["definition"]), "unlock": HOSTILE_INTAKE},
            },
        )

        checkpoint_page = self.json_object(self.standing(fixture)["checkpoint"])
        self.assertEqual(HOSTILE_TITLE, checkpoint_page["title"])
        self.assertEqual({"kind": "recorded", "text": remaining}, checkpoint_page["remaining_work"])
        revision = self.json_object(self.json_array(self.board_item(fixture)["scope_revisions"])[-1])
        self.assertEqual(hostile_reason, revision["reason"])
        self.assertEqual(
            [
                {
                    "field": "What this unlocks",
                    "before": self.json_object(definition["definition"])["unlock"],
                    "after": HOSTILE_INTAKE,
                }
            ],
            self.json_object(revision["changes"])["texts"],
        )
        self.assert_board_parity(fixture)

    def test_unreadable_brief_is_a_card_notice_while_the_board_refreshes_and_validation_agrees(self) -> None:
        fixture = self.checkpoint_fixture()
        self.return_for_review(fixture, "Rework.")
        brief_reference = fixture.store.read_latest_artifact_reference(work_models.ArtifactKind.BRIEF, "work-a-1")
        assert brief_reference is not None
        (fixture.work / brief_reference.selector).write_bytes(b"{}\n")

        self.close_prerequisite(fixture)

        standing = self.standing(fixture)
        notice = self.json_object(standing["checkpoint"])
        self.assertEqual(("unreadable-brief", "work-a-1"), (notice["kind"], notice["attempt_id"]))
        self.assertEqual("returned", self.json_object(standing["condition"])["kind"])
        self.assertNotIn(
            "work-c", [value.item_id for value in _page_items((fixture.work / "views" / "board.html").read_text())]
        )
        _status, stdout, _stderr = self.run_cli(*fixture.common, "validate", "--json")
        report = self.json_object(json.loads(stdout))
        codes = {str(self.json_object(value)["code"]) for value in self.json_array(report["diagnostics"])}
        self.assertIn("STORAGE_INVARIANT_VIOLATION", codes)
        board_drift = [
            value
            for value in self.json_array(report["diagnostics"])
            if str(self.json_object(value)["path"]).endswith(BOARD_FILES)
        ]
        self.assertEqual([], board_drift)

    def test_damaged_current_format_receipt_fails_only_its_card_and_retained_shapes_render_their_facts(self) -> None:
        fixture = self.checkpoint_fixture()
        returned = self.return_for_review(fixture, "Current reason.")
        self.update_receipt(fixture, returned, outcome_json='{"evidence":"Current reason."}')
        self.rebuild(fixture)
        damaged = self.condition(fixture)
        self.assertEqual("unreadable", damaged["kind"])
        self.assertIn(str(returned), str(damaged["label"]))
        self.assertTrue(
            any(value.item_id == "work-c" for value in _page_items((fixture.work / "views" / "board.html").read_text()))
        )
        self.assert_board_parity(fixture)
        self.update_receipt(
            fixture,
            returned,
            input_schema="decision/v1",
            input_json="{}",
            outcome_json='{"evidence":"Retained reason.","outcome":"return-for-correction"}',
        )
        self.rebuild(fixture)
        retained = self.condition(fixture)
        self.assertEqual(("returned", "Retained reason."), (retained["kind"], retained["text"]))
        self.assert_board_parity(fixture)

    def test_preparation_authority_drives_board_and_roadmap_preparing_status_with_validation_parity(self) -> None:
        fixture = self.checkpoint_fixture()
        item_id = WorkItemId("work-c")
        acquired_at = SQLITE_NOW
        expires_at = acquired_at + timedelta(minutes=30)

        def assert_parity_at(now: datetime) -> tuple[str, str, map_page._Page]:
            refresh = generated_views.refresh(
                work_root_durable(fixture.work),
                fixture.store,
                AffectedViews((), (), (), hotspot_map.AggregateViewScope.BOARD_AND_MAP),
                now,
            )
            self.assertIsNone(refresh.warning)
            view_root = fixture.work / "views"
            live_bytes = {name: (view_root / name).read_bytes() for name in ("board.md", "board.html", "map.html")}
            rebuilt = rebuild_facts(
                fixture.store.read_all_generated_view_facts(now),
                fixture.work,
                {},
                board_reader(fixture.work, fixture.store),
                now,
            )
            self.assertIsNone(rebuilt.warning)
            for name, expected in live_bytes.items():
                self.assertEqual(expected, (view_root / name).read_bytes(), name)
            state = fixture.store.validated_snapshot()
            expected = derive_expected_view_bytes(
                state,
                {},
                loaded_board_history(fixture.work, state),
                now=now,
            )
            for name, content in live_bytes.items():
                self.assertEqual(expected.views[name], content, name)
            return (
                live_bytes["board.md"].decode("utf-8"),
                live_bytes["board.html"].decode("utf-8"),
                _map_data(live_bytes["map.html"].decode("utf-8")),
            )

        def assert_not_preparing_at(now: datetime) -> None:
            board_md, board_html, map_data = assert_parity_at(now)
            self.assertNotIn("work-c", _markdown_groups(board_md)["In progress"])
            self.assertIn("work-c", _markdown_groups(board_md)["Can start now"])
            self.assertNotIn("being prepared", board_md)
            page = _page_data(board_html)
            work_c = next(item for item in page.items if item.item_id == "work-c")
            self.assertEqual(("ready", "Can start now", None), (work_c.state, work_c.group, work_c.preparation))
            self.assertEqual("can start now", next(item.status for item in map_data.items if item.item_id == "work-c"))

        # Absent lease: work-c is under Can start now with no preparing indicator.
        assert_not_preparing_at(acquired_at)

        # Active non-expired preparation lease: work-c moves to In progress with explicit preparing status.
        started = expect_success(
            authority_operations.start_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                task_id=TaskId("prep-task-1"),
                host_id=HostId("prep-host"),
                lease_id=LeaseId("prep-lease-1"),
                acquired_at=acquired_at,
                expires_at=expires_at,
            )
        )
        board_md, board_html, map_data = assert_parity_at(acquired_at + timedelta(minutes=5))
        self.assertIn("work-c", _markdown_groups(board_md)["In progress"])
        self.assertNotIn("work-c", _markdown_groups(board_md)["Can start now"])
        self.assertIn(
            f"  - being prepared · prep-task-1 on prep-host, lease expires {_utc_label(expires_at)}", board_md
        )
        page = _page_data(board_html)
        work_c = next(item for item in page.items if item.item_id == "work-c")
        self.assertEqual(
            (
                "ready",
                "In progress",
                "being prepared",
                views_module._BoardPagePreparation("prep-task-1", "prep-host", _utc_instant(expires_at)),
            ),
            (work_c.state, work_c.group, work_c.status_label, work_c.preparation),
        )
        assert isinstance(work_c.standing, views_module._BoardPageNextStep)
        self.assertIn("Preparation is in progress", work_c.standing.text)
        self.assertEqual("being prepared", next(item.status for item in map_data.items if item.item_id == "work-c"))

        map_path = fixture.work / "views" / "map.html"
        map_before_expiry = _file_identity(map_path)
        with patch("pinboard.cli.work_state_commands.datetime") as clock:
            clock.now.return_value = expires_at
            code, stdout, stderr = self.run_cli(*fixture.common, "validate")
        self.assertEqual(0, code, stderr)
        self.assertTrue(any("VIEW_REFRESH_REQUIRED" in line and str(map_path) in line for line in stdout.splitlines()))
        self.assertEqual(map_before_expiry, _file_identity(map_path))

        # Expired lease (boundary expires_at == now and after): returns to Ready with no preparing indicator.
        for expired_now in (expires_at, expires_at + timedelta(seconds=1)):
            assert_not_preparing_at(expired_now)

        # Released lease: stays under Ready with no preparing indicator even before prior expiry.
        expect_success(
            authority_operations.release_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                lease_id=started.authority.lease_id,
                generation=started.authority.generation,
                released_at=acquired_at + timedelta(minutes=10),
            )
        )
        assert_not_preparing_at(acquired_at + timedelta(minutes=11))

        # Revoked lease: acquire a second generation, revoke it, verify no preparing indicator.
        second = expect_success(
            authority_operations.start_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                task_id=TaskId("prep-task-2"),
                host_id=HostId("prep-host"),
                lease_id=LeaseId("prep-lease-2"),
                acquired_at=acquired_at + timedelta(minutes=12),
                expires_at=acquired_at + timedelta(minutes=42),
            )
        )
        expect_success(
            authority_operations.revoke_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                lease_id=second.authority.lease_id,
                generation=second.authority.generation,
                revoked_at=acquired_at + timedelta(minutes=13),
                actor_task_id=TaskId("coordinator"),
                actor_host_id=HostId("local"),
            )
        )
        assert_not_preparing_at(acquired_at + timedelta(minutes=14))

    def test_board_and_roadmap_read_parity_with_multi_initiative_and_off_roadmap_prerequisite(self) -> None:
        state = with_definition_dependencies(_every_state(), WorkItemId("intake-work"), (WorkItemId("needed-first"),))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        subprocess.run(("git", "init", "--quiet", str(project)), check=True)
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, state)
        reason = initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Group work")
        init_a = initiatives.InitiativeId("alpha")
        init_b = initiatives.InitiativeId("beta")
        self.assertIsInstance(
            initiative_app.change(
                store,
                init_a,
                initiatives.Create(
                    initiatives.Definition(
                        "Alpha initiative", "Ship alpha", "Because alpha", "Alpha works", ("docs/a.md",)
                    )
                ),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        self.assertIsInstance(
            initiative_app.change(
                store,
                init_a,
                initiatives.AddMember(1, WorkItemId("work-c")),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        self.assertIsInstance(
            initiative_app.change(
                store,
                init_a,
                initiatives.AddMember(2, WorkItemId("work-b")),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        self.assertIsInstance(
            initiative_app.change(
                store,
                init_b,
                initiatives.Create(
                    initiatives.Definition("Beta initiative", "Ship beta", "Because beta", "Beta works", ())
                ),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        self.assertIsInstance(
            initiative_app.change(
                store,
                init_b,
                initiatives.AddMember(1, WorkItemId("work-c")),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        self.assertIsInstance(
            initiative_app.change_disposition(
                store,
                initiatives.MarkOffRoadmap(0, WorkItemId("needed-first")),
                reason,
                TaskId("test"),
                HostId("local"),
                SQLITE_NOW,
            ),
            int,
        )
        result = rebuild_facts(
            store.read_all_generated_view_facts(SQLITE_NOW),
            roots.work_root,
            {},
            board_reader(roots.work_root, store),
            SQLITE_NOW,
        )
        self.assertIsNone(result.warning)
        view_root = roots.work_root / "views"
        markdown = (view_root / "board.md").read_text(encoding="utf-8")
        html = (view_root / "board.html").read_text(encoding="utf-8")
        map_data = _map_data((view_root / "map.html").read_text(encoding="utf-8"))
        page = _page_data(html)
        by_id = {item.item_id: item for item in page.items}
        self.assertEqual(1, sum(item.item_id == "work-c" for item in page.items))
        self.assertEqual(
            [("alpha", "Alpha initiative"), ("beta", "Beta initiative")],
            [(i.initiative_id, i.title) for i in by_id["work-c"].initiatives],
        )
        self.assertTrue(by_id["needed-first"].off_roadmap)
        self.assertEqual("Can start now", by_id["needed-first"].group)
        self.assertEqual("Waiting on other work", by_id["intake-work"].group)
        self.assertEqual(["needed-first"], [ref.item_id for ref in by_id["intake-work"].waits_for])
        self.assertIn("(Off-roadmap)", markdown)
        alpha_summary = next(i for i in page.initiatives if i.initiative_id == "alpha")
        self.assertEqual((0, 1, 2), (alpha_summary.delivered, alpha_summary.superseded, alpha_summary.total))
        self.assertIn('id="initiative-history-alpha"', html)
        self.assertIn('href="items/work-b.md"', html)
        shared = next(item for item in map_data.items if item.item_id == "work-c")
        self.assertEqual(["Alpha initiative", "Beta initiative"], [map_data.lanes[i].label for i in shared.lanes])
        self.assertNotIn("wave", markdown.lower())
        self.assertNotIn("wave", html.lower())
        mcp_res = initiative_operations._roadmap_result(store.read_roadmap(SQLITE_NOW)).record
        mcp_payload = msgspec.to_builtins(mcp_res)
        mcp_by_id = {entry["item_id"]: entry["status"] for entry in mcp_payload["items"]}
        for item in page.items:
            self.assertEqual(item.status_key, mcp_by_id[item.item_id]["kind"])


if __name__ == "__main__":
    unittest.main()
