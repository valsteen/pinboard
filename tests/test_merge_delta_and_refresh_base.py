"""Tests for ReviewVerificationPacket, ActionKind.REFRESH_BASE, and kind:'merge-delta' review (Option A)."""

import hashlib
import json
import os
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters.files import file_io
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import query_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import common as mcp_common
from pinboard.mcp.contracts import JsonValue
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=Pinboard Tests", "-c", "user.email=pinboard@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _as_dict(value: JsonValue) -> JsonObject:
    assert isinstance(value, dict), value
    return value


def _as_str(value: JsonValue) -> str:
    assert isinstance(value, str), value
    return value


def _as_int(value: JsonValue) -> int:
    assert isinstance(value, int) and not isinstance(value, bool), value
    return value


def _read_bound_prompt(fixture: CheckpointFixture, candidate: str, job: JsonObject) -> str:
    prompt_reference = _as_dict(job["prompt_reference"])
    prompt = (fixture.work / _as_str(prompt_reference["selector"])).read_bytes()
    starter = _as_dict(_as_dict(_as_dict(job["record_ready"])["arguments"])["review"])
    assert job["candidate_revision"] == candidate
    assert starter["candidate_revision"] == candidate
    assert starter["attempt_id"] == fixture.brief.attempt_id
    assert starter["candidate_snapshot_sha256"] == _as_dict(job["candidate_recovery"])["sha256"]
    assert starter["accepted_brief_sha256"] == job["brief_sha256"]
    assert starter["result_sha256"] == job["result_sha256"]
    assert starter["reviewer_prompt_sha256"] == hashlib.sha256(prompt).hexdigest() == prompt_reference["sha256"]
    return prompt.decode()


def _advance_target_and_merge(
    fixture: CheckpointFixture,
    *,
    base_revision: str,
    target_file: str,
    target_content: str,
    extra_branch_file: str | None = None,
) -> tuple[str, str]:
    """Advance a target branch from base_revision, merge it into the attempt branch, and return (new_base, new_head)."""

    project = fixture.project
    branch = fixture.brief.branch
    _git(project, "checkout", "-B", "target-main", base_revision)
    (project / target_file).write_text(target_content, encoding="utf-8")
    _git(project, "add", target_file)
    _git(project, "commit", "-m", f"advance target: {target_file}")
    new_base = _git(project, "rev-parse", "HEAD")

    _git(project, "checkout", branch)
    _git(project, "merge", "--no-edit", "target-main")
    if extra_branch_file is not None:
        (project / extra_branch_file).write_text("extra manual edit\n", encoding="utf-8")
        _git(project, "add", extra_branch_file)
        _git(project, "commit", "-m", f"manual edit: {extra_branch_file}")
    new_head = _git(project, "rev-parse", "HEAD")
    return new_base, new_head


def _record_commissioned_ready(
    test: CheckpointPackageSupport,
    fixture: CheckpointFixture,
    review_choice: JsonObject,
    *,
    reviewer_task_id: str = "reviewer-task-1",
) -> tuple[JsonObject, JsonObject]:
    job = test.review_result(fixture, review_choice)
    test.assertEqual("ready", job["status"], job)
    review_path = fixture.work / "attempts" / fixture.brief.attempt_id / "review.md"
    review_bytes = f"# Review for {_as_str(review_choice['candidate_revision'])}\nReady.\n".encode()
    review_path.write_bytes(review_bytes)
    starter = _as_dict(_as_dict(_as_dict(job["record_ready"])["arguments"])["review"])
    recorded = fixture.call_advertised_tool(
        "pinboard_review_job",
        {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "review": {
                **starter,
                "review_sha256": hashlib.sha256(review_bytes).hexdigest(),
                "reviewer_task_id": reviewer_task_id,
                "verdict": "ready",
                "acceptance_evidence": "Verified candidate and checks.",
            },
        },
    )
    test.assertEqual("recorded", recorded["status"], recorded)
    return job, recorded


def _select_project_action(fixture: CheckpointFixture, kind: str, subject: str) -> JsonObject:
    response = fixture.call_advertised_tool(
        "pinboard_actions",
        {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "role": "project",
                "action_id": {"kind": kind, "subject": subject},
            }
        },
    )
    assert response["status"] == "ok", response
    actions = response["actions"]
    assert isinstance(actions, list) and len(actions) == 1
    return _as_dict(actions[0])


def _project_transition(fixture: CheckpointFixture, kind: str, subject: str, payload: JsonObject) -> JsonObject:
    action = _select_project_action(fixture, kind, subject)
    return fixture.call_advertised_tool(
        "pinboard_transition",
        {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "role": "project",
                "actor_task_id": "coordinator-task",
                "actor_host_id": "test-host",
                "receipt": {
                    "action_id": {"kind": kind, "subject": subject},
                    "subject_revision": _as_str(action["subject_revision"]),
                },
                "payload": payload,
            }
        },
    )


