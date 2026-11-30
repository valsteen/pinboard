"""Tests for ReviewVerificationPacket, ActionKind.REFRESH_BASE, and kind:'merge-delta' review (Option A)."""

import hashlib
import json
import subprocess
import unittest
from pathlib import Path

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.application import query_models
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import common as mcp_common
from pinboard.mcp.contracts import JsonValue
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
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


def _run_refresh_base(
    fixture: CheckpointFixture,
    *,
    new_base_revision: str,
    candidate: str,
    prior_candidate_review_ref_id: int,
) -> JsonObject:
    action = _select_project_action(fixture, "refresh-base", fixture.brief.attempt_id)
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
                    "action_id": {"kind": "refresh-base", "subject": fixture.brief.attempt_id},
                    "subject_revision": _as_str(action["subject_revision"]),
                },
                "payload": {
                    "new_base_revision": new_base_revision,
                    "candidate": candidate,
                    "prior_candidate_review_ref_id": prior_candidate_review_ref_id,
                },
            }
        },
    )


class MergeDeltaAndRefreshBaseTest(CheckpointPackageSupport):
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

        prompt_path = fixture.work / _as_str(_as_dict(job["prompt_reference"])["selector"])
        prompt_text = prompt_path.read_text(encoding="utf-8")
        self.assertIn("Pre-verified ReviewVerificationPacket", prompt_text)
        self.assertIn(diff_sha, prompt_text)
        self.assertIn("matches_candidate=true", prompt_text)

    def test_refresh_base_persists_reloads_and_powers_disjoint_and_diverged_merge_delta_reviews(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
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

    def test_refresh_base_rejects_illegal_siblings(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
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

        fixture_2 = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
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

    def test_merge_delta_rejects_unmoved_base_wrong_ref_and_working_tree_candidate(self) -> None:
        wt_fixture = self.checkpoint_fixture(candidate_form="working-tree", review_condition="missing")
        _, wt_recorded = _record_commissioned_ready(
            self, wt_fixture, {"kind": "initial", "candidate_revision": wt_fixture.candidate_revision}
        )
        wt_ref = _as_int(_as_dict(wt_recorded["candidate_review"])["artifact_ref_id"])
        bad_ref = self.review_result(
            self.checkpoint_fixture(candidate_form="current-head", review_condition="missing"),
            {
                "kind": "merge-delta",
                "candidate_revision": wt_fixture.candidate_revision,
                "prior_candidate_review_ref_id": 999999,
            },
        )
        self.assertEqual("rejected", bad_ref["status"])

        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        _, recorded = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        )
        prior_ref = _as_int(_as_dict(recorded["candidate_review"])["artifact_ref_id"])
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
        self.assertGreater(wt_ref, 0)


if __name__ == "__main__":
    unittest.main()
