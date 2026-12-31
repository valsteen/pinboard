"""Recover a committed artifact after SQLite loses the commit acknowledgment."""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import override
from unittest.mock import patch

import msgspec

from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.mcp import tool_names
from tests import test_mcp_jobs
from tests.checkpoint_support import CheckpointPackageSupport
from tests.native_support import call_advertised_tool
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import JsonObject
from tests.work_brief_support import CHECKPOINT_ID


@contextmanager
def lose_commit_acknowledgment(at_commit: int) -> Generator[None]:
    """Keep normal schema checks and transaction work, then fail after the selected commit."""
    commits = 0

    class ConnectionWithLostAcknowledgment(sqlite3.Connection):
        @override
        def commit(self) -> None:
            nonlocal commits
            super().commit()
            commits += 1
            if commits == at_commit:
                error = sqlite3.OperationalError("commit acknowledgment unavailable")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error

    with patch.object(sqlite3, "connect", new=partial(sqlite3.connect, factory=ConnectionWithLostAcknowledgment)):
        yield
    assert commits >= at_commit


class PublicationRecoveryTest(CheckpointPackageSupport):
    def recover(self, outcome: JsonObject, work: Path, confirmed_surfaces: list[str]) -> str:
        self.assertEqual("write-outcome-unconfirmed", outcome["status"], outcome)
        self.assertEqual("unconfirmed", outcome["effect"])
        self.assertEqual("do-not-retry", outcome["retry"])
        self.assertIsNone(outcome["state_changed"])
        self.assertEqual(confirmed_surfaces, outcome["changed_surfaces"])
        self.assertNotIn("native_launch", outcome)
        recovery = self.json_object(outcome["evidence_read"])
        self.assertEqual(tool_names.EVIDENCE_READ_TOOL, recovery["tool"])
        arguments: JsonObject = self.json_object(recovery["arguments"])
        expected = self.json_object(self.json_object(arguments["request"])["source"])
        self.assertEqual("publication", expected["kind"])
        store = SQLiteWorkStore(work / "state.sqlite3")
        before = inspect_state(store)
        paths_before = sorted(work.glob("views/**/*"))
        parts: list[str] = []
        while True:
            page = call_advertised_tool(tool_names.EVIDENCE_READ_TOOL, arguments)
            self.assertEqual("ok", page["status"], page)
            self.assertEqual(
                ("unchanged", [], "delivery-only"), (page["effect"], page["changed_surfaces"], page["authority"])
            )
            source = self.json_object(page["source"])
            self.assertEqual("artifact", source["kind"])
            self.assertEqual(expected | {"kind": "artifact", "artifact_ref_id": source["artifact_ref_id"]}, source)
            reference = next(
                ref for ref in before.artifact_references if ref.artifact_ref_id == source["artifact_ref_id"]
            )
            self.assertEqual(expected["selector"], reference.selector)
            part = page["text"]
            assert isinstance(part, str)
            parts.append(part)
            if page["continuation"] is None:
                break
            arguments = {"request": self.json_object(page["continuation"])}
        text = "".join(parts)
        self.assertEqual(expected["size_bytes"], len(text.encode()))
        self.assertEqual(expected["sha256"], sha256(text.encode()).hexdigest())
        self.assertEqual(before, inspect_state(store))
        self.assertEqual(paths_before, sorted(work.glob("views/**/*")))
        return text

    def test_worker_prompt_recovery_preserves_earlier_review_and_binding_effects(self) -> None:
        jobs = test_mcp_jobs.McpJobsTest()
        self.addCleanup(jobs.doCleanups)
        project, work, choice = jobs.dispatch_fixture()
        roots: JsonObject = {"project_root": str(project), "work_root": str(work)}
        with lose_commit_acknowledgment(at_commit=3):  # ready review, binding, then prompt
            outcome = call_advertised_tool(tool_names.DISPATCH_TOOL, roots | {"dispatch": choice})

        text = self.recover(outcome, work, ["accepted-artifact-reference", "ledger"])
        self.assertIn("----- BEGIN CANONICAL PINBOARD BRIEF -----", text)
        facts = {
            self.json_object(value)["field"]: self.json_object(value)["value"]
            for value in self.json_array(outcome["observed"])
        }
        self.assertEqual(facts["published_review_selector"], facts["binding_review_selector"])
        self.assertNotEqual(facts["binding_review_selector"], facts["artifact_selector"])
        self.assertNotIn("inspection_tool", facts)

    def test_reviewer_prompt_recovery_after_unconfirmed_commission(self) -> None:
        fixture = self.checkpoint_fixture()
        with lose_commit_acknowledgment(at_commit=1):
            outcome = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})

        text = self.recover(outcome, fixture.work, [])
        self.assertIn(fixture.candidate_revision, text)
        self.assertIn(fixture.brief.attempt_id, text)

    def test_negative_brief_review_recovery_selects_earlier_publication_after_later_revision(self) -> None:
        jobs = test_mcp_jobs.McpJobsTest()
        self.addCleanup(jobs.doCleanups)
        project, work, _ = jobs.dispatch_fixture()
        roots: JsonObject = {"project_root": str(project), "work_root": str(work)}
        inspected = call_advertised_tool(
            tool_names.ATTEMPT_INSPECT_TOOL, roots | {"attempt_id": "work-a-1", "reconciliation": None}
        )
        reference = self.json_object(inspected["accepted_brief"])
        status_request = roots | {"operation": "status", "brief_artifact_ref_id": reference["artifact_ref_id"]}
        status = call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, {"request": status_request})
        review: JsonObject = {
            "schema": "pinboard-work-brief-review-needs-correction/v1",
            "attempt_id": "work-a-1",
            "checkpoint_id": CHECKPOINT_ID,
            "reviewer_task_id": "publication-recovery-reviewer",
            "status": "complete",
            "artifact_revision": 1,
            "verdict": "needs-correction",
            "findings": [
                {
                    "finding_id": "missing-owner",
                    "summary": "Owner is missing.",
                    "detail": "A selected effect has no owner.",
                    "correction": "Name the effect owner.",
                },
            ],
            **{
                field: status[field]
                for field in ("accepted_brief_sha256", "checkpoint_sha256", "reviewed_authority_set_sha256")
            },
        }
        publish = status_request | {"operation": "publish"}
        with lose_commit_acknowledgment(at_commit=1):
            outcome = call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, {"request": publish | {"review": review}})

        later = review | {"artifact_revision": 2}
        published = call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, {"request": publish | {"review": later}})
        self.assertEqual("committed", published["status"], published)
        status = call_advertised_tool(tool_names.BRIEF_REVIEW_TOOL, {"request": status_request})
        self.assertEqual(later, status["review"])
        self.assertEqual(review, msgspec.json.decode(self.recover(outcome, work, [])))
