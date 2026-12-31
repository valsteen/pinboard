"""Current native transition receipts, view repair and bounded follow-up reads."""

import contextlib
import dataclasses
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from msgspec.structs import replace as replace_struct

from pinboard import stop_hook
from pinboard.adapters import lifecycle_operations
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import persistence
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import query_models, stored_state, work_brief_models, work_briefs
from pinboard.application.artifacts import NewArtifact, WorkBriefIdentity
from pinboard.application.mutation_models import CommittedEffect, StoredStateMutation
from pinboard.application.ports import WorkStore
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import AttemptId, HostId, TaskId, WorkItemId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes, write_revision
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import IsolationReason, call_advertised_tool, native_tools
from tests.support import HOLD_UNBLOCKER, SQLITE_NOW, JsonObject, JsonValue
from tests.test_item_integration import git
from tests.test_merge_delta_and_refresh_base import _advance_target_and_merge
from tests.test_pause_decisions import pause_payload
from tests.work_brief_support import work_c_brief


class NativeLifecycleEffectsTest(CheckpointPackageSupport):
    def accept_execution_brief(
        self,
        fixture: CheckpointFixture,
        brief: work_brief_models.WorkBrief,
        *,
        legacy: bool,
    ) -> int:
        if legacy:
            payload = msgspec.to_builtins(brief)
            assert isinstance(payload, dict)
            payload["non_goals"] = payload.pop("exclusions")
            del payload["edit_boundaries"]
            payload["schema"] = "pinboard-work-brief/v2"
            checkpoint = payload["checkpoint"]
            assert isinstance(checkpoint, dict)
            disposition = checkpoint.pop("disposition")
            assert isinstance(disposition, dict)
            payload["remaining_work"] = disposition["remaining_work"]
            del payload["checkout_selection"]
            del payload["obligation_correspondence"]
            content = msgspec.json.encode(payload, order="sorted") + b"\n"
        else:
            content = work_briefs.canonical_work_brief_bytes(brief)
        published = write_revision(
            resolve_durable_roots(fixture.project),
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                brief.attempt_id,
                brief.artifact_revision,
                ".json",
                content,
            ),
        )
        accepted = fixture.store.accept_artifact_reference(published, SQLITE_NOW, ownership=None)
        if isinstance(accepted, DecisionFailure):
            self.fail(str(accepted))
        return int(accepted.reference.artifact_ref_id)

    def test_activation_rebind_and_revised_resume_reject_legacy_and_checkout_mismatch_unchanged(self) -> None:
        for invalidity in ("legacy", "checkout-mismatch"):
            with self.subTest(route="activate", invalidity=invalidity):
                fixture = self.active_fixture()
                prepared = fixture.call_native_tool(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    {
                        "request": {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "operation": "start",
                            "item_id": "work-c",
                            "task_id": "preparer",
                            "host_id": "local",
                            "ttl_seconds": 300,
                        }
                    },
                )
                branch = subprocess.run(
                    ["git", "branch", "--show-current"],
                    cwd=fixture.project,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                base = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=fixture.project,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                definition_revision = prepared["definition_revision"]
                definition_digest = prepared["definition_digest"]
                assert isinstance(definition_revision, int)
                assert isinstance(definition_digest, str)
                brief = replace_struct(
                    work_c_brief(),
                    artifact_revision=2,
                    branch=branch,
                    base_revision=base,
                    owner_task_id="preparer",
                    accepted_scope=work_brief_models.AcceptedScope(definition_revision, definition_digest),
                    checkout_selection=work_models.CheckoutSelection.ISOLATED,
                )
                reference_id = self.accept_execution_brief(fixture, brief, legacy=invalidity == "legacy")
                action = self.native_actions(
                    fixture,
                    "activate",
                    "work-c",
                    role="preparer",
                    lease=self.json_object(prepared),
                )
                before = fixture.store.validated_snapshot()
                result = fixture.call_native_tool(
                    mcp_server.TRANSITION_TOOL,
                    {
                        "request": {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "role": "preparer",
                            "receipt": {
                                "action_id": action["action_id"],
                                "subject_revision": action["subject_revision"],
                            },
                            "payload": {"brief_artifact_ref_id": reference_id},
                            "lease_id": action["lease_id"],
                            "generation": action["generation"],
                        }
                    },
                )
                self.assertEqual("TRANSITION_INPUT_INVALID", result["code"], result)
                self.assertFalse(result["state_changed"])
                self.assertEqual(before, fixture.store.validated_snapshot())

            for route in ("rebind", "resume"):
                with self.subTest(route=route, invalidity=invalidity):
                    fixture = self.active_fixture()
                    brief = replace_struct(
                        fixture.brief,
                        artifact_revision=2,
                        checkout_selection=work_models.CheckoutSelection.ISOLATED,
                    )
                    reference_id = self.accept_execution_brief(fixture, brief, legacy=invalidity == "legacy")
                    payload: JsonObject
                    if route == "rebind":
                        action = self.project_action(fixture, "rebind-attempt:work-a-1")
                        payload = {
                            "branch": brief.branch,
                            "base_revision": brief.base_revision,
                            "brief_artifact_ref_id": reference_id,
                        }
                    else:
                        closed, stdout, stderr = self.run_cli(
                            *fixture.common,
                            "close",
                            "work-c",
                            "--outcome",
                            "done",
                            "--reason",
                            "Exercise revised-brief resume.",
                            "--task-id",
                            "review-owner",
                            "--host-id",
                            "local",
                        )
                        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
                        pause = self.project_action(fixture, "pause:work-a-1")
                        self.assertEqual(
                            "committed",
                            self.transition_result(
                                fixture,
                                pause,
                                {"reason": "Exercise revised-brief resume.", "unblocker": HOLD_UNBLOCKER},
                            )["status"],
                        )
                        actions = self.actions_result(fixture, {"role": "project"})
                        candidates = actions["actions"]
                        assert isinstance(candidates, list)
                        action = next(
                            self.json_object(value)
                            for value in candidates
                            if isinstance(value, dict) and self.json_object(value["action_id"])["kind"] == "resume"
                        )
                        payload = {"brief_artifact_ref_id": reference_id}
                    before = fixture.store.validated_snapshot()
                    result = self.transition_result(fixture, action, payload)
                    self.assertEqual("TRANSITION_INPUT_INVALID", result["code"], result)
                    self.assertFalse(result["state_changed"])
                    self.assertEqual(before, fixture.store.validated_snapshot())

    def test_retained_human_close_rejects_active_and_review_then_commits_exact_actor_with_warning(self) -> None:
        for fixture in (self.checkpoint_fixture(), self.active_fixture()):
            with self.subTest(state=fixture.store.validated_snapshot().lifecycle.work_items[0].state):
                before = fixture.store.validated_snapshot()
                arguments = (
                    *fixture.common,
                    "close",
                    "work-a",
                    "--outcome",
                    "done",
                    "--reason",
                    "Human decision.",
                    "--task-id",
                    "human-owner",
                    "--host-id",
                    "human-host",
                    "--json",
                )
                rejected, stdout, stderr = self.run_cli(*arguments)
                self.assertEqual(11, rejected, f"{stdout}\\n{stderr}")
                failure = self.json_object(msgspec.json.decode(stdout))
                self.assertEqual("ACTION_NOT_AVAILABLE", failure["code"])
                self.assertFalse(failure["state_changed"])
                self.assertEqual([], failure["changed_surfaces"])
                self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        fixture = self.active_fixture()
        before = fixture.store.validated_snapshot()
        with patch(
            "pinboard.adapters.files.views.atomic_replace",
            side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "controlled human-close view failure"),
        ):
            closed, stdout, stderr = self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "Human decision.",
                "--task-id",
                "human-owner",
                "--host-id",
                "human-host",
                "--json",
            )
        self.assertEqual(0, closed, f"{stdout}\\n{stderr}")
        result = self.json_object(msgspec.json.decode(stdout))
        committed = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, committed.lifecycle.project.revision)
        self.assertEqual(str(committed.lifecycle.project.revision), result["revision"])
        self.assertIn("SQLite transition succeeded", stderr)
        self.assertIn("controlled human-close view failure", stderr)
        receipt = next(
            value
            for value in reversed(committed.transition_receipts)
            if value.action_kind == decision_models.ActionKind.CLOSE
        )
        self.assertEqual((TaskId("human-owner"), HostId("human-host")), (receipt.actor_task_id, receipt.actor_host_id))
        outcome = self.json_object(msgspec.json.decode(receipt.outcome_payload))
        self.assertEqual(("done", "Human decision."), (outcome["outcome"], outcome["evidence"]))
        repaired, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, repaired, f"{stdout}\\n{stderr}")
        self.assertEqual(committed, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_paused_attempt_close_returns_review_recovery_without_an_escape_action(self) -> None:
        fixture = self.active_fixture()
        pause = self.project_action(fixture, "pause:work-a-1")
        paused = self.transition_result(
            fixture, pause, {"reason": "Preserve the accepted attempt.", "unblocker": HOLD_UNBLOCKER}
        )
        self.assertEqual("committed", paused["status"])

        rejected, stdout, stderr = self.run_cli(
            *fixture.common,
            "close",
            "work-a",
            "--outcome",
            "done",
            "--reason",
            "Bypass review.",
            "--task-id",
            "human-owner",
            "--host-id",
            "human-host",
            "--json",
        )

        self.assertEqual(11, rejected, f"{stdout}\n{stderr}")
        failure = self.json_object(msgspec.json.decode(stdout))
        self.assertEqual("ACTION_NOT_AVAILABLE", failure["code"])
        actions = {self.json_object(value)["action_id"] for value in self.json_array(failure["next_actions"])}
        self.assertIn("rebind-attempt:work-a-1", actions)
        self.assertIn("revise-item:work-a", actions)
        self.assertNotIn("close:work-a", actions)

    def assert_pause_reason(self, fixture: CheckpointFixture, expected: str | None) -> None:
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        status = fixture.call_advertised_tool(
            mcp_server.ITEM_STATUS_TOOL, {"request": {**roots, "operation": "item", "item_id": "work-a"}}
        )
        (status_attempt,) = self.json_array(status["attempts"])
        self.assertEqual(expected, self.json_object(status_attempt)["pause_reason"])
        inspected = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL, {**roots, "attempt_id": "work-a-1", "reconciliation": None}
        )
        self.assertEqual("ok", inspected["status"], inspected)
        continuation = self.json_object(inspected["continuation"])
        if continuation["state"] == "paused":
            self.assertEqual(expected, continuation["pause_reason"])
        else:
            self.assertIsNone(expected)
            self.assertNotIn("pause_reason", continuation)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").read_item_status(WorkItemId("work-a"))
        assert fresh is not None
        self.assertEqual((expected,), tuple(attempt.pause_reason for attempt in fresh.attempts))
        view = (fixture.work / "views" / "items" / "work-a.md").read_text(encoding="utf-8")
        view_lines = [line for line in view.splitlines() if line.startswith("- Pause reason:")]
        self.assertEqual([] if expected is None else [f"- Pause reason: {expected}"], view_lines)
        validated, stdout, stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(0, validated, f"{stdout}\n{stderr}")

    def test_pause_reason_stays_readable_through_paused_rebind_and_reload_until_resume(self) -> None:
        fixture = self.active_fixture()
        closed, stdout, stderr = self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "The prerequisite is satisfied.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
        before = next(
            value for value in fixture.store.validated_snapshot().lifecycle.work_items if str(value.item_id) == "work-a"
        )
        reason = "Needs the maintainer to choose rejecting or replacing invalid input."

        pause = self.project_action(fixture, "pause:work-a-1")
        self.assertEqual(
            "committed",
            self.transition_result(fixture, pause, {"reason": reason, "unblocker": HOLD_UNBLOCKER})["status"],
        )
        self.assert_pause_reason(fixture, reason)

        brief = replace_struct(fixture.brief, artifact_revision=2)
        published = fixture.call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(brief))),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebind = self.project_action(fixture, "rebind-attempt:work-a-1")
        rebound = self.transition_result(
            fixture,
            rebind,
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        latest = reloaded.transition_receipts[-1]
        self.assertEqual(decision_models.ActionKind.REBIND_ATTEMPT, latest.action_kind)
        self.assertEqual(reason, msgspec.json.decode(bytes(latest.outcome_payload))["evidence"])
        self.assert_pause_reason(fixture, reason)

        resume = self.project_action(fixture, "resume:work-a")
        self.assertEqual("committed", self.transition_result(fixture, resume, {})["status"])
        self.assert_pause_reason(fixture, None)
        after = next(
            value
            for value in SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().lifecycle.work_items
            if str(value.item_id) == "work-a"
        )
        self.assertEqual((before.next_action, before.notes), (after.next_action, after.notes))

    def test_read_only_protected_reviews_recover_by_return_and_rebind_without_changing_old_bytes(self) -> None:
        for schema in ("pinboard-work-brief/v4", "pinboard-work-brief/v5"):
            with self.subTest(schema=schema):
                self.assert_recovery_from_read_only_brief(schema)

    def assert_recovery_from_read_only_brief(self, schema: str) -> None:
        fixture = self._predecessor_review_fixture(schema, checkout_selection=work_models.CheckoutSelection.MAIN)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}

        def inspect() -> JsonObject:
            return fixture.call_advertised_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL, roots | {"attempt_id": "work-a-1", "reconciliation": None}
            )

        first = inspect()
        self.assertEqual("ok", first["status"], first)
        old = self.json_object(first["accepted_brief"])
        evidence = read_artifact_bytes(fixture.work, str(old["selector"]))
        self.assertEqual(evidence, self._predecessor_brief_bytes(fixture.brief, schema))
        path = fixture.project / "predecessor-brief.json"
        path.write_bytes(evidence)
        before = fixture.store.validated_snapshot()
        for tool, arguments in (
            (mcp_server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.json.decode(evidence)}),
            (mcp_server.BRIEF_PUBLISH_FILE_TOOL, roots | {"brief_path": str(path), "brief_sha256": old["sha256"]}),
        ):
            rejected = fixture.call_native_tool(tool, arguments)
            self.assertEqual("rejected", rejected["status"], rejected)
            self.assertIn("pinboard-work-brief/v6", str(rejected["message"]))
        withheld = self.actions_result(
            fixture, {"role": "project", "action_id": {"kind": "refresh-base", "subject": "work-a-1"}}
        )
        self.assertEqual("rejected", withheld["status"], withheld)
        self.assertEqual("ACTION_NOT_AVAILABLE", withheld["code"], withheld)
        self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertIn("return-for-correction", str(self.json_object(first["continuation"])["next_operation"]))
        status = fixture.call_advertised_tool(
            mcp_server.BRIEF_REVIEW_TOOL,
            {"request": roots | {"operation": "status", "brief_artifact_ref_id": old["artifact_ref_id"]}},
        )
        self.assertEqual(old["sha256"], status["accepted_brief_sha256"], status)
        refused = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("rejected", refused["status"], refused)
        self.assertFalse(refused["state_changed"])
        self.assertIn(schema, str(refused["message"]))
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Rebuild scope references."},
        )
        self.assertEqual("committed", returned["status"], returned)
        self.assertIn("rebind", str(self.json_object(inspect()["continuation"])["next_operation"]))
        current = replace_struct(fixture.brief, artifact_revision=2)
        published = fixture.call_advertised_tool(
            mcp_server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(current)}
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": current.branch,
                "base_revision": current.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertEqual(reference["artifact_ref_id"], self.json_object(inspect()["accepted_brief"])["artifact_ref_id"])
        self.assertEqual(evidence, read_artifact_bytes(fixture.work, str(old["selector"])))
        SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()

    def test_predecessor_pause_resolves_into_protected_review(self) -> None:
        for brief_version, pause_version, explicit_reference, stale in (
            ("pinboard-work-brief/v4", "v2", False, False),
            ("pinboard-work-brief/v4", "v3", True, True),
            ("pinboard-work-brief/v5", "v2", True, False),
            ("pinboard-work-brief/v5", "v3", False, True),
        ):
            with self.subTest(brief=brief_version, pause=pause_version, explicit=explicit_reference, stale=stale):
                self._assert_predecessor_review_resume(brief_version, pause_version, explicit_reference, stale)

    def _predecessor_brief_bytes(self, brief: work_brief_models.WorkBrief, schema: str) -> bytes:
        raw = self.json_object(msgspec.to_builtins(brief))
        raw["schema"] = schema
        if schema == "pinboard-work-brief/v4":
            del raw["edit_boundaries"], raw["exclusions"]
            raw["non_goals"] = ["Old note"]
        return msgspec.json.encode(raw, order="sorted") + b"\n"

    def _predecessor_review_fixture(
        self, schema: str, *, checkout_selection: work_models.CheckoutSelection
    ) -> CheckpointFixture:
        with patch(
            "tests.checkpoint_support.canonical_work_brief_bytes",
            side_effect=partial(self._predecessor_brief_bytes, schema=schema),
        ):
            return self.checkpoint_fixture(
                review_condition="missing", candidate_form="current-head", checkout_selection=checkout_selection
            )

    def _predecessor_resume_fixture(self, brief_version: str) -> CheckpointFixture:
        fixture = dataclasses.replace(
            self._predecessor_review_fixture(brief_version, checkout_selection=work_models.CheckoutSelection.ISOLATED),
            call_native_tool=call_advertised_tool,
        )
        self.run_json_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        return fixture

    def test_unprotected_predecessor_holds_direct_resume_to_current_brief(self) -> None:
        for brief_version in ("pinboard-work-brief/v4", "pinboard-work-brief/v5"):
            for hold in ("blocked", "plain", "v2", "v3"):
                with self.subTest(brief=brief_version, hold=hold):
                    self._assert_unprotected_predecessor_resume(brief_version, hold, rebind_first=False)

    def test_unprotected_predecessor_can_rebind_moved_base_while_paused(self) -> None:
        self._assert_unprotected_predecessor_resume("pinboard-work-brief/v5", "v3", rebind_first=True)

    def _assert_unprotected_predecessor_resume(self, brief_version: str, hold: str, *, rebind_first: bool) -> None:
        fixture = self._predecessor_resume_fixture(brief_version)
        attempt = AttemptId(fixture.brief.attempt_id)
        inspect_arguments: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": attempt,
            "reconciliation": None,
        }
        initial = fixture.call_advertised_tool(mcp_server.ATTEMPT_INSPECT_TOOL, inspect_arguments)
        original = self.json_object(initial["accepted_brief"])
        original_selector = str(original["selector"])
        original_bytes = read_artifact_bytes(fixture.work, original_selector)
        self.assertEqual(self._predecessor_brief_bytes(fixture.brief, brief_version), original_bytes)
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt}"),
            {"reason": "Restore implementation with a current-format brief."},
        )
        self.assertEqual("committed", returned["status"], returned)
        answers = self._hold_unprotected_predecessor(fixture, hold)

        moved_base, _ = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated-target.txt",
            target_content="Task-independent change.\n",
        )
        git(fixture.work.parent, "branch", "main", moved_base)
        self.assertNotEqual(fixture.brief.base_revision, moved_base)
        moved_fixture = dataclasses.replace(fixture, brief=replace_struct(fixture.brief, base_revision=moved_base))
        moved_reference = self._publish_replacement_brief(moved_fixture, 2)
        current = self._publish_replacement_brief(fixture, 3)

        self._assert_predecessor_hold_guidance(fixture, hold, inspect_arguments)
        resume_payload = answers | {"brief_artifact_ref_id": current}
        expected_base = fixture.brief.base_revision
        if rebind_first:
            rebound = self.transition_result(
                fixture,
                self.project_action(fixture, f"rebind-attempt:{attempt}"),
                {"branch": fixture.brief.branch, "base_revision": moved_base, "brief_artifact_ref_id": moved_reference},
            )
            self.assertEqual("committed", rebound["status"], rebound)
            readback = SQLiteWorkStore(fixture.work / "state.sqlite3").read_attempt_context(attempt)
            assert isinstance(readback, query_models.NonterminalAttemptContextFacts)
            assert readback.decision_batch is not None
            self.assertEqual(work_models.AttemptState.PAUSED, readback.state)
            self.assertIsNone(readback.decision_batch.resolution)
            current, expected_base = moved_reference, moved_base
            resume_payload = answers | {"brief_artifact_ref_id": None}
        else:
            self._assert_predecessor_resume_refusals(fixture, answers, original["artifact_ref_id"], moved_reference)

        resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), resume_payload)
        self.assertEqual("committed", resumed["status"], resumed)
        self.project_action(fixture, f"rebind-attempt:{attempt}")
        reopened = SQLiteWorkStore(fixture.work / "state.sqlite3")
        readback = reopened.read_attempt_context(attempt)
        assert isinstance(readback, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(
            (work_models.AttemptState.ACTIVE, current, expected_base, None),
            (readback.state, readback.brief_artifact_ref_id, readback.base_revision, readback.candidate_revision),
        )
        if answers:
            assert readback.decision_batch is not None and readback.decision_batch.resolution is not None
            self.assertEqual(resumed["history_id"], readback.decision_batch.resolution.resume_history_id)
        else:
            self.assertIsNone(readback.decision_batch)
        reopened.validated_snapshot()
        self.assertEqual(original_bytes, read_artifact_bytes(fixture.work, original_selector))

    def _assert_predecessor_hold_guidance(
        self, fixture: CheckpointFixture, hold: str, inspect_arguments: JsonObject
    ) -> None:
        inspected = fixture.call_advertised_tool(mcp_server.ATTEMPT_INSPECT_TOOL, inspect_arguments)
        continuation = self.json_object(inspected["continuation"])
        next_operation = self.json_object(continuation["next_operation"])
        self.assertEqual("blocked" if hold == "blocked" else "paused", continuation["state"])
        self.assertEqual("resume", self.json_object(next_operation["action"])["action_kind"])
        condition = str(next_operation["condition"])
        self.assertIn("pinboard-work-brief/v6", condition)
        self.assertIn("send its brief_artifact_ref_id", condition)
        self.assertIn(fixture.brief.base_revision, condition)
        self.assertNotIn("brief_artifact_ref_id: null", condition)
        self.assertNotIn("Omit the brief reference", condition)
        rebind = self.actions_result(
            fixture, {"role": "project", "action_id": {"kind": "rebind-attempt", "subject": fixture.brief.attempt_id}}
        )
        if hold == "blocked":
            self.assertEqual("ACTION_NOT_AVAILABLE", rebind["code"])
            self.assertIn("after resuming into active", condition)
            self.assertNotIn("while paused", condition)
        else:
            self.assertEqual("ok", rebind["status"], rebind)
            self.assertIn("while paused or after resume", condition)

    def _assert_predecessor_resume_refusals(
        self, fixture: CheckpointFixture, answers: JsonObject, old_reference: JsonValue, wrong_base: int
    ) -> None:
        before = fixture.store.validated_snapshot()
        resume = self.project_action(fixture, "resume:work-a")
        old_payload = answers | {"brief_artifact_ref_id": None} if answers else answers
        for invalid in (old_payload, answers | {"brief_artifact_ref_id": old_reference}):
            refused = self.transition_result(fixture, resume, invalid)
            self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
            self.assertIn("are read-only", str(refused["message"]))
            self.assertEqual(before, fixture.store.validated_snapshot())
        refused = self.transition_result(fixture, resume, answers | {"brief_artifact_ref_id": wrong_base})
        self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
        self.assertIn("base_revision", str(refused["mismatches"]))
        self.assertEqual(before, fixture.store.validated_snapshot())

    def _hold_unprotected_predecessor(self, fixture: CheckpointFixture, hold: str) -> JsonObject:
        attempt = fixture.brief.attempt_id
        payload: JsonObject
        answers: JsonObject = {}
        match hold:
            case "blocked":
                action = self.project_action(fixture, f"block:{attempt}")
                payload = {"unblocker": HOLD_UNBLOCKER}
            case "plain":
                action = self.project_action(fixture, f"pause:{attempt}")
                payload = {"reason": "Wait for the operator.", "unblocker": HOLD_UNBLOCKER}
            case "v2" | "v3":
                action = self.project_action(fixture, f"pause:{attempt}")
                payload = pause_payload()
                payload["schema"] = f"pinboard-pause-decisions/{hold}"
                if hold == "v3":
                    decision = self.json_object(self.json_array(payload["decisions"])[0])
                    decision["stop_kind"] = "review-loop-circuit-breaker"
                answers = {
                    "schema": "pinboard-resolve-pause-decisions/v1",
                    "resolutions": [
                        {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                        {"kind": "answer", "decision_id": "queue-placement", "human_decision": "Back."},
                    ],
                }
            case _:
                self.fail(f"Unexpected hold {hold}")
        held = self.transition_result(fixture, action, payload)
        self.assertEqual("committed", held["status"], held)
        return answers

    def _assert_predecessor_review_resume(
        self, brief_version: str, pause_version: str, explicit_reference: bool, stale: bool
    ) -> None:
        fixture = self._predecessor_resume_fixture(brief_version)
        target_checkout = fixture.work.parent
        git(target_checkout, "switch", "-c", "main", fixture.brief.base_revision)
        database_path = fixture.work / "state.sqlite3"
        attempt = AttemptId("work-a-1")

        def inspect() -> JsonObject:
            return fixture.call_advertised_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": attempt,
                    "reconciliation": None,
                },
            )

        original = self.json_object(inspect()["accepted_brief"])
        original_selector = str(original["selector"])
        original_bytes = read_artifact_bytes(fixture.work, original_selector)
        replacement = self._publish_replacement_brief(fixture, 2)
        payload = pause_payload()
        payload["schema"] = f"pinboard-pause-decisions/{pause_version}"
        if pause_version == "v3":
            self.json_object(self.json_array(payload["decisions"])[0])["stop_kind"] = "review-loop-circuit-breaker"
        paused = self.transition_result(fixture, self.project_action(fixture, f"pause:{attempt}"), payload)
        self.assertEqual("committed", paused["status"], paused)
        held = self.json_object(inspect()["continuation"])
        self.assertEqual("resume", self.json_object(self.json_object(held["next_operation"])["action"])["action_kind"])
        self.assertIsNone(stop_hook.evaluate_stop(fixture.project, None, "Current candidate is held."))
        answers: JsonObject = {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": original["artifact_ref_id"] if explicit_reference else None,
            "resolutions": [
                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                {"kind": "answer", "decision_id": "queue-placement", "human_decision": "Back."},
            ],
        }
        before = fixture.store.validated_snapshot()
        held_candidate = next(value for value in before.lifecycle.attempts if value.attempt_id == attempt)
        resume_action = self.project_action(fixture, "resume:work-a")
        for invalid in (
            answers | {"brief_artifact_ref_id": replacement},
            answers | {"resolutions": self.json_array(answers["resolutions"])[:1]},
        ):
            refused = self.transition_result(fixture, resume_action, invalid)
            self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
            self.assertEqual(before, fixture.store.validated_snapshot())
        if stale:
            self._revise_item(fixture, objective="Approved intent changed while the predecessor review waited.")
        resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), answers)
        self.assertEqual("committed", resumed["status"], resumed)
        reopened = SQLiteWorkStore(database_path)
        restored = reopened.read_attempt_context(attempt)
        assert isinstance(restored, query_models.NonterminalAttemptContextFacts) and restored.decision_batch is not None
        self.assertIsNotNone(restored.decision_batch.resolution)
        after = reopened.validated_snapshot()
        self._assert_preserved_submission(after, held_candidate)
        pause_receipt = next(
            receipt for receipt in before.transition_receipts if receipt.history_id == paused["history_id"]
        )
        self.assertEqual(payload["schema"], pause_receipt.input_schema)
        self.assertIn(pause_receipt, after.transition_receipts)
        self.assertEqual("pinboard-same-brief-resume/v1", after.transition_receipts[-1].input_schema)
        git(target_checkout, "merge", "--ff-only", fixture.candidate_revision)
        self.assertEqual(fixture.candidate_revision, git(target_checkout, "rev-parse", "HEAD"))
        current = inspect()
        self._assert_restored_brief_projection(original, self.json_object(current["accepted_brief"]), original_bytes)
        operation = self.json_object(self.json_object(current["continuation"])["next_operation"])
        expected = "rebind-attempt" if stale else "return-for-correction"
        self.assertEqual(expected, self.json_object(operation["action"])["action_kind"])
        self._assert_restored_review_upgrade(fixture, stale, replacement)
        self.assertEqual(original_bytes, read_artifact_bytes(fixture.work, original_selector))

    def _assert_restored_brief_projection(self, original: JsonObject, restored: JsonObject, content: bytes) -> None:
        self.assertEqual(original, restored | {"path": original["path"]})
        self.assertIsNone(original["path"])
        projection = restored["path"]
        assert isinstance(projection, str)
        self.assertEqual(content, Path(projection).read_bytes())

    def _assert_preserved_submission(
        self, after: stored_state.StoredWorkState, held: stored_state.StoredAttempt
    ) -> None:
        restored = next(value for value in after.lifecycle.attempts if value.attempt_id == held.attempt_id)
        self.assertEqual(work_models.AttemptState.REVIEW, restored.state)
        self.assertEqual(
            (held.candidate_revision, held.candidate_recorded_at),
            (restored.candidate_revision, restored.candidate_recorded_at),
        )

    def _assert_restored_review_upgrade(self, fixture: CheckpointFixture, stale: bool, replacement: int) -> None:
        owner = TaskId(fixture.brief.owner_task_id)
        expected = "stale-definition rebind-attempt" if stale else "return a protected candidate for correction"
        for checkout in (fixture.project, fixture.work.parent):
            with self.subTest(checkout=checkout):
                reminder = stop_hook.evaluate_stop(checkout, owner, "The review candidate is available.")
                self.assertIn(expected, reminder or "")
                self.assertIsNone(stop_hook.evaluate_stop(checkout, TaskId("unrelated"), "Candidate available."))
        self.assertIsNone(stop_hook.evaluate_stop(fixture.project, None, "Which option should we use?"))
        attempt = fixture.brief.attempt_id
        if stale:
            replacement = self._publish_replacement_brief(fixture, 3)
        else:
            before = fixture.store.validated_snapshot()
            review = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
            self.assertEqual("rejected", review["status"], review)
            self.assertIn("are read-only", str(review["message"]))
            self.assertEqual(before, fixture.store.validated_snapshot())
            returned = self.transition_result(
                fixture,
                self.project_action(fixture, f"return-for-correction:{attempt}"),
                {"reason": "Bind the current brief before fresh review."},
            )
            self.assertEqual("committed", returned["status"], returned)
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, f"rebind-attempt:{attempt}"),
            {
                "branch": fixture.brief.branch,
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": replacement,
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").read_attempt_context(AttemptId(attempt))
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(
            ("active", None, replacement),
            (reloaded.state.value, reloaded.candidate_revision, reloaded.brief_artifact_ref_id),
        )

    def test_active_rebind_carries_no_pause_reason(self) -> None:
        fixture = self.active_fixture()
        brief = replace_struct(fixture.brief, artifact_revision=2)
        published = fixture.call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(brief))),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebind = self.project_action(fixture, "rebind-attempt:work-a-1")
        rebound = self.transition_result(
            fixture,
            rebind,
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        latest = reloaded.transition_receipts[-1]
        self.assertEqual(decision_models.ActionKind.REBIND_ATTEMPT, latest.action_kind)
        self.assertIsNone(msgspec.json.decode(bytes(latest.outcome_payload)).get("evidence"))
        self.assert_pause_reason(fixture, None)

    def test_active_checkpoint_presents_remaining_work_without_a_pause_reason(self) -> None:
        fixture = self.accepted_package_fixture()
        attempt = next(
            value
            for value in fixture.store.validated_snapshot().lifecycle.attempts
            if str(value.attempt_id) == "work-a-1"
        )
        self.assertEqual(work_models.AttemptState.ACTIVE, attempt.state)
        self.assert_pause_reason(fixture, None)

    def test_retained_human_close_rejects_selected_subject_change_under_shared_lock(self) -> None:
        fixture = self.active_fixture()
        competing = self.project_action(fixture, "block-item:work-c")
        before = fixture.store.validated_snapshot()
        commit = lifecycle_operations.service.decide_and_commit_transition
        interleaved = False

        def commit_after_subject_change(
            store: WorkStore,
            command: decision_models.NonCheckpointTransitionCommand,
            decided_at: datetime,
            *,
            read_authorization_time: Callable[[], datetime],
            actor_task_id: TaskId | None,
            actor_host_id: HostId | None,
            transition_brief_identity: WorkBriefIdentity | None = None,
        ) -> DecisionResult[CommittedEffect, DecisionFailureCode]:
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                result = self.transition_result(
                    fixture,
                    competing,
                    {"unblocker": {"kind": "outside-condition", "condition": "Resume after human review."}},
                )
                self.assertEqual("committed", result["status"])
            return commit(
                store,
                command,
                decided_at,
                read_authorization_time=read_authorization_time,
                actor_task_id=actor_task_id,
                actor_host_id=actor_host_id,
                transition_brief_identity=transition_brief_identity,
            )

        with patch(
            "pinboard.adapters.lifecycle_operations.service.decide_and_commit_transition",
            side_effect=commit_after_subject_change,
        ):
            rejected, stdout, stderr = self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "Human decision.",
                "--task-id",
                "human-owner",
                "--host-id",
                "human-host",
                "--json",
            )
        self.assertEqual(11, rejected, f"{stdout}\\n{stderr}")
        failure = self.json_object(msgspec.json.decode(stdout))
        self.assertFalse(failure["state_changed"])
        self.assertEqual([], failure["changed_surfaces"])
        self.assertEqual("ACTION_NOT_AVAILABLE", failure["code"])
        self.assertEqual("do-not-retry", failure["retry"])
        current = self.project_action(fixture, "close:work-c")
        recovery = next(
            self.json_object(value)
            for value in self.json_array(failure["next_actions"])
            if self.json_object(value).get("action_id") == "close:work-c"
        )
        self.assertEqual(current["subject_revision"], recovery["subject_revision"])
        self.assertEqual("project", recovery["role"])
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, reloaded.lifecycle.project.revision)
        item = next(value for value in reloaded.lifecycle.work_items if str(value.item_id) == "work-c")
        self.assertEqual("blocked", item.state.value)
        self.assertFalse(
            any(
                value.action_kind == decision_models.ActionKind.CLOSE
                for value in reloaded.transition_receipts[len(before.transition_receipts) :]
            )
        )

    def test_revised_brief_resume_reloads_exact_scope_and_reference_atomically(self) -> None:
        fixture = self.active_fixture()
        closed, stdout, stderr = self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "The accepted prerequisite is satisfied.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
        pause = self.project_action(fixture, "pause:work-a-1")
        self.assertEqual(
            "committed",
            self.transition_result(fixture, pause, {"reason": "Accept revised scope.", "unblocker": HOLD_UNBLOCKER})[
                "status"
            ],
        )
        current = fixture.call_native_tool(
            mcp_server.ITEM_DEFINITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "current",
                    "item_id": "work-a",
                }
            },
        )
        definition = self.json_object(current["definition"])
        revise = self.project_action(fixture, "revise-item:work-a")
        revised = self.transition_result(
            fixture,
            revise,
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current["definition_revision"],
                "expected_digest": current["definition_digest"],
                "source_task": "review-owner",
                "reason": "Clarify the supported current outcome.",
                "definition": {**definition, "objective": "Reload the new accepted scope and exact brief together."},
            },
        )
        self.assertEqual("committed", revised["status"])
        revision = next(
            value
            for value in reversed(fixture.store.validated_snapshot().lifecycle.definition_revisions)
            if str(value.item_id) == "work-a"
        )
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authorization = work_brief_models.AcceptedScopeAuthorization("work-a", revision.revision)
        brief = replace_struct(
            fixture.brief,
            artifact_revision=2,
            accepted_scope=work_brief_models.AcceptedScope(revision.revision, revision.digest),
            checkpoint=replace_struct(
                checkpoint,
                contracts=tuple(
                    replace_struct(contract, authorization_basis=authorization) for contract in checkpoint.contracts
                ),
                verification=tuple(
                    replace_struct(obligation, authorization_basis=authorization)
                    for obligation in checkpoint.verification
                ),
            ),
        )
        payload = self.json_object(msgspec.json.decode(msgspec.json.encode(brief)))
        published = fixture.call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "brief": payload},
        )
        self.assertEqual("committed", published["status"])
        reference = self.json_object(published["reference"])
        before = fixture.store.validated_snapshot()
        resume = self.project_action(fixture, "resume:work-a")
        result = self.transition_result(fixture, resume, {"brief_artifact_ref_id": reference["artifact_ref_id"]})
        self.assertEqual("committed", result["status"])
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        attempt = next(value for value in reloaded.lifecycle.attempts if str(value.attempt_id) == "work-a-1")
        self.assertEqual(
            (work_models.AttemptState.ACTIVE, reference["artifact_ref_id"], revision.revision, revision.digest),
            (
                attempt.state,
                int(attempt.brief_artifact_ref_id),
                attempt.accepted_scope_revision,
                attempt.accepted_scope_digest,
            ),
        )
        self.assertEqual(before.lifecycle.project.revision + 1, reloaded.lifecycle.project.revision)
        self.assertEqual(before.lifecycle.definition_revisions, reloaded.lifecycle.definition_revisions)

    def test_successive_native_replacement_proposals_reload_live_and_terminal_relation_revisions(self) -> None:
        for target in ("work-c", "work-b"):
            with self.subTest(target=target):
                fixture = self.active_fixture()
                before = fixture.store.validated_snapshot()
                for expected_revision in (1, 2):
                    proposal_id = f"replacement-{expected_revision}"
                    result = fixture.call_native_tool(
                        mcp_server.PROPOSAL_CREATE_TOOL,
                        {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "actor_task_id": "review-owner",
                            "actor_host_id": "local",
                            "proposal": {
                                "schema": "pinboard-proposal/v6",
                                "position": None,
                                "checkpoints": [],
                                "route_facts": {
                                    "size_class": "small",
                                    "architecture_impact": "none",
                                    "external_effects": "none",
                                    "declares_checkpoints": False,
                                },
                                "proposal_id": proposal_id,
                                "created_at": "2026-08-25T12:00:00+00:00",
                                "source_task_id": "review-owner",
                                "user_label": "Replace one known item",
                                "trigger": "A supported replacement exists.",
                                "evidence": ["source:current-contract"],
                                "why_it_matters": "Relation identity must advance.",
                                "relation": {
                                    "kind": "planned-replacement",
                                    "item": target,
                                    "replacement_cost": "The retained result would be replaced.",
                                },
                                "membership_intent": {"kind": "no-initiatives"},
                                "related_disposition": {
                                    "kind": "related",
                                    "item_id": target,
                                    "active_memberships": [],
                                    "active_off_roadmap": False,
                                },
                                "effect": "Record the exact proposed replacement.",
                                "unlock": "Review its disposition.",
                                "urgency_evidence": "The accepted consumer requires an exact relation revision.",
                                "freshness_assumptions": ["The affected item remains known."],
                                "checkout_policy": "coordinator-selected",
                                "obligations": [
                                    {
                                        "obligation_id": "review-disposition",
                                        "statement": "Review its disposition.",
                                        "deferral_policy": "forbidden",
                                    }
                                ],
                            },
                        },
                    )
                    self.assertEqual("committed", result["status"], result)
                    reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
                    relations = tuple(
                        value
                        for value in reloaded.replacements.planned_replacements
                        if str(value.affected_item_id) == target
                    )
                    self.assertEqual(
                        tuple(range(1, expected_revision + 1)), tuple(value.relation_revision for value in relations)
                    )
                    self.assertEqual(
                        tuple(f"replacement-{value}" for value in range(1, expected_revision + 1)),
                        tuple(str(value.replacement_item_id) for value in relations),
                    )
                    self.assertEqual(before.lifecycle.attempts, reloaded.lifecycle.attempts)
                    original = next(value for value in before.lifecycle.work_items if str(value.item_id) == target)
                    affected = next(value for value in reloaded.lifecycle.work_items if str(value.item_id) == target)
                    self.assertEqual(original.state, affected.state)

    def test_native_proposal_creation_refreshes_the_same_items_as_full_rebuild(self) -> None:
        for kind in ("independent", "prerequisite"):
            with self.subTest(kind=kind):
                fixture = self.active_fixture()
                rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
                self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
                item_ids = ("new-proposal",) if kind == "independent" else ("new-proposal", "work-c")
                if kind == "prerequisite":
                    (fixture.work / "views" / "items" / "work-c.md").write_bytes(b"stale projection\n")
                result = fixture.call_native_tool(
                    mcp_server.PROPOSAL_CREATE_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "actor_task_id": "review-owner",
                        "actor_host_id": "local",
                        "proposal": {
                            "schema": "pinboard-proposal/v6",
                            "position": None,
                            "checkpoints": [],
                            "route_facts": {
                                "size_class": "small",
                                "architecture_impact": "none",
                                "external_effects": "none",
                                "declares_checkpoints": False,
                            },
                            "proposal_id": "new-proposal",
                            "created_at": "2026-08-25T12:00:00+00:00",
                            "source_task_id": "review-owner",
                            "user_label": "One supported new proposal",
                            "trigger": "A supported relation exists.",
                            "evidence": ["source:current-contract"],
                            "why_it_matters": "Affected views must refresh.",
                            "relation": {"kind": kind, "item": None if kind == "independent" else "work-c"},
                            "membership_intent": {"kind": "no-initiatives"},
                            "related_disposition": {"kind": "none"},
                            "effect": "Record the exact proposal.",
                            "unlock": "Inspect the current affected items.",
                            "urgency_evidence": "The accepted consumer requires immediate current views.",
                            "freshness_assumptions": ["The affected item remains known."],
                            "checkout_policy": "coordinator-selected",
                            "obligations": [
                                {
                                    "obligation_id": "inspect-affected-items",
                                    "statement": "Inspect the current affected items.",
                                    "deferral_policy": "forbidden",
                                }
                            ],
                        },
                    },
                )
                self.assertEqual("committed", result["status"], result)
                partial = {
                    item_id: (fixture.work / "views" / "items" / f"{item_id}.md").read_bytes() for item_id in item_ids
                }
                rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
                self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
                self.assertEqual(
                    partial,
                    {
                        item_id: (fixture.work / "views" / "items" / f"{item_id}.md").read_bytes()
                        for item_id in item_ids
                    },
                )

    def test_native_proposal_dispositions_refresh_the_same_item_bytes_as_full_rebuild(self) -> None:
        cases: tuple[tuple[str, JsonObject], ...] = (
            ("merge-proposal", {"target": "work-c"}),
            ("reject-proposal", {"reason": "The proposal is no longer needed."}),
        )
        for kind, payload in cases:
            with self.subTest(kind=kind):
                fixture = self.active_fixture()
                rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
                self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
                item_view = fixture.work / "views" / "items" / "zz-proposal-a.md"
                item_view.write_bytes(b"stale projection\n")
                action = self.project_action(fixture, f"{kind}:zz-proposal-a")
                queue_before = fixture.store.read_overview_page(0, 1).queue_revision
                result = self.transition_result(fixture, action, payload)
                self.assertEqual("committed", result["status"])
                fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
                self.assertEqual(queue_before + 1, fresh.read_overview_page(0, 1).queue_revision)
                returned_status = self.json_object(result["item_status"])
                self.assertEqual("pinboard-item-status/v7", returned_status["schema"])
                self.assertEqual("zz-proposal-a", returned_status["item_id"])
                self.assertEqual(
                    returned_status,
                    fixture.call_advertised_tool(
                        mcp_server.ITEM_STATUS_TOOL,
                        {
                            "request": {
                                "project_root": str(fixture.project),
                                "work_root": str(fixture.work),
                                "operation": "item",
                                "item_id": "zz-proposal-a",
                            }
                        },
                    ),
                )
                partial = item_view.read_bytes()
                rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
                self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
                self.assertEqual(partial, item_view.read_bytes())

    def test_blocked_attempt_preserves_accepted_dependencies_and_resumes_after_human_closure(self) -> None:
        fixture = self.active_fixture()
        before = fixture.store.validated_snapshot()
        action = self.project_action(fixture, "block:work-a-1")
        unnamed_payloads: tuple[JsonObject, ...] = (
            {"reason": "Wait for the accepted prerequisite.", "depends_on": ["work-c"]},
            {"unblocker": {"kind": "items", "items": ["zz-proposal-a"]}},
            {"unblocker": {"kind": "outside-condition", "condition": "Two\nlines."}},
        )
        for unnamed in unnamed_payloads:
            with self.subTest(unnamed=unnamed):
                refused = self.transition_result(fixture, action, unnamed)
                self.assertEqual(("rejected", "TRANSITION_INPUT_INVALID"), (refused["status"], refused["code"]))
                self.assertEqual(before, fixture.store.validated_snapshot())
        result = self.transition_result(fixture, action, {"unblocker": {"kind": "items", "items": ["work-c"]}})
        self.assertEqual("committed", result["status"])
        hold = self.json_object(self.json_object(result["item_status"])["hold"])
        self.assertEqual({"kind": "items", "items": ["work-c"]}, hold["unblocker"])
        self.assertEqual(["work-c"], hold["linked_items"])
        self.assertFalse(hold["resume_needed"])
        self.assertIn("Work started, but nobody is working on it now", str(hold["sentence"]))
        self.assertIn("It waits for work-c to finish.", str(hold["sentence"]))
        blocked = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        attempt = next(value for value in blocked.lifecycle.attempts if str(value.attempt_id) == "work-a-1")
        self.assertEqual(work_models.AttemptState.BLOCKED, attempt.state)
        self.assertEqual(before.lifecycle.dependencies, blocked.lifecycle.dependencies)
        unavailable = self.actions_result(
            fixture, {"role": "project", "action_id": {"kind": "resume", "subject": "work-a"}}
        )
        self.assertEqual("ACTION_NOT_AVAILABLE", unavailable["code"])
        closed, stdout, stderr = self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "The accepted prerequisite is satisfied.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
        status = fixture.call_native_tool(
            mcp_server.ITEM_STATUS_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "item",
                    "item_id": "work-a",
                }
            },
        )
        finished = self.json_object(status["hold"])
        self.assertTrue(finished["resume_needed"])
        self.assertIn("can continue once someone resumes it", str(finished["sentence"]))
        item_view = (fixture.work / "views" / "items" / "work-a.md").read_text()
        self.assertIn("- What it waits for: Work started, but nobody is working on it now", item_view)
        self.assertIn("[work-c](work-c.md)", item_view)
        self.assertIn("can continue once someone resumes it", item_view)
        resume = self.project_action(fixture, "resume:work-a")
        self.assertEqual("committed", self.transition_result(fixture, resume, {})["status"])
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        attempt = next(value for value in reloaded.lifecycle.attempts if str(value.attempt_id) == "work-a-1")
        prior_attempt = next(value for value in before.lifecycle.attempts if str(value.attempt_id) == "work-a-1")
        self.assertEqual(work_models.AttemptState.ACTIVE, attempt.state)
        self.assertEqual((), reloaded.lifecycle.unblockers)
        self.assertEqual(
            (
                prior_attempt.brief_artifact_ref_id,
                prior_attempt.accepted_scope_revision,
                prior_attempt.accepted_scope_digest,
            ),
            (attempt.brief_artifact_ref_id, attempt.accepted_scope_revision, attempt.accepted_scope_digest),
        )

    def held_work_a(self) -> CheckpointFixture:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "block:work-a-1")
        result = self.transition_result(fixture, action, {"unblocker": {"kind": "items", "items": ["work-c"]}})
        self.assertEqual("committed", result["status"], result)
        attempt_view = (fixture.work / "views" / "attempts" / "work-a-1.md").read_text()
        self.assertIn("Work started, but nobody is working on it now", attempt_view)
        self.assertIn("It waits for [work-c](../items/work-c.md) to finish.", attempt_view)
        return fixture

    def held_views(self, fixture: CheckpointFixture) -> tuple[str, str]:
        views = fixture.work / "views"
        return (views / "items" / "work-a.md").read_text(), (views / "attempts" / "work-a-1.md").read_text()

    def recorded_effects(self) -> tuple[list[CommittedEffect], contextlib.AbstractContextManager[object]]:
        effects: list[CommittedEffect] = []
        commit = persistence.SQLiteWorkTransaction.commit

        def recording(
            transaction: persistence.SQLiteWorkTransaction, mutation: StoredStateMutation
        ) -> DecisionResult[CommittedEffect, DecisionFailureCode]:
            committed = commit(transaction, mutation)
            if isinstance(committed, CommittedEffect):
                effects.append(committed)
            return committed

        return effects, patch.object(persistence.SQLiteWorkTransaction, "commit", recording)

    def test_held_attempt_view_follows_waited_for_and_held_item_changes_without_rebuild(self) -> None:
        held = AttemptId("work-a-1")
        fixture = self.held_work_a()
        effects, recording = self.recorded_effects()
        with recording:
            closed, stdout, stderr = self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "The accepted prerequisite is satisfied.",
                "--task-id",
                "review-owner",
                "--host-id",
                "local",
            )
        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
        self.assertIn(held, effects[-1].attempt_ids)
        self.assertIsNone(effects[-1].continuation_attempt_id)
        for view in self.held_views(fixture):
            self.assertIn("It waited for [work-c]", view)
            self.assertIn("can continue once someone resumes it", view)

        fixture = self.held_work_a()
        preview = fixture.call_native_tool(
            mcp_server.CANCEL_TOOL,
            {
                "request": {
                    "operation": "preview",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "item_id": "work-c",
                }
            },
        )
        self.assertEqual("ok", preview["status"], preview)
        with recording:
            cancelled = fixture.call_native_tool(
                mcp_server.CANCEL_TOOL,
                {
                    "request": {
                        "operation": "confirm",
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "item_id": "work-c",
                        "binding": preview["binding"],
                        "human_confirmation": "Yes, cancel work-c. Retain its work and history.",
                        "actor_task_id": "human-coordinator",
                        "actor_host_id": "local",
                    }
                },
            )
        self.assertEqual("committed", cancelled["status"], cancelled)
        self.assertIn(held, effects[-1].attempt_ids)
        self.assertNotEqual(held, effects[-1].continuation_attempt_id)
        for view in self.held_views(fixture):
            self.assertIn("[work-c](", view)
            self.assertIn("was cancelled and will not finish", view)
            self.assertNotIn("work-c.md) to finish", view)
            self.assertNotIn("has finished", view)

        fixture = self.held_work_a()
        current = next(
            value
            for value in reversed(fixture.store.validated_snapshot().lifecycle.definition_revisions)
            if value.item_id == WorkItemId("work-a")
        )
        definition_bytes = stored_state.stored_definition_bytes(current.definition)
        assert isinstance(definition_bytes, bytes)
        definition = self.json_object(msgspec.json.decode(definition_bytes))
        no_dependencies: list[JsonValue] = []
        definition["dependencies"] = no_dependencies
        with recording:
            revised = self.transition_result(
                fixture,
                self.project_action(fixture, "revise-item:work-a"),
                {
                    "schema": "pinboard-item-revision/v1",
                    "expected_revision": current.revision,
                    "expected_digest": current.digest,
                    "source_task": "review-owner",
                    "reason": "The held work no longer needs work-c.",
                    "definition": definition,
                },
            )
        self.assertEqual("committed", revised["status"], revised)
        self.assertIn(held, effects[-1].attempt_ids)
        for view in self.held_views(fixture):
            self.assertIn("is no longer one of this item's dependencies", view)
            self.assertNotIn("has finished", view)
            self.assertIn("can continue once someone resumes it", view)

        fixture = self.held_work_a()
        with recording:
            replaced = self.transition_result(
                fixture,
                self.project_action(fixture, "record-replacement:work-a"),
                {
                    "schema": "pinboard-planned-replacement/v1",
                    "expected_relation_revision": 0,
                    "replacement_item": "zz-proposal-a",
                    "replacement_cost": "The replacement removes this work.",
                    "status": "current",
                    "recorded_by": "planner",
                },
            )
        self.assertEqual("committed", replaced["status"], replaced)
        self.assertIn(held, effects[-1].attempt_ids)
        for view in self.held_views(fixture):
            self.assertIn("planned replacement by [zz-proposal-a]", view)

    def test_native_renewal_preserves_unchanged_generated_file_identity(self) -> None:
        fixture = self.active_fixture()
        common: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        lease = fixture.call_native_tool(
            mcp_server.ATTEMPT_AUTHORITY_TOOL,
            {
                "request": {
                    **common,
                    "operation": "acquire",
                    "attempt_id": "work-a-1",
                    "task_id": "current-worker",
                    "host_id": "local",
                    "ttl_seconds": 600,
                }
            },
        )
        self.assertEqual("committed", lease["status"])
        before = fixture.store.validated_snapshot()
        selectors = (
            "items/work-a.md",
            "attempts/work-a-1.md",
            f"history/{before.transition_receipts[-1].history_id}.md",
        )
        files = {
            selector: (
                (path := fixture.work / "views" / selector).read_bytes(),
                path.stat().st_ino,
                path.stat().st_mtime_ns,
            )
            for selector in selectors
        }
        renewed = fixture.call_native_tool(
            mcp_server.ATTEMPT_AUTHORITY_TOOL,
            {
                "request": {
                    **common,
                    "operation": "renew",
                    "attempt_id": "work-a-1",
                    "lease_id": lease["lease_id"],
                    "generation": lease["generation"],
                    "ttl_seconds": 1200,
                }
            },
        )
        self.assertEqual("committed", renewed["status"])
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, reloaded.lifecycle.project.revision)
        self.assertEqual(
            files,
            {
                selector: (
                    (path := fixture.work / "views" / selector).read_bytes(),
                    path.stat().st_ino,
                    path.stat().st_mtime_ns,
                )
                for selector in selectors
            },
        )
        newest = fixture.work / "views" / "history" / f"{reloaded.transition_receipts[-1].history_id}.md"
        self.assertTrue(newest.is_file())
        rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
        self.assertEqual(
            files,
            {
                selector: (
                    (path := fixture.work / "views" / selector).read_bytes(),
                    path.stat().st_ino,
                    path.stat().st_mtime_ns,
                )
                for selector in selectors
            },
        )

    def test_direct_transition_preserves_its_receipt_before_or_after_disjoint_commit(self) -> None:
        for stage in ("before", "after"):
            with self.subTest(stage=stage):
                self.assert_interleaved_receipt(stage)

    def assert_interleaved_receipt(self, stage: str) -> None:
        # The callback starts a competing native request while the outer executor is occupied.
        fixture = self.active_fixture()
        competing_tools = self.enterContext(native_tools(IsolationReason.CONCURRENT_EXECUTOR))
        competing_fixture = dataclasses.replace(
            fixture,
            call_native_tool=competing_tools.call_native_tool,
            call_advertised_tool=competing_tools.call_advertised_tool,
        )
        action = self.project_action(fixture, "pause:work-a-1")
        competing = self.project_action(fixture, "block-item:work-c")
        before = fixture.store.validated_snapshot()
        commit = lifecycle_operations.service.decide_and_commit_transition
        interleaved = False

        def commit_with_competitor(
            store: WorkStore,
            command: decision_models.NonCheckpointTransitionCommand,
            decided_at: datetime,
            *,
            read_authorization_time: Callable[[], datetime],
            actor_task_id: TaskId | None,
            actor_host_id: HostId | None,
            transition_brief_identity: WorkBriefIdentity | None = None,
        ) -> DecisionResult[CommittedEffect, DecisionFailureCode]:
            nonlocal interleaved
            owns_competitor = not interleaved
            interleaved = True
            if owns_competitor and stage == "before":
                result = self.transition_result(
                    competing_fixture,
                    competing,
                    {"unblocker": {"kind": "outside-condition", "condition": "Resume after current evidence."}},
                )
                self.assertEqual("committed", result["status"])
            committed = commit(
                store,
                command,
                decided_at,
                read_authorization_time=read_authorization_time,
                actor_task_id=actor_task_id,
                actor_host_id=actor_host_id,
                transition_brief_identity=transition_brief_identity,
            )
            if owns_competitor and stage == "after":
                result = self.transition_result(
                    competing_fixture,
                    competing,
                    {"unblocker": {"kind": "outside-condition", "condition": "Resume after current evidence."}},
                )
                self.assertEqual("committed", result["status"])
            return committed

        with patch.object(lifecycle_operations.service, "decide_and_commit_transition", commit_with_competitor):
            result = self.transition_result(
                fixture, action, {"reason": "Pause at a stable checkpoint.", "unblocker": HOLD_UNBLOCKER}
            )
        self.assertEqual("committed", result["status"])
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        own_receipt = next(
            value
            for value in reversed(reloaded.transition_receipts)
            if value.action_kind == decision_models.ActionKind.PAUSE
        )
        self.assertEqual(own_receipt.project_revision, result["committed_revision"])
        self.assertEqual(int(own_receipt.history_id), result["history_id"])
        self.assertEqual(before.lifecycle.project.revision + 2, reloaded.lifecycle.project.revision)
        work_c = next(value for value in reloaded.lifecycle.work_items if str(value.item_id) == "work-c")
        self.assertEqual("blocked", work_c.state.value)

    def test_post_commit_view_failure_reports_warning_and_repairs_without_replay(self) -> None:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        with patch(
            "pinboard.adapters.files.views.atomic_replace",
            side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "controlled view failure"),
        ):
            result = self.transition_result(
                fixture, action, {"reason": "Pause before repairing views.", "unblocker": HOLD_UNBLOCKER}
            )
        self.assertEqual("committed-with-warning", result["status"])
        warning = self.json_object(result["warning"])
        self.assertIn("pinboard views rebuild", str(warning["recovery"]))
        committed = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, committed.lifecycle.project.revision)
        repaired, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, repaired, f"{stdout}\n{stderr}")
        self.assertEqual(committed, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_unexpected_projection_exception_preserves_committed_transition_for_fresh_read(self) -> None:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        error = RuntimeError("controlled unexpected projection exception")
        with (
            patch.object(mcp_common, "_refresh_affected_views", side_effect=error),
            self.assertRaises(UnexpectedToolError) as failure,
        ):
            self.transition_result(
                fixture, action, {"reason": "Pause before exceptional reply loss.", "unblocker": HOLD_UNBLOCKER}
            )
        self.assertIs(error, failure.exception.__cause__)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, reloaded.lifecycle.project.revision)
        attempt = next(value for value in reloaded.lifecycle.attempts if str(value.attempt_id) == "work-a-1")
        self.assertEqual(work_models.AttemptState.PAUSED, attempt.state)
        self.assertEqual(decision_models.ActionKind.PAUSE, reloaded.transition_receipts[-1].action_kind)

    def test_follow_up_inspection_cannot_load_complete_state_after_view_refresh(self) -> None:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "pause:work-a-1")
        original_refresh = mcp_common._refresh_affected_views
        with patch.object(mcp_common, "_refresh_affected_views", wraps=original_refresh) as refreshed:
            result = self.transition_result(
                fixture, action, {"reason": "Pause before bounded inspection.", "unblocker": HOLD_UNBLOCKER}
            )
        self.assertEqual("committed", result["status"])
        refreshed.assert_called_once()
        with (
            patch.object(SQLiteWorkStore, "validated_snapshot", side_effect=AssertionError("Complete snapshot used")),
            patch.object(sqlite_state, "read_state", side_effect=AssertionError("Complete state assembly used")),
        ):
            inspected = fixture.call_native_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "reconciliation": None,
                },
            )
        continuation = self.json_object(inspected["continuation"])
        self.assertEqual("paused", continuation["state"])

    def test_dependency_corruption_rejects_native_discovery_and_transition_without_writes(self) -> None:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "pause:work-a-1")
        database = fixture.work / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("DELETE FROM item_dependencies WHERE item_id = 'work-a'")
            connection.commit()
            before = tuple(connection.iterdump())
        queries: tuple[JsonObject, ...] = (
            {"role": "project"},
            {"role": "project", "action_id": {"kind": "pause", "subject": "work-a-1"}},
        )
        for query in queries:
            with self.subTest(query=query), self.assertRaises(UnexpectedToolError) as failure:
                self.actions_result(fixture, query)
            self.assertIsInstance(failure.exception.__cause__, StorageError)
            error = failure.exception.__cause__
            assert isinstance(error, StorageError)
            self.assertEqual(StorageErrorCode.INVALID_STATE, error.code)
        with self.assertRaises(UnexpectedToolError) as failure:
            self.transition_result(
                fixture, action, {"reason": "Pause before corrupt dependency writes.", "unblocker": HOLD_UNBLOCKER}
            )
        self.assertIsInstance(failure.exception.__cause__, StorageError)
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            self.assertEqual(before, tuple(connection.iterdump()))
