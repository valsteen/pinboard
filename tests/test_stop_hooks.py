"""Cross-runtime continuation and fail-open native Stop events."""

import io
import json
import subprocess
import sys
import unittest
from collections.abc import Callable, Iterator
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard import claude_stop, codex_hook, hook_reminders, stop_hook
from pinboard.adapters.files.root import read_working_tree_candidate
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import query_models
from pinboard.domain import work_models
from pinboard.domain.identifiers import TaskId
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject
from tests.test_hook_reminders import _post_tool_use_payload, _run_post_tool_use
from tests.work_brief_support import work_c_brief

CONVERSATION = "conversation-id"


def _run_stop(entry: Callable[[], int], event: JsonObject) -> tuple[int, str, str]:
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(event).encode()))
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        patch.object(sys, "argv", ["pinboard-stop"]),
        patch.object(sys, "stdin", stdin),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = entry()
    return code, stdout.getvalue(), stderr.getvalue()


def _direct_event(cwd: Path, reply: str, *, session_id: str | None = CONVERSATION) -> JsonObject:
    event: JsonObject = {
        "cwd": str(cwd),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": reply,
        "transcript_path": "/unavailable/do-not-read.jsonl",
    }
    if session_id is not None:
        event["session_id"] = session_id
    return event


class SharedStopHookTest(CheckpointPackageSupport):
    def test_both_native_stops_remind_owned_work_on_status_and_skip_questions_and_waits(self) -> None:
        fixture = self.active_fixture()
        default_board = fixture.project / ".pinboard"
        if not default_board.exists():
            default_board.symlink_to(fixture.work)
        db_path = fixture.work / "state.sqlite3"
        before = db_path.read_bytes()
        for entry in (codex_hook.stop_main, claude_stop.stop_main):
            with self.subTest(entry=entry.__module__):
                for reply in ("The checks passed.", "Progress recorded.\n" * 15000):
                    event = _direct_event(fixture.project, reply, session_id=fixture.brief.owner_task_id)
                    code, stdout, stderr = _run_stop(entry, event)
                    self.assertEqual((0, ""), (code, stderr))
                    outcome = self.json_object(json.loads(stdout))
                    self.assertEqual({"decision", "reason"}, set(outcome))
                    self.assertEqual("block", outcome["decision"])
                    self.assertIn("Pinboard active work reminder", str(outcome["reason"]))
                    self.assertEqual((0, "", ""), _run_stop(entry, event | {"stop_hook_active": True}))

                for reply in (
                    "Should I change the scope? The tests passed.",
                    "Waiting for your approval.",
                    "Do you approve applying the patch that exceeds the agreed scope?",
                ):
                    event = _direct_event(fixture.project, reply, session_id=fixture.brief.owner_task_id)
                    self.assertEqual((0, "", ""), _run_stop(entry, event))

        self.assertEqual(before, db_path.read_bytes())

    def test_native_stops_isolate_callers_on_main_and_the_origin_default(self) -> None:
        for branch in ("main", "trunk"):
            fixture = self.checkpoint_fixture(
                submitted=False, configure_brief=lambda brief, branch=branch: replace_struct(brief, branch=branch)
            )
            if branch == "trunk":
                subprocess.run(
                    ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
                    cwd=fixture.project,
                    check=True,
                    capture_output=True,
                )
            for entry in (codex_hook.stop_main, claude_stop.stop_main):
                with self.subTest(branch=branch, host=entry.__module__):
                    owner = _direct_event(fixture.project, "Tests passed.", session_id=fixture.brief.owner_task_id)
                    absent = _direct_event(fixture.project, "Tests passed.", session_id=None)
                    self.assertIn("Pinboard active work reminder", _run_stop(entry, owner)[1])
                    self.assertEqual((0, "", ""), _run_stop(entry, absent))
                    self.assertEqual((0, "", ""), _run_stop(entry, owner | {"session_id": "another-session"}))
                    self.assertEqual((0, "", ""), _run_stop(entry, owner | {"agent_id": "reviewer-agent"}))

    def test_native_stops_check_worker_authority_at_evaluation_time_in_a_linked_worktree(self) -> None:
        fixture = self.checkpoint_fixture(submitted=False, checkout_selection=work_models.CheckoutSelection.ISOLATED)
        lease = self.native_attempt_acquire(fixture, "active-worker")
        acquired = datetime.fromisoformat(str(lease["acquired_at"]))
        expires = datetime.fromisoformat(str(lease["expires_at"]))
        owner = _direct_event(fixture.project, "Tests passed.", session_id=fixture.brief.owner_task_id)
        worker = owner | {"agent_id": "active-worker"}
        absent = _direct_event(fixture.project, "Tests passed.", session_id=None)
        for entry in (codex_hook.stop_main, claude_stop.stop_main):
            with self.subTest(host=entry.__module__), patch.object(stop_hook, "datetime", wraps=datetime) as clock:
                clock.now.return_value = acquired
                self.assertIn("Pinboard active work reminder", _run_stop(entry, worker)[1])
                self.assertIn("Pinboard active work reminder", _run_stop(entry, absent)[1])
                self.assertEqual((0, "", ""), _run_stop(entry, owner | {"agent_id": "reviewer-agent"}))
                clock.now.return_value = expires
                self.assertEqual((0, "", ""), _run_stop(entry, worker))
                self.assertIn("Pinboard active work reminder", _run_stop(entry, owner)[1])

    def _activate_sibling_attempt(self, fixture: CheckpointFixture, branch: str) -> str:
        brief = replace_struct(
            work_c_brief(), branch=branch, base_revision=fixture.brief.base_revision, owner_task_id="other-owner"
        )
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        prepared = fixture.call_advertised_tool(
            mcp_server.PREPARATION_AUTHORITY_TOOL,
            {
                "request": {
                    **roots,
                    "operation": "start",
                    "item_id": brief.item_id,
                    "task_id": brief.owner_task_id,
                    "host_id": "local",
                    "ttl_seconds": 300,
                }
            },
        )
        self.assertEqual("committed", prepared["status"], prepared)
        published = fixture.call_advertised_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {**roots, "brief": self.json_object(json.loads(msgspec.json.encode(brief)))},
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])["artifact_ref_id"]
        action = self.native_actions(fixture, "activate", brief.item_id, role="preparer", lease=prepared)
        invocation = self.json_object(action["invocation"])
        request = self.json_object(self.json_object(invocation["arguments"])["request"])
        activated = fixture.call_advertised_tool(
            mcp_server.TRANSITION_TOOL, {"request": request | {"payload": {"brief_artifact_ref_id": reference}}}
        )
        self.assertEqual("committed", activated["status"], activated)
        return brief.owner_task_id

    def test_hooks_consider_all_live_bindings_before_using_unbound_or_cross_branch_work(self) -> None:
        for shares_branch in (True, False):
            fixture = self.checkpoint_fixture(submitted=False)
            branch = fixture.brief.branch if shares_branch else "main"
            if not shares_branch:
                subprocess.run(["git", "switch", "-c", branch], cwd=fixture.project, check=True, capture_output=True)
            sibling = self._activate_sibling_attempt(fixture, branch)
            for entry, host in ((codex_hook.stop_main, "codex"), (claude_stop.stop_main, "claude")):
                with self.subTest(host=host, shares_branch=shares_branch):
                    argv = [f"pinboard-{host}-post-tool-use"]
                    for caller, attempt in ((fixture.brief.owner_task_id, "work-a-1"), (sibling, "work-c-1")):
                        stop = _direct_event(fixture.project, "Tests passed.", session_id=caller)
                        self.assertIn(attempt, _run_stop(entry, stop)[1])
                        publication = _post_tool_use_payload(fixture.project, "git push origin", session_id=caller)
                        code, stdout, stderr = _run_post_tool_use(publication, argv)
                        self.assertEqual((0, ""), (code, stderr))
                        if shares_branch or caller == sibling:
                            self.assertIn(f"{attempt} on {branch}", stdout)
                        else:
                            self.assertEqual("", stdout)

    def test_native_publication_rejects_mixed_branch_and_caller_observations(self) -> None:
        read_branch_owners = SQLiteWorkStore.read_branch_owners

        def bind_after_branch_read(
            fixture: CheckpointFixture, store: SQLiteWorkStore, branch: str
        ) -> query_models.BranchOwnersFacts:
            owners = read_branch_owners(store, branch)
            if not owners.owners:
                self._activate_sibling_attempt(fixture, branch)
                self.native_attempt_acquire(fixture, "new-worker")
            return owners

        for host in ("codex", "claude"):
            with self.subTest(host=host):
                fixture = self.checkpoint_fixture(submitted=False)
                subprocess.run(["git", "switch", "-c", "main"], cwd=fixture.project, check=True, capture_output=True)
                argv = [f"pinboard-{host}-post-tool-use"]
                payload = _post_tool_use_payload(fixture.project, "git push origin", agent_id="new-worker")
                owner = _post_tool_use_payload(
                    fixture.project, "git push origin", session_id=fixture.brief.owner_task_id
                )
                self.assertEqual((0, "", ""), _run_post_tool_use(payload, argv))
                self.assertIn("Pinboard unbound branch reminder", _run_post_tool_use(owner, argv)[1])

                with (
                    patch.object(hook_reminders, "datetime", wraps=datetime) as clock,
                    patch.object(
                        SQLiteWorkStore,
                        "read_branch_owners",
                        autospec=True,
                        side_effect=partial(bind_after_branch_read, fixture),
                    ),
                ):
                    clock.now.return_value = datetime.now(UTC)
                    self.assertEqual((0, "", ""), _run_post_tool_use(payload, argv))
                self.assertEqual((0, "", ""), _run_post_tool_use(payload, argv))
                sibling = _post_tool_use_payload(fixture.project, "git push origin", session_id="other-owner")
                self.assertIn("work-c-1 on main", _run_post_tool_use(sibling, argv)[1])
                subprocess.run(
                    ["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True
                )
                self.assertIn(f"work-a-1 on {fixture.brief.branch}", _run_post_tool_use(payload, argv)[1])

    def test_native_stop_checks_current_checkout_bytes_after_caller_fallback(self) -> None:
        eligible_branch_attempts = hook_reminders.eligible_branch_attempts

        def acquire_after_branch_selection(
            fixture: CheckpointFixture,
            tracked_file: Path,
            opened: hook_reminders.CheckoutStore,
            bindings: tuple[query_models.BranchOwnerFacts, ...],
            caller: TaskId | None,
            observed_at: datetime,
        ) -> Iterator[hook_reminders.OpenHookAttempt]:
            yield from eligible_branch_attempts(opened, bindings, caller, observed_at)
            self.native_attempt_acquire(fixture, "new-worker")
            tracked_file.write_text("changed after review\n", encoding="utf-8")

        for entry in (codex_hook.stop_main, claude_stop.stop_main):
            with self.subTest(host=entry.__module__):
                fixture = self.checkpoint_fixture(submitted=False)
                candidate = read_working_tree_candidate(fixture.project).identity
                lease = self.native_attempt_acquire(fixture, "submission-worker")
                action = self.native_actions(
                    fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease
                )
                submitted = self.transition_result(fixture, action, {"candidate": candidate})
                self.assertEqual("committed", submitted["status"], submitted)
                released = fixture.call_advertised_tool(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    {
                        "request": {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "attempt_id": fixture.brief.attempt_id,
                            "operation": "release",
                            "lease_id": lease["lease_id"],
                            "generation": lease["generation"],
                        }
                    },
                )
                self.assertEqual("released", released["authority_status"], released)
                self.record_commissioned_review(fixture, candidate, "independent-reviewer")
                owner = _direct_event(fixture.project, "The review passed.", session_id=fixture.brief.owner_task_id)
                self.assertIn("Pinboard continuing checkpoint ready", _run_stop(entry, owner)[1])
                event = owner | {"agent_id": "new-worker"}
                self.assertEqual((0, "", ""), _run_stop(entry, event))
                tracked_file = fixture.project / "tracked.txt"
                reviewed_bytes = tracked_file.read_bytes()

                with (
                    patch.object(stop_hook, "datetime", wraps=datetime) as clock,
                    patch.object(
                        hook_reminders,
                        "eligible_branch_attempts",
                        partial(acquire_after_branch_selection, fixture, tracked_file),
                    ),
                ):
                    clock.now.return_value = datetime.now(UTC)
                    code, stdout, stderr = _run_stop(entry, event)
                self.assertEqual((0, ""), (code, stderr))
                self.assertIn("no current ready candidate review", stdout)
                self.assertIn("no current ready candidate review", _run_stop(entry, event)[1])
                question = event | {"last_assistant_message": "Can you check this?"}
                self.assertEqual((0, "", ""), _run_stop(entry, question))
                tracked_file.write_bytes(reviewed_bytes)
                self.assertIn("Pinboard continuing checkpoint ready", _run_stop(entry, event)[1])


class NativeStopAdapterTest(unittest.TestCase):
    def test_claude_reads_current_reply_without_opening_a_transcript(self) -> None:
        reply = "The checks passed."
        event = _direct_event(Path("/managed"), reply)
        with patch.object(stop_hook, "evaluate_stop", return_value="Native stop reason") as evaluate:
            self.assertEqual(
                (0, '{"decision":"block","reason":"Native stop reason"}\n', ""),
                _run_stop(claude_stop.stop_main, event),
            )
            evaluate.assert_called_once_with(Path("/managed"), CONVERSATION, reply)

    def test_both_native_stops_fail_open_on_bad_events_and_unavailable_state(self) -> None:
        event = _direct_event(Path("/managed"), "The checks passed.")
        invalid_fields: tuple[JsonObject, ...] = (
            {"hook_event_name": "SessionStart"},
            {"stop_hook_active": "false"},
            {"last_assistant_message": None},
            {"last_assistant_message": "   "},
        )
        with patch.object(
            hook_reminders, "open_checkout_store", side_effect=OSError("Ledger unreadable.")
        ) as open_store:
            for entry in (codex_hook.stop_main, claude_stop.stop_main):
                with self.subTest(entry=entry.__module__):
                    open_store.reset_mock()
                    for changes in invalid_fields:
                        self.assertEqual((0, "", ""), _run_stop(entry, event | changes))
                    open_store.assert_not_called()
                    self.assertEqual((0, "", ""), _run_stop(entry, event))
                    open_store.assert_called_once_with(Path("/managed"))