def _seed_other_attempt_return(fixture: CheckpointFixture, receipt: int) -> None:
    """Add an unrelated historical return to the disposable ledger fixture."""
    with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
        connection.execute("UPDATE project_meta SET revision = revision + 1 WHERE singleton = 1")
        connection.execute(
            """
            INSERT INTO transition_history(
                project_revision, action_id, action_kind, subject_id, authorization_kind,
                actor_task_id, actor_host_id, input_schema, input_json, outcome_schema, outcome_json, committed_at
            )
            SELECT (SELECT revision FROM project_meta WHERE singleton = 1), 'return-for-correction:work-c-1',
                   action_kind, 'work-c-1', authorization_kind, actor_task_id, actor_host_id,
                   input_schema, input_json, outcome_schema, outcome_json, committed_at
            FROM transition_history WHERE history_id = ?
            """,
            (receipt,),
        )


def _run_refresh_base(
    fixture: CheckpointFixture,
    *,
    new_base_revision: str,
    candidate: str,
    prior_candidate_review_ref_id: int,
) -> JsonObject:
    return _project_transition(
        fixture,
        "refresh-base",
        fixture.brief.attempt_id,
        {
            "new_base_revision": new_base_revision,
            "candidate": candidate,
            "prior_candidate_review_ref_id": prior_candidate_review_ref_id,
        },
    )


def _publish_brief(fixture: CheckpointFixture, brief: work_brief_models.AcceptedBrief) -> int:
    published = fixture.call_advertised_tool(
        "pinboard_brief_publish",
        {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "brief": _as_dict(msgspec.json.decode(msgspec.json.encode(brief))),
        },
    )
    assert published["status"] == "committed", published
    return _as_int(_as_dict(published["reference"])["artifact_ref_id"])


def _submit_candidate(fixture: CheckpointFixture, candidate: str) -> JsonObject:
    acquired = fixture.call_advertised_tool(
        "pinboard_attempt_authority",
        {
            "request": {
                "operation": "acquire",
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "task_id": "worker-task-test",
                "host_id": "test-host",
                "ttl_seconds": 3600,
            }
        },
    )
    assert acquired["status"] == "committed", acquired
    lease_id = _as_str(acquired["lease_id"])
    generation = _as_int(acquired["generation"])
    actions = fixture.call_advertised_tool(
        "pinboard_actions",
        {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "role": "worker",
                "lease_id": lease_id,
                "generation": generation,
                "action_id": {"kind": "submit-review", "subject": fixture.brief.attempt_id},
            }
        },
    )
    assert actions["status"] == "ok", actions
    action_list = actions["actions"]
    assert isinstance(action_list, list) and len(action_list) == 1
    selected = _as_dict(action_list[0])
    submitted = fixture.call_advertised_tool(
        "pinboard_transition",
        {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "role": "worker",
                "lease_id": lease_id,
                "generation": generation,
                "receipt": {
                    "action_id": {"kind": "submit-review", "subject": fixture.brief.attempt_id},
                    "subject_revision": _as_str(selected["subject_revision"]),
                },
                "payload": {
                    "schema": "pinboard-candidate-declaration/v1",
                    "candidate": candidate,
                    "excluded_untracked_paths": [],
                },
            }
        },
    )
    fixture.call_advertised_tool(
        "pinboard_attempt_authority",
        {
            "request": {
                "operation": "release",
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "lease_id": lease_id,
                "generation": generation,
            }
        },
    )
    return submitted


def _create_orphan_commit(project: Path, branch_name: str, file_name: str) -> str:
    current = _git(project, "rev-parse", "--abbrev-ref", "HEAD")
    _git(project, "checkout", "--orphan", branch_name)
    _git(project, "rm", "-rf", "--quiet", ".")
    (project / file_name).write_text("unrelated history\n", encoding="utf-8")
    _git(project, "add", file_name)
    _git(project, "commit", "-m", f"orphan commit: {file_name}")
    orphan_rev = _git(project, "rev-parse", "HEAD")
    _git(project, "checkout", current)
    return orphan_rev


class MergeDeltaAndRefreshBaseTest(CheckpointPackageSupport):
    def test_refresh_base_reports_published_brief_when_snapshot_link_fails(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        _, review = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        )
        prior_review = _as_int(_as_dict(review["candidate_review"])["artifact_ref_id"])
        new_base, candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated_target.txt",
            target_content="target change\n",
        )
        revision = fixture.brief.artifact_revision + 1
        selector = f"artifacts/briefs/{fixture.brief.attempt_id}/{revision}.json"
        database = fixture.work / "state.sqlite3"
        before = SQLiteWorkStore(database).validated_snapshot()
        evidence = fixture.work / "artifacts" / "evidence"
        snapshots_before = set(evidence.rglob("*.json"))
        link = os.link

        def fail_snapshot(source: Path, destination: Path, *, follow_symlinks: bool) -> None:
            if destination.is_relative_to(evidence):
                raise OSError("Snapshot link unavailable.")
            link(source, destination, follow_symlinks=follow_symlinks)

        with patch.object(file_io.os, "link", side_effect=fail_snapshot):
            failure = _run_refresh_base(
                fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior_review
            )
        self.assertEqual("failed-after-publication", failure["status"], failure)
        self.assertEqual("STORAGE_IO_ERROR", failure["code"])
        self.assertEqual("do-not-retry", failure["retry"])
        self.assertEqual(["immutable-artifact"], failure["changed_surfaces"])
        self.assertEqual([{"field": "published_artifact_selector", "value": selector}], failure["observed"])
        self.assertIn("pinboard_attempt_inspect", _as_str(failure["continuation"]))
        self.assertEqual(new_base, json.loads((fixture.work / selector).read_bytes())["base_revision"])
        self.assertEqual(snapshots_before, set(evidence.rglob("*.json")))
        self.assertEqual(before, SQLiteWorkStore(database).validated_snapshot())

    def test_review_job_emits_deterministic_verification_packet_in_response_and_prompt(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("ready", job["status"], job)

        packet = _as_dict(job["verification_packet"])
        recovery = _as_dict(job["candidate_recovery"])
        self.assertEqual(job["brief_sha256"], packet["brief_sha256"])
        self.assertEqual(job["result_sha256"], packet["result_sha256"])
        self.assertEqual(recovery["sha256"], packet["snapshot_sha256"])
        self.assertGreater(_as_int(packet["brief_size_bytes"]), 0)
        self.assertGreater(_as_int(packet["result_size_bytes"]), 0)
        self.assertGreater(_as_int(packet["snapshot_size_bytes"]), 0)
        diff_sha = _as_str(packet["diff_sha256"])
        self.assertEqual(64, len(diff_sha))
        self.assertGreater(_as_int(packet["diff_size_bytes"]), 0)
        self.assertTrue(packet["changed_files"])
        self.assertEqual(fixture.brief.branch, packet["checkout_branch"])
        self.assertEqual(fixture.candidate_revision, packet["checkout_head"])
        self.assertTrue(packet["checkout_matches_candidate"])

        self.assertEqual("pinboard-mcp-review-job-result/v3", job["schema"])
        self.assertEqual(["tracked.txt"], packet["changed_files"])
        self.assertEqual(
            {
                "signal": {"kind": "quiet"},
                "changed_file_count": 1,
                "total_hunks": 1,
                "total_added_lines": 1,
                "total_deleted_lines": 1,
                "correction_return_count": 0,
                "directory_clusters": [],
                "scattered_files": [],
                "retouch_hotspots": [],
            },
            packet["diff_shape"],
        )
        prompt_text = _read_bound_prompt(fixture, fixture.candidate_revision, job)
        self.assertIn("Pre-verified ReviewVerificationPacket", prompt_text)
        self.assertIn(diff_sha, prompt_text)
        self.assertIn("matches_candidate=true\n\nRead result.md", prompt_text)
        self.assertIn(
            "Independently inspect code and diff, verify affected contracts, and run a targeted check "
            "or exercise a counterexample",
            prompt_text,
        )
        self.assertIn("Verify test execution separately using worker output", prompt_text)
        self.assertIn(
            "Reuse passing worker full-suite output only after confirming the command, outcome, relevant coverage "
            "and exact reviewed Git commit",
            prompt_text,
        )
        self.assertIn(
            "Run affected checks afresh when evidence is absent, partial, stale, contradictory or insufficient, "
            "or when the candidate changes a tool used to assess itself",
            prompt_text,
        )
        self.assertIn("Run the full suite when that breadth is needed", prompt_text)
        self.assertIn("Report fresh checks, reused evidence and unknowns distinctly", prompt_text)
        self.assertNotIn("Next-Sibling Memory-Site Check", prompt_text)

    def test_working_tree_review_keeps_unknown_commit_history_advisory(self) -> None:
        fixture = self.checkpoint_fixture(review_condition="missing")
        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("ready", job["status"], job)
        shape = _as_dict(_as_dict(job["verification_packet"])["diff_shape"])
        self.assertEqual({"kind": "quiet"}, shape["signal"])
        self.assertIsNone(shape["retouch_hotspots"])
        self.assertEqual(0, shape["correction_return_count"])

    def test_current_review_packet_counts_returns_and_commit_retouches_across_corrections(self) -> None:
        split_base = "first\n" + "middle\n" * 20 + "last\n"
        simple_paths = tuple(f"pkg/file-{number}.txt" for number in range(4))
        fixture = self.checkpoint_fixture(
            candidate_form="current-head",
            review_condition="missing",
            base_files=(*((path, "original\n") for path in simple_paths), ("pkg/split.txt", split_base)),
        )
        for return_count, label in enumerate(("second candidate", "third candidate"), start=1):
            returned = _project_transition(
                fixture,
                "return-for-correction",
                fixture.brief.attempt_id,
                {"reason": f"Resolve finding {return_count}."},
            )
            self.assertEqual("committed", returned["status"], returned)
            history_id = _as_int(returned["history_id"])
            if return_count == 1:
                _seed_other_attempt_return(fixture, history_id)
            if return_count == 2:
                for path in simple_paths:
                    (fixture.project / path).write_text("revised\n", encoding="utf-8")
                (fixture.project / "pkg/split.txt").write_text(
                    split_base.replace("first", "new first").replace("last", "new last"), encoding="utf-8"
                )
            candidate = self.submit_review(fixture, label, f"worker-{return_count}")
            job = self.review_result(
                fixture,
                {
                    "kind": "correction",
                    "candidate_revision": candidate,
                    "correction_history_id": history_id,
                },
            )
            self.assertEqual("ready", job["status"], job)
            packet = _as_dict(job["verification_packet"])
            shape = _as_dict(packet["diff_shape"])
            self.assertEqual(return_count, shape["correction_return_count"])
            self.assertEqual([{"path": "tracked.txt", "touch_count": return_count + 1}], shape["retouch_hotspots"])
            prompt = _read_bound_prompt(fixture, candidate, job)
            if return_count == 1:
                self.assertEqual({"kind": "quiet"}, shape["signal"])
                self.assertEqual(["tracked.txt"], packet["changed_files"])
                self.assertNotIn("Next-Sibling Memory-Site Check", prompt)
                continue
            self.assertEqual([*simple_paths, "pkg/split.txt", "tracked.txt"], packet["changed_files"])
            self.assertEqual(
                {
                    "signal": {
                        "kind": "elevated",
                        "triggers": ["same-directory-fanout", "commit-retouch-churn", "repeated-correction-returns"],
                    },
                    "changed_file_count": 6,
                    "total_hunks": 7,
                    "total_added_lines": 7,
                    "total_deleted_lines": 7,
                    "correction_return_count": 2,
                    "directory_clusters": [{"directory": "pkg", "changed_file_count": 5}],
                    "scattered_files": [{"path": "pkg/split.txt", "hunk_count": 2}],
                    "retouch_hotspots": [{"path": "tracked.txt", "touch_count": 3}],
                },
                shape,
            )
            self.assertIn("Elevated diff shape (same-directory-fanout, commit-retouch-churn", prompt)
            self.assertIn("Next-Sibling Memory-Site Check", prompt)

    def test_refresh_base_persists_reloads_and_powers_disjoint_and_diverged_merge_delta_reviews(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        old_base = fixture.brief.base_revision
        old_candidate = fixture.candidate_revision

        _, initial_recorded = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": old_candidate},
            reviewer_task_id="reviewer-initial",
        )
        prior_review_ref_id = _as_int(_as_dict(initial_recorded["candidate_review"])["artifact_ref_id"])

        new_base, new_candidate = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file="unrelated_target.txt",
            target_content="target change\n",
        )
        refreshed = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_candidate,
            prior_candidate_review_ref_id=prior_review_ref_id,
        )
        self.assertEqual("committed", refreshed["status"], refreshed)
        self.assertIn("merge-delta", _as_str(refreshed["continuation"]))
        self.assertEqual("unreviewed", _as_dict(_as_dict(refreshed["item_status"])["merge_readiness"])["kind"])

        fresh_store = mcp_common.compose_store(resolve_durable_roots(fixture.project, fixture.work))
        reloaded = fresh_store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        self.assertIsInstance(reloaded, query_models.NonterminalAttemptContextFacts)
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        self.assertEqual("review", reloaded.state.value)
        self.assertEqual(new_base, reloaded.base_revision)
        self.assertEqual(new_candidate, reloaded.candidate_revision)
        self.assertEqual(fixture.brief.artifact_revision + 1, reloaded.brief_reference.revision)
        refreshed_brief_json = json.loads(
            (fixture.work / reloaded.brief_reference.selector).read_text(encoding="utf-8")
        )
        self.assertEqual(new_base, refreshed_brief_json["base_revision"])
        self.assertEqual(fixture.brief.artifact_revision + 1, refreshed_brief_json["artifact_revision"])
        self.assertEqual(fixture.brief.title, refreshed_brief_json["title"])

        delta_job, delta_recorded = _record_commissioned_ready(
            self,
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": new_candidate,
                "prior_candidate_review_ref_id": prior_review_ref_id,
            },
            reviewer_task_id="reviewer-delta-1",
        )
        self.assertEqual("ready", delta_job["status"])
        self.assertEqual("ready-reviewed", _as_dict(delta_recorded["merge_readiness"])["kind"])
        round_view = _as_dict(delta_job["review_round"])
        self.assertEqual("merge-delta", round_view["kind"])
        self.assertEqual(old_base, round_view["prior_base_revision"])
        self.assertEqual(new_base, round_view["current_base_revision"])
        self.assertEqual(old_candidate, round_view["prior_candidate"])
        self.assertTrue(round_view["clean_auto_merge"])
        self.assertEqual([], round_view["overlapping_files"])
        self.assertEqual("matches-mechanical-merge", round_view["branch_interdiff_status"])
        self.assertEqual(["unrelated_target.txt"], round_view["target_files"])
        self.assertEqual(1, round_view["target_commit_count"])
        delta_prompt = _read_bound_prompt(fixture, new_candidate, delta_job)
        self.assertEqual(
            {"kind": "quiet"}, _as_dict(_as_dict(delta_job["verification_packet"])["diff_shape"])["signal"]
        )
        self.assertNotIn("Next-Sibling Memory-Site Check", delta_prompt)
        for requirement in (
            "Establish test execution on the current commit separately",
            "independent review and fresh checks on the target commits",
            "overlapping files",
            "manual conflict resolutions or interdiff files",
            "semantic interaction between target changes and branch changes",
            "even when changed file sets are disjoint",
            "Widen checks for affected shared behavior or a demonstrated coverage gap",
        ):
            self.assertIn(requirement, delta_prompt)
        self.assertIn("Return one complete ready verdict for the coordinator to record", delta_prompt)
        self.assertNotIn("Record a standard commissioned", delta_prompt)

        second_review_ref_id = _as_int(_as_dict(delta_recorded["candidate_review"])["artifact_ref_id"])
        new_base_2, new_candidate_2 = _advance_target_and_merge(
            fixture,
            base_revision=new_base,
            target_file="target_2.txt",
            target_content="second target change\n",
            extra_branch_file="manual_followup.txt",
        )
        refreshed_2 = _run_refresh_base(
            fixture,
            new_base_revision=new_base_2,
            candidate=new_candidate_2,
            prior_candidate_review_ref_id=second_review_ref_id,
        )
        self.assertEqual("committed", refreshed_2["status"], refreshed_2)
        delta_job_2, _ = _record_commissioned_ready(
            self,
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": new_candidate_2,
                "prior_candidate_review_ref_id": second_review_ref_id,
            },
            reviewer_task_id="reviewer-delta-2",
        )
        round_view_2 = _as_dict(delta_job_2["review_round"])
        self.assertEqual("diverges-from-mechanical-merge", round_view_2["branch_interdiff_status"])
        self.assertEqual(["manual_followup.txt"], round_view_2["interdiff_files"])

    def test_refresh_base_rejects_unselectable_authority_and_guides_new_base_brief_review(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authority = checkpoint.reviewed_authorities[0]
        relative, _ = authority.selector.split("#", 1)
        _, recorded = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        )
        prior_review = _as_int(_as_dict(recorded["candidate_review"])["artifact_ref_id"])
        new_base, candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file=relative,
            target_content="# Replacement heading\n\nThe reviewed heading has moved.\n",
        )
        before = fixture.store.validated_snapshot()
        rejected = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior_review
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"])
        self.assertEqual("unchanged", rejected["effect"])
        message = _as_str(rejected["message"])
        self.assertIn(authority.selector, message)
        self.assertIn(new_base, message)
        self.assertRegex(
            message,
            r"return-for-correction.*pinboard_brief_draft_export.*base_revision.*reviewed_authorities"
            r".*pinboard_brief_publish_file.*independent brief review.*rebind-attempt.*submit-review.*candidate review",
        )
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_refresh_base_rejects_illegal_siblings(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        new_base, new_candidate = _advance_target_and_merge(
            fixture, base_revision=fixture.brief.base_revision, target_file="t1.txt", target_content="t1\n"
        )
        unreviewed = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_candidate,
            prior_candidate_review_ref_id=999999,
        )
        self.assertEqual("rejected", unreviewed["status"])

        fixture_2 = self.checkpoint_fixture(candidate_form="current-head")
        _, recorded = _record_commissioned_ready(
            self, fixture_2, {"kind": "initial", "candidate_revision": fixture_2.candidate_revision}
        )
        prior_ref = _as_int(_as_dict(recorded["candidate_review"])["artifact_ref_id"])

        same_base = _run_refresh_base(
            fixture_2,
            new_base_revision=fixture_2.brief.base_revision,
            candidate=fixture_2.candidate_revision,
            prior_candidate_review_ref_id=prior_ref,
        )
        self.assertEqual("rejected", same_base["status"])

        new_base_2, new_cand_2 = _advance_target_and_merge(
            fixture_2, base_revision=fixture_2.brief.base_revision, target_file="t2.txt", target_content="t2\n"
        )
        (fixture_2.project / "dirty.txt").write_text("untracked\n", encoding="utf-8")
        dirty = _run_refresh_base(
            fixture_2,
            new_base_revision=new_base_2,
            candidate=new_cand_2,
            prior_candidate_review_ref_id=prior_ref,
        )
        self.assertEqual("rejected", dirty["status"])
        (fixture_2.project / "dirty.txt").unlink()

        wt_rejected = _run_refresh_base(
            fixture_2,
            new_base_revision=new_base_2,
            candidate="working-tree-state-sha256:" + "a" * 64,
            prior_candidate_review_ref_id=prior_ref,
        )
        self.assertEqual("rejected", wt_rejected["status"])

        orphan_base = _create_orphan_commit(fixture_2.project, "orphan-base", "orphan.txt")
        non_ancestor = _run_refresh_base(
            fixture_2,
            new_base_revision=orphan_base,
            candidate=new_cand_2,
            prior_candidate_review_ref_id=prior_ref,
        )
        self.assertEqual("rejected", non_ancestor["status"])

        ret_action = _select_project_action(fixture_2, "return-for-correction", fixture_2.brief.attempt_id)
        returned = fixture_2.call_advertised_tool(
            "pinboard_transition",
            {
                "request": {
                    "project_root": str(fixture_2.project),
                    "work_root": str(fixture_2.work),
                    "role": "project",
                    "actor_task_id": "coordinator-task",
                    "actor_host_id": "test-host",
                    "receipt": {
                        "action_id": {"kind": "return-for-correction", "subject": fixture_2.brief.attempt_id},
                        "subject_revision": _as_str(ret_action["subject_revision"]),
                    },
                    "payload": {"reason": "Need a fix before continuing."},
                }
            },
        )
        self.assertEqual("committed", returned["status"])
        active_actions = fixture_2.call_advertised_tool(
            "pinboard_actions",
            {
                "request": {
                    "project_root": str(fixture_2.project),
                    "work_root": str(fixture_2.work),
                    "role": "project",
                    "action_id": {"kind": "refresh-base", "subject": fixture_2.brief.attempt_id},
                }
            },
        )
        self.assertEqual("rejected", active_actions["status"])

    def test_refresh_base_fences_amendment_delta_and_supports_continued_completion(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        old_base = fixture.brief.base_revision

        # Record an amendment before the initial ready review, then refresh-base and verify SQLite
        # observes ActionKind.REFRESH_BASE in later_review_actions (fencing amendment-delta) and
        # recognizes the refresh-base submission for continued completion after accept-review-and-continue.
        returned = _project_transition(
            fixture,
            "return-for-correction",
            fixture.brief.attempt_id,
            {"reason": "Apply recorded amendment before base refresh."},
        )
        self.assertEqual("committed", returned["status"], returned)
        amended = _project_transition(
            fixture,
            "record-amendment",
            fixture.brief.attempt_id,
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "stale-documentation",
                "change": "Fix stale command note.",
                "reason": "Command changed.",
                "human_decision": "Yes, fix that stale note.",
            },
        )
        self.assertIn(amended["status"], ("committed", "committed-with-warning"), amended)
        submitted = _submit_candidate(fixture, fixture.candidate_revision)
        self.assertEqual("committed", submitted["status"], submitted)
        _, initial_recorded = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": fixture.candidate_revision},
            reviewer_task_id="reviewer-initial-amend",
        )
        prior_review_ref_id = _as_int(_as_dict(initial_recorded["candidate_review"])["artifact_ref_id"])

        new_base, new_candidate = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file="continued_target.txt",
            target_content="target advance for continued completion\n",
        )
        refreshed = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_candidate,
            prior_candidate_review_ref_id=prior_review_ref_id,
        )
        self.assertEqual("committed", refreshed["status"], refreshed)

        fresh_store = mcp_common.compose_store(resolve_durable_roots(fixture.project, fixture.work))
        reloaded = fresh_store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        self.assertIn(decision_models.ActionKind.REFRESH_BASE, reloaded.amendments.later_review_kinds)

        amendment_delta_rejected = self.review_result(
            fixture,
            {
                "kind": "amendment-delta",
                "candidate_revision": new_candidate,
                "prior_candidate_review_ref_id": prior_review_ref_id,
            },
        )
        self.assertEqual("rejected", amendment_delta_rejected["status"], amendment_delta_rejected)

        _, delta_recorded = _record_commissioned_ready(
            self,
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": new_candidate,
                "prior_candidate_review_ref_id": prior_review_ref_id,
            },
            reviewer_task_id="reviewer-delta-continued",
        )
        self.assertEqual("ready-reviewed", _as_dict(delta_recorded["merge_readiness"])["kind"])

        continued = _project_transition(
            fixture,
            "accept-review-and-continue",
            fixture.brief.attempt_id,
            {"candidate": new_candidate, "evidence": "Merge-delta verified; continuing to completion."},
        )
        self.assertEqual("committed", continued["status"], continued)

        completion_after_continue = fresh_store.read_completion_context(AttemptId(fixture.brief.attempt_id))
        self.assertIsNotNone(completion_after_continue)
        assert completion_after_continue is not None
        self.assertIsNotNone(completion_after_continue.continued_submission)
        assert completion_after_continue.continued_submission is not None
        self.assertEqual(
            decision_models.ActionKind.REFRESH_BASE,
            completion_after_continue.continued_submission.snapshot.receipt.action_kind,
        )
        self.assertIsNotNone(completion_after_continue.continued_submission.ready_review)

    def test_merge_delta_rejects_unmoved_base_wrong_ref_and_working_tree_candidate(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        _, recorded = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        )
        prior_ref = _as_int(_as_dict(recorded["candidate_review"])["artifact_ref_id"])

        bad_ref = self.review_result(
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": fixture.candidate_revision,
                "prior_candidate_review_ref_id": 999999,
            },
        )
        self.assertEqual("rejected", bad_ref["status"])
        self.assertEqual("ACTION_NOT_AVAILABLE", bad_ref["code"])

        (fixture.work / "attempts" / fixture.brief.attempt_id / "review.md").write_text(
            "Updated review note.\n", encoding="utf-8"
        )
        unmoved = self.review_result(
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": fixture.candidate_revision,
                "prior_candidate_review_ref_id": prior_ref,
            },
        )
        self.assertEqual("rejected", unmoved["status"])
        self.assertEqual("ACTION_NOT_AVAILABLE", unmoved["code"])
        self.assertIn("initial", _as_str(unmoved["message"]))

        # Working-tree candidate rejection on a moved base.
        wt_fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        wt_old_base = wt_fixture.brief.base_revision
        _, wt_recorded = _record_commissioned_ready(
            self, wt_fixture, {"kind": "initial", "candidate_revision": wt_fixture.candidate_revision}
        )
        wt_prior_ref = _as_int(_as_dict(wt_recorded["candidate_review"])["artifact_ref_id"])
        wt_new_base, _wt_new_head = _advance_target_and_merge(
            wt_fixture, base_revision=wt_old_base, target_file="wt_target.txt", target_content="wt\n"
        )
        self.assertEqual(
            "committed",
            _project_transition(
                wt_fixture,
                "return-for-correction",
                wt_fixture.brief.attempt_id,
                {"reason": "Rebind onto moved base with working-tree edit."},
            )["status"],
        )
        wt_rebound_brief = msgspec.structs.replace(
            wt_fixture.brief,
            artifact_revision=wt_fixture.brief.artifact_revision + 1,
            base_revision=wt_new_base,
        )
        wt_brief_ref = _publish_brief(wt_fixture, wt_rebound_brief)
        self.assertEqual(
            "committed",
            _project_transition(
                wt_fixture,
                "rebind-attempt",
                wt_fixture.brief.attempt_id,
                {
                    "branch": wt_fixture.brief.branch,
                    "base_revision": wt_new_base,
                    "brief_artifact_ref_id": wt_brief_ref,
                },
            )["status"],
        )
        (wt_fixture.project / "wt_target.txt").write_text("wt dirty edit\n", encoding="utf-8")
        _git(wt_fixture.project, "reset", "--soft", wt_new_base)
        observed_submittable = wt_fixture.call_advertised_tool(
            "pinboard_candidate_observe",
            {
                "project_root": str(wt_fixture.project),
                "work_root": str(wt_fixture.work),
                "attempt_id": wt_fixture.brief.attempt_id,
            },
        )
        wt_submittable_candidate = _as_str(observed_submittable["candidate"])
        self.assertTrue(wt_submittable_candidate.startswith("working-tree-state-sha256:"), wt_submittable_candidate)
        self.assertEqual("committed", _submit_candidate(wt_fixture, wt_submittable_candidate)["status"])
        wt_rejected = self.review_result(
            wt_fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": wt_submittable_candidate,
                "prior_candidate_review_ref_id": wt_prior_ref,
            },
        )
        self.assertEqual("rejected", wt_rejected["status"], wt_rejected)
        self.assertEqual("ACTION_NOT_AVAILABLE", wt_rejected["code"])
        self.assertIn("initial", _as_str(wt_rejected["message"]))

    def test_merge_delta_rejects_scope_change_and_non_ancestor_base(self) -> None:
        # Scope-changed / cross-checkpoint brief rejection.
        scope_fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        scope_old_base = scope_fixture.brief.base_revision
        _, scope_recorded = _record_commissioned_ready(
            self, scope_fixture, {"kind": "initial", "candidate_revision": scope_fixture.candidate_revision}
        )
        scope_prior_ref = _as_int(_as_dict(scope_recorded["candidate_review"])["artifact_ref_id"])
        scope_new_base, scope_new_head = _advance_target_and_merge(
            scope_fixture, base_revision=scope_old_base, target_file="scope_target.txt", target_content="scope\n"
        )
        self.assertEqual(
            "committed",
            _project_transition(
                scope_fixture,
                "return-for-correction",
                scope_fixture.brief.attempt_id,
                {"reason": "Change brief scope."},
            )["status"],
        )
        altered_brief = msgspec.structs.replace(
            scope_fixture.brief,
            artifact_revision=scope_fixture.brief.artifact_revision + 1,
            base_revision=scope_new_base,
            title="Altered scope title",
        )
        altered_brief_ref = _publish_brief(scope_fixture, altered_brief)
        self.assertEqual(
            "committed",
            _project_transition(
                scope_fixture,
                "rebind-attempt",
                scope_fixture.brief.attempt_id,
                {
                    "branch": scope_fixture.brief.branch,
                    "base_revision": scope_new_base,
                    "brief_artifact_ref_id": altered_brief_ref,
                },
            )["status"],
        )
        self.assertEqual("committed", _submit_candidate(scope_fixture, scope_new_head)["status"])
        scope_rejected = self.review_result(
            scope_fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": scope_new_head,
                "prior_candidate_review_ref_id": scope_prior_ref,
            },
        )
        self.assertEqual("rejected", scope_rejected["status"], scope_rejected)
        self.assertEqual("ACTION_NOT_AVAILABLE", scope_rejected["code"])
        self.assertIn("initial", _as_str(scope_rejected["message"]))

        # Non-ancestor base rejection in merge-delta.
        non_anc_fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        _, non_anc_recorded = _record_commissioned_ready(
            self, non_anc_fixture, {"kind": "initial", "candidate_revision": non_anc_fixture.candidate_revision}
        )
        non_anc_prior_ref = _as_int(_as_dict(non_anc_recorded["candidate_review"])["artifact_ref_id"])
        orphan_base = _create_orphan_commit(non_anc_fixture.project, "orphan-delta-base", "orphan_delta.txt")
        self.assertEqual(
            "committed",
            _project_transition(
                non_anc_fixture,
                "return-for-correction",
                non_anc_fixture.brief.attempt_id,
                {"reason": "Rebind onto unrelated base."},
            )["status"],
        )
        orphan_brief = msgspec.structs.replace(
            non_anc_fixture.brief,
            artifact_revision=non_anc_fixture.brief.artifact_revision + 1,
            base_revision=orphan_base,
        )
        orphan_brief_ref = _publish_brief(non_anc_fixture, orphan_brief)
        self.assertEqual(
            "committed",
            _project_transition(
                non_anc_fixture,
                "rebind-attempt",
                non_anc_fixture.brief.attempt_id,
                {
                    "branch": non_anc_fixture.brief.branch,
                    "base_revision": orphan_base,
                    "brief_artifact_ref_id": orphan_brief_ref,
                },
            )["status"],
        )
        self.assertEqual("committed", _submit_candidate(non_anc_fixture, non_anc_fixture.candidate_revision)["status"])
        non_anc_rejected = self.review_result(
            non_anc_fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": non_anc_fixture.candidate_revision,
                "prior_candidate_review_ref_id": non_anc_prior_ref,
            },
        )
        self.assertEqual("rejected", non_anc_rejected["status"], non_anc_rejected)
        self.assertEqual("ACTION_NOT_AVAILABLE", non_anc_rejected["code"])
        self.assertIn("initial", _as_str(non_anc_rejected["message"]))


if __name__ == "__main__":
    unittest.main()
