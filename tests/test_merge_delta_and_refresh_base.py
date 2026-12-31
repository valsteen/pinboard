"""Tests for ReviewVerificationPacket, ActionKind.REFRESH_BASE, and kind:'merge-delta' review (Option A)."""

import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.models import ViewRefreshResult, ViewWarning
from pinboard.adapters.sqlite import artifacts as sqlite_artifacts
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import base_advances, candidate_snapshots, query_models, stored_state, work_brief_models
from pinboard.application.diff_shape import DiffShapeElevated, RetouchHistoryObserved, RetouchSource
from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import contracts, mutation_operations
from pinboard.mcp.contracts import JsonValue, ReviewJobReady, ReviewJobReadyUnchanged
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import (
    inspect_state,
)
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


_ENUMERATION_RULE = (
    "enumerate every matching site on the touched seam across the diff and the owning module in this one verdict, "
    "with file and symbol for each"
)
_DELTA_SEAM_SWEEP = "is itself a demonstrated coverage gap that permits a sweep of that seam only"


def _read_bound_prompt(fixture: CheckpointFixture, candidate: str, job: JsonObject) -> str:
    wire = msgspec.json.encode(job)
    if job["schema"] == "pinboard-mcp-review-job-result/v5":
        if job["state_changed"] is True:
            msgspec.json.decode(wire, type=contracts.ReviewJobWithBaseContext)
        else:
            msgspec.json.decode(wire, type=contracts.ReviewJobWithBaseContextUnchanged)
    elif job["state_changed"] is True:
        msgspec.json.decode(wire, type=ReviewJobReady)
    else:
        msgspec.json.decode(wire, type=ReviewJobReadyUnchanged)
    prompt_reference = _as_dict(job["prompt_reference"])
    prompt = read_artifact_bytes(fixture.work, _as_str(prompt_reference["selector"]))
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
    target = (
        fixture.work.parent if fixture.brief.checkout_selection == work_models.CheckoutSelection.ISOLATED else project
    )
    _git(target, "checkout", "-B", "target-main", base_revision)
    (target / target_file).write_text(target_content, encoding="utf-8")
    _git(target, "add", target_file)
    _git(target, "commit", "-m", f"advance target: {target_file}")
    new_base = _git(target, "rev-parse", "HEAD")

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


def _seed_other_attempt_history(fixture: CheckpointFixture, receipt: int, action_kind: str) -> None:
    """Add an unrelated review event to the disposable ledger fixture."""
    with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
        connection.execute("UPDATE project_meta SET revision = revision + 1 WHERE singleton = 1")
        connection.execute(
            """
            INSERT INTO transition_history(
                project_revision, action_id, action_kind, subject_id, artifact_ref_id, artifact_kind, authorization_kind,
                actor_task_id, actor_host_id, input_schema, input_json, outcome_schema, outcome_json, committed_at
            )
            SELECT (SELECT revision FROM project_meta WHERE singleton = 1), ?,
                   action_kind, 'work-c-1', artifact_ref_id, artifact_kind, authorization_kind, actor_task_id, actor_host_id,
                   input_schema, input_json, outcome_schema, outcome_json, committed_at
            FROM transition_history WHERE history_id = ?
            """,
            (f"{action_kind}:work-c-1", receipt),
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


def _rebind_brief(fixture: CheckpointFixture, replacement: work_brief_models.AcceptedBrief) -> JsonObject:
    return _project_transition(
        fixture,
        "rebind-attempt",
        replacement.attempt_id,
        {
            "branch": replacement.branch,
            "base_revision": replacement.base_revision,
            "brief_artifact_ref_id": _publish_brief(fixture, replacement),
        },
    )


def _use_opaque_rebind_history(fixture: CheckpointFixture, history_id: JsonValue) -> None:
    with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
        connection.execute(
            "UPDATE transition_history SET input_schema = 'decision/v1', input_json = '{}' WHERE history_id = ?",
            (_as_int(history_id),),
        )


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
    def assert_refreshed_attempt(self, fixture: CheckpointFixture, new_base: str, new_candidate: str) -> None:
        store = mcp_common.compose_store(resolve_durable_roots(fixture.project, fixture.work))
        with store.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot:
            facts = snapshot.read_review_job_context(AttemptId(fixture.brief.attempt_id), None, None, None, None)
        assert facts is not None
        reloaded = facts.attempt
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        self.assertEqual("review", reloaded.state.value)
        self.assertEqual(new_base, reloaded.base_revision)
        self.assertEqual(new_candidate, reloaded.candidate_revision)
        self.assertEqual(fixture.brief.artifact_revision + 1, reloaded.brief_reference.revision)
        refreshed_brief = json.loads(
            read_artifact_bytes(fixture.work, reloaded.brief_reference.selector).decode("utf-8")
        )
        self.assertEqual(new_base, refreshed_brief["base_revision"])
        self.assertEqual(fixture.brief.artifact_revision + 1, refreshed_brief["artifact_revision"])
        self.assertEqual(fixture.brief.title, refreshed_brief["title"])
        context = facts.candidate_snapshot
        assert context is not None
        encoded = read_artifact_bytes(fixture.work, context.reference.selector)
        evidence = candidate_snapshots.verify_candidate_snapshot_context(context, new_candidate, encoded)
        receipt = base_advances.decode_refresh_receipt(evidence.receipt.input_payload)
        drifted = msgspec.structs.replace(receipt, accepted_base_revision=new_candidate)
        drifted_payload = work_models.CanonicalJson(msgspec.json.encode(drifted, order="sorted"))
        wrong_base = replace(context, receipt=replace(evidence.receipt, input_payload=drifted_payload))
        with self.assertRaisesRegex(ValueError, "accepted base"):
            candidate_snapshots.verify_candidate_snapshot_context(wrong_base, new_candidate, encoded)

    def test_base_rebind_before_first_submission_survives_same_base_rebind_and_reaches_each_runtime(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        old_base = fixture.brief.base_revision
        new_base, candidate = _advance_target_and_merge(
            fixture, base_revision=old_base, target_file="clean_target.txt", target_content="new target behavior\n"
        )
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=new_base)
        replacement_ref = _publish_brief(fixture, replacement)
        rebind: JsonObject = {
            "branch": replacement.branch,
            "base_revision": new_base,
            "brief_artifact_ref_id": replacement_ref,
        }
        rejected = _project_transition(
            fixture, "rebind-attempt", replacement.attempt_id, rebind | {"base_revision": old_base}
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertNotIn("base_advance", rejected)
        unavailable = contracts.TransitionItemStatusUnavailable(
            "work-a", str(fixture.work), "ITEM_STATUS_UNAVAILABLE", "Status unavailable.", "Read status again."
        )
        with patch.object(mutation_operations, "_committed_item_status", return_value=unavailable):
            rebound = _project_transition(fixture, "rebind-attempt", replacement.attempt_id, rebind)
        self.assertEqual("committed-with-warning", rebound["status"], rebound)
        self.assertEqual("pinboard-mcp-transition-result/v2", rebound["schema"])
        self.assertEqual("unavailable", _as_dict(rebound["item_status"])["status"])
        advance = {
            "kind": "base-advance",
            "source": "rebind-attempt",
            "previous_base_revision": old_base,
            "accepted_base_revision": new_base,
        }
        self.assertEqual(advance, rebound["base_advance"])
        abridged = _git(fixture.project, "rev-parse", "--short=14", new_base)
        later = msgspec.structs.replace(replacement, artifact_revision=3, base_revision=abridged)
        unchanged = _project_transition(
            fixture,
            "rebind-attempt",
            replacement.attempt_id,
            rebind | {"base_revision": abridged, "brief_artifact_ref_id": _publish_brief(fixture, later)},
        )
        self.assertEqual("committed", unchanged["status"], unchanged)
        self.assertEqual("pinboard-mcp-transition-result/v1", unchanged["schema"])
        self.assertNotIn("base_advance", unchanged)
        self.assertNotIn("Product-Gap and No-Op Exclusion", _as_str(unchanged["continuation"]))
        reloaded = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        receipt = next(
            receipt for receipt in reloaded.transition_receipts if receipt.history_id == rebound["history_id"]
        )
        self.assertEqual("pinboard-rebind-attempt/v1", receipt.input_schema)
        (alias_receipt,) = (
            value for value in reloaded.transition_receipts if value.history_id == unchanged["history_id"]
        )
        alias_binding = base_advances.decode_rebind_receipt(alias_receipt.input_payload)
        self.assertEqual(
            (new_base, abridged), (alias_binding.previous_base_revision, alias_binding.accepted_base_revision)
        )
        self.assertEqual(work_models.BaseCommitIds(new_base, new_base), alias_binding.commit_ids)
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        for runtime in ("codex", "claude-code", "antigravity"):
            with self.subTest(runtime=runtime):
                job = self.review_result(
                    fixture, {"kind": "initial", "candidate_revision": candidate, "runtime": runtime}
                )
                self.assertEqual("ready", job["status"], job)
                self.assertEqual(advance, job["base_context"])
                prompt = _read_bound_prompt(fixture, candidate, job)
                self.assertEqual(1, prompt.count("Product-Gap and No-Op Exclusion Audit"))
                self.assertIn("even after a clean merge on disjoint paths", prompt)

        self.assert_rebind_history_links_by_commit(fixture, receipt, alias_receipt)

    def assert_rebind_history_links_by_commit(
        self,
        fixture: CheckpointFixture,
        receipt: stored_state.StoredTransitionReceipt,
        alias_receipt: stored_state.StoredTransitionReceipt,
    ) -> None:
        # A historical same-commit link can name the previous commit with another spelling.
        alias_binding = base_advances.decode_rebind_receipt(alias_receipt.input_payload)
        differently_spelled = msgspec.structs.replace(
            alias_binding, previous_base_revision=alias_binding.accepted_base_revision
        )
        self.replace_rebind_evidence(fixture, alias_receipt.history_id, differently_spelled)
        binding = base_advances.decode_rebind_receipt(receipt.input_payload)
        commits = binding.commit_ids
        assert commits is not None and commits.previous is not None
        store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        with store.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot:
            facts = snapshot.read_review_job_context(AttemptId(fixture.brief.attempt_id), None, None, None, None)
            assert facts is not None
            self.assertEqual(
                base_advances.BaseAdvance("rebind-attempt", commits.previous, commits.accepted), facts.base_context
            )

        # Use a symbolic accepted spelling with no stable commit ID. A broken historical link requires an audit.
        self.replace_rebind_evidence(
            fixture,
            receipt.history_id,
            msgspec.structs.replace(binding, accepted_base_revision="prior-target", commit_ids=None),
        )
        with store.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot:
            facts = snapshot.read_review_job_context(AttemptId(fixture.brief.attempt_id), None, None, None, None)
            assert facts is not None
            self.assertEqual(
                base_advances.HistoricalBaseReconciliation("rebind-attempt", receipt.history_id), facts.base_context
            )

    def test_partial_rebind_evidence_binds_the_new_alias_without_inventing_its_predecessor(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        old_base = fixture.brief.base_revision
        _git(fixture.project, "branch", "old-base", old_base)
        old_brief = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision="old-base")
        previous = _rebind_brief(fixture, old_brief)
        self.assertEqual("committed", previous["status"], previous)
        _use_opaque_rebind_history(fixture, previous["history_id"])

        first_base, _ = _advance_target_and_merge(
            fixture, base_revision=old_base, target_file="first.txt", target_content="first\n"
        )
        _git(fixture.project, "branch", "next-base", first_base)
        replacement = msgspec.structs.replace(old_brief, artifact_revision=3, base_revision="next-base")
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertNotIn("base_advance", rebound)
        self.assertIn("does not establish both base commits", _as_str(rebound["continuation"]))

        second_base, _ = _advance_target_and_merge(
            fixture, base_revision=first_base, target_file="second.txt", target_content="second\n"
        )
        _git(fixture.project, "branch", "-f", "next-base", second_base)
        latest = _rebind_brief(fixture, msgspec.structs.replace(replacement, artifact_revision=4))
        self.assertEqual("committed", latest["status"], latest)
        self.assertEqual(
            {
                "kind": "base-advance",
                "source": "rebind-attempt",
                "previous_base_revision": first_base,
                "accepted_base_revision": second_base,
            },
            latest["base_advance"],
        )

    def replace_rebind_evidence(
        self, fixture: CheckpointFixture, history_id: HistoryId, binding: base_advances.RebindReceipt
    ) -> None:
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET input_json = ? WHERE history_id = ?",
                (msgspec.json.encode(binding, order="sorted").decode(), history_id),
            )

    def assert_shallow_rebind_rejects_mixed_id_widths(
        self, fixture: CheckpointFixture, history_id: HistoryId, binding: base_advances.RebindReceipt
    ) -> None:
        commits = binding.commit_ids
        assert commits is not None
        wrong_width = "a" * (64 if len(commits.accepted) == 40 else 40)
        invalid = msgspec.structs.replace(binding, commit_ids=work_models.BaseCommitIds(wrong_width, commits.accepted))
        self.replace_rebind_evidence(fixture, history_id, invalid)
        code, output, _ = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(10, code)
        self.assertIn("full commit IDs have different widths", output)
        store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        with (
            store.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot,
            self.assertRaisesRegex(StorageError, "invalid typed evidence"),
        ):
            snapshot.read_review_job_context(AttemptId(fixture.brief.attempt_id), None, None, None, None)

    def shallow_candidate_checkout(
        self, fixture: CheckpointFixture, old_base: str, new_base: str, candidate: str
    ) -> Path:
        shallow = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _git(shallow, "clone", "--depth=2", "--branch", fixture.brief.branch, fixture.project.as_uri(), ".")
        self.assertEqual("true", _git(shallow, "rev-parse", "--is-shallow-repository"))
        self.assertEqual(candidate, _git(shallow, "rev-parse", "HEAD"))
        self.assertEqual(new_base, _git(shallow, "rev-parse", f"{new_base}^{{commit}}"))
        with self.assertRaises(subprocess.CalledProcessError):
            _git(shallow, "cat-file", "-e", f"{old_base}^{{commit}}")
        return shallow

    def assert_reopened_rebind_export(
        self, fixture: CheckpointFixture, receipt: stored_state.StoredTransitionReceipt
    ) -> None:
        exported = self.run_json_cli(*fixture.common, "export")
        (exported_receipt,) = (
            row
            for row in map(_as_dict, self.json_array(exported["transitions"]))
            if row["history_id"] == receipt.history_id
        )
        self.assertEqual(receipt.input_schema, exported_receipt["input_schema"])
        self.assertEqual(json.loads(bytes(receipt.input_payload)), exported_receipt["input"])

    def test_shallow_rebind_uses_recorded_commits_and_preserves_opaque_history(self) -> None:
        _, old_base = self._checkpoint_template()
        for previous, opaque in (
            (old_base, False),
            (old_base.upper(), False),
            (old_base[:14], False),
            ("previous-base", False),
            (old_base[:14], True),
            ("previous-base", True),
        ):
            with self.subTest(previous=previous, opaque=opaque):
                fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
                if previous == "previous-base":
                    _git(fixture.project, "branch", previous, old_base)
                binding_brief = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=previous)
                same_commit = _rebind_brief(fixture, binding_brief)
                self.assertEqual("committed", same_commit["status"], same_commit)
                self.assertNotIn("base_advance", same_commit)
                if opaque:
                    _use_opaque_rebind_history(fixture, same_commit["history_id"])
                fixture = replace(fixture, brief=binding_brief)
                new_base, candidate = _advance_target_and_merge(
                    fixture, base_revision=old_base, target_file="clean_target.txt", target_content="target behavior\n"
                )
                shallow = self.shallow_candidate_checkout(fixture, old_base, new_base, candidate)
                fixture = replace(fixture, project=shallow)
                replacement = msgspec.structs.replace(fixture.brief, artifact_revision=3, base_revision=new_base)
                rebound = _rebind_brief(fixture, replacement)
                self.assertEqual("committed", rebound["status"], rebound)
                reopened = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
                (receipt,) = (
                    value for value in reopened.transition_receipts if value.history_id == rebound["history_id"]
                )
                self.assertEqual("pinboard-rebind-attempt/v1", receipt.input_schema)
                binding = base_advances.decode_rebind_receipt(receipt.input_payload)
                if not opaque:
                    self.assertEqual("pinboard-mcp-transition-result/v2", rebound["schema"])
                    self.assertEqual(previous, binding.previous_base_revision)
                    self.assertEqual(work_models.BaseCommitIds(old_base, new_base), binding.commit_ids)
                    context = {
                        "kind": "base-advance",
                        "source": "rebind-attempt",
                        "previous_base_revision": old_base,
                        "accepted_base_revision": new_base,
                    }
                    self.assertEqual(context, rebound["base_advance"])
                else:
                    self.assertNotIn("base_advance", rebound)
                    self.assertIn("Product-Gap and No-Op Exclusion", _as_str(rebound["continuation"]))
                    self.assertEqual(work_models.BaseCommitIds(None, new_base), binding.commit_ids)
                    context = {
                        "kind": "historical-base-reconciliation",
                        "source": "rebind-attempt",
                        "history_id": rebound["history_id"],
                    }
                self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
                self.assert_reopened_rebind_export(fixture, receipt)
                self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
                job = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
                self.assertEqual("ready", job["status"], job)
                self.assertEqual(context, job["base_context"])
                prompt = _read_bound_prompt(fixture, candidate, job)
                self.assertEqual(1, prompt.count("Product-Gap and No-Op Exclusion Audit"))
                if not opaque:
                    self.assertIn(old_base, prompt)
                    self.assertIn(new_base, prompt)
                else:
                    self.assertIn("does not identify both bases", prompt)

                if previous == old_base:
                    self.assert_shallow_rebind_rejects_mixed_id_widths(fixture, receipt.history_id, binding)

    def test_ordinary_review_ignores_unbound_brief_but_audits_historical_rebind_without_a_base_pair(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        base = fixture.brief.base_revision
        abridged = _git(fixture.project, "rev-parse", "--short=14", base)
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=abridged)
        rebound = _project_transition(
            fixture,
            "rebind-attempt",
            replacement.attempt_id,
            {
                "branch": replacement.branch,
                "base_revision": abridged,
                "brief_artifact_ref_id": _publish_brief(fixture, replacement),
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertNotIn("base_advance", rebound)
        _publish_brief(
            fixture, msgspec.structs.replace(replacement, artifact_revision=3, base_revision=fixture.candidate_revision)
        )
        candidate = fixture.candidate_revision
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        choice: JsonObject = {"kind": "initial", "candidate_revision": candidate}
        ordinary = self.review_result(fixture, choice)
        self.assertEqual("pinboard-mcp-review-job-result/v4", ordinary["schema"])
        self.assertNotIn("base_context", ordinary)
        self.assertNotIn("Product-Gap and No-Op Exclusion Audit", _read_bound_prompt(fixture, candidate, ordinary))
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET input_schema = 'decision/v1', input_json = '{}' WHERE history_id = ?",
                (rebound["history_id"],),
            )
        historical = self.review_result(fixture, choice)
        self.assertEqual(
            {"kind": "historical-base-reconciliation", "source": "rebind-attempt", "history_id": rebound["history_id"]},
            historical["base_context"],
        )
        prompt = _read_bound_prompt(fixture, candidate, historical)
        self.assertIn("Product-Gap and No-Op Exclusion Audit", prompt)
        self.assertIn("does not identify both bases", prompt)

    def test_amendment_delta_uses_ready_review_that_covered_the_rebound_base(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        new_base, candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="target_change.txt",
            target_content="new target behavior\n",
        )
        abridged = _git(fixture.project, "rev-parse", "--short=14", new_base)
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=abridged)
        rebound = _project_transition(
            fixture,
            "rebind-attempt",
            replacement.attempt_id,
            {
                "branch": replacement.branch,
                "base_revision": abridged,
                "brief_artifact_ref_id": _publish_brief(fixture, replacement),
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        full_review, ready = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": candidate}
        )
        self.assertIn("Product-Gap and No-Op Exclusion Audit", _read_bound_prompt(fixture, candidate, full_review))
        refused = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=candidate,
            prior_candidate_review_ref_id=_as_int(_as_dict(ready["candidate_review"])["artifact_ref_id"]),
        )
        self.assertEqual("rejected", refused["status"], refused)
        self.assertIn("distinct from the current base commit", _as_str(refused["message"]))
        self.assertNotIn("base_advance", refused)
        amendment = _project_transition(
            fixture,
            "record-amendment",
            replacement.attempt_id,
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "stale-documentation",
                "change": "Correct the documented command.",
                "reason": "The example refers to the previous command.",
                "human_decision": "Correct this example.",
            },
        )
        self.assertEqual("committed", amendment["status"], amendment)
        (fixture.project / "commands.md").write_text("Run the updated command.\n", encoding="utf-8")
        _git(fixture.project, "add", "commands.md")
        _git(fixture.project, "commit", "-m", "Correct command documentation")
        amended_head = _git(fixture.project, "rev-parse", "HEAD")
        self.assertEqual("committed", _submit_candidate(fixture, amended_head)["status"])
        delta = self.review_result(fixture, {"kind": "amendment-delta", "candidate_revision": amended_head})
        self.assertEqual("ready", delta["status"], delta)
        round_view = _as_dict(delta["review_round"])
        self.assertEqual(("amendment-delta", candidate), (round_view["kind"], round_view["reviewed_candidate"]))
        self.assertNotIn("base_context", delta)
        prompt = _read_bound_prompt(fixture, amended_head, delta)
        self.assertIn(_ENUMERATION_RULE, prompt)
        self.assertIn(_DELTA_SEAM_SWEEP, prompt)
        self.assertIn("recorded amendment classes and actual diff", prompt)
        self.assertNotIn("Product-Gap and No-Op Exclusion Audit", prompt)

    def test_refresh_base_rolls_back_new_brief_when_snapshot_storage_fails(self) -> None:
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
        before = inspect_state(SQLiteWorkStore(database))
        insert_blob = sqlite_artifacts.insert_blob

        def fail_snapshot(
            connection: sqlite3.Connection,
            artifact_ref_id: ArtifactRefId,
            reference: ArtifactIdentity,
            content: bytes,
        ) -> None:
            if reference.kind == work_models.ArtifactKind.EVIDENCE:
                raise StorageError(StorageErrorCode.BUSY, "Snapshot write is contended.", retryable=True)
            insert_blob(connection, artifact_ref_id, reference, content)

        with patch.object(sqlite_artifacts, "insert_blob", side_effect=fail_snapshot):
            failure = _run_refresh_base(
                fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior_review
            )
        self.assertEqual("infrastructure-failure", failure["status"], failure)
        self.assertEqual("STORAGE_BUSY", failure["code"])
        self.assertEqual("retry-same-input", failure["retry"])
        self.assertEqual([], failure["changed_surfaces"])
        self.assertFalse((fixture.work / selector).exists())
        self.assertEqual(before, inspect_state(SQLiteWorkStore(database)))
        recovered = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior_review
        )
        self.assertEqual("committed", recovered["status"], recovered)
        self.assertEqual(new_base, json.loads(read_artifact_bytes(fixture.work, selector))["base_revision"])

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

        self.assertEqual("pinboard-mcp-review-job-result/v4", job["schema"])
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
                "retouch_history": {"kind": "observed", "source": "commits", "hotspots": []},
                "round_delta": None,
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
        self.assertIn("Apply accepted non_scope and each declared best-effort heuristic's boundary.", prompt_text)
        self.assertIn(_ENUMERATION_RULE, prompt_text)
        self.assertNotIn("Next-Sibling Memory-Site Check", prompt_text)

    def test_first_working_tree_review_has_unavailable_history(self) -> None:
        fixture = self.checkpoint_fixture(review_condition="missing")
        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("ready", job["status"], job)
        shape = _as_dict(_as_dict(job["verification_packet"])["diff_shape"])
        self.assertEqual({"kind": "quiet"}, shape["signal"])
        self.assertEqual({"kind": "unavailable"}, shape["retouch_history"])
        self.assertIsNone(shape["round_delta"])
        self.assertEqual(0, shape["correction_return_count"])
        prompt = _read_bound_prompt(fixture, fixture.candidate_revision, job)
        self.assertNotIn("Next-Sibling Memory-Site Check", prompt)

    def test_current_review_packet_counts_returns_and_commit_retouches_across_corrections(self) -> None:
        split_base = "first\n" + "middle\n" * 20 + "last\n"
        simple_paths = tuple(f"pkg/file-{number}.txt" for number in range(4))
        fixture = self.checkpoint_fixture(
            candidate_form="current-head",
            review_condition="missing",
            base_files=(*((path, "original\n") for path in simple_paths), ("pkg/split.txt", split_base)),
        )
        for return_count, label in enumerate(("second candidate", "third candidate"), start=1):
            payload: JsonObject = {"reason": f"Resolve finding {return_count}."}
            if return_count == 2:
                payload["consolidation_decision"] = {
                    "kind": "patch-forward",
                    "reason": f"Separate finding {return_count} for packet count test.",
                }
            returned = _project_transition(
                fixture,
                "return-for-correction",
                fixture.brief.attempt_id,
                payload,
            )
            self.assertEqual("committed", returned["status"], returned)
            history_id = _as_int(returned["history_id"])
            if return_count == 1:
                _seed_other_attempt_history(fixture, history_id, "return-for-correction")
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
            retouch_history = {
                "kind": "observed",
                "source": "commits",
                "hotspots": [{"path": "tracked.txt", "touch_count": return_count + 1}],
            }
            self.assertEqual(retouch_history, shape["retouch_history"])
            prompt = _read_bound_prompt(fixture, candidate, job)
            if return_count == 1:
                self.assertEqual({"kind": "quiet"}, shape["signal"])
                self.assertEqual(["tracked.txt"], packet["changed_files"])
                self.assertEqual(
                    {"newly_added_files": [], "modified_files": ["tracked.txt"], "delta_directory_clusters": []},
                    shape["round_delta"],
                )
                self.assertIn("Correction delta (path appearances and +/- text-body changes)", prompt)
                self.assertNotIn("Next-Sibling Memory-Site Check", prompt)
                continue
            self.assertEqual([*simple_paths, "pkg/split.txt", "tracked.txt"], packet["changed_files"])
            self.assertEqual(
                {
                    "signal": {
                        "kind": "elevated",
                        "triggers": [
                            "same-directory-fanout",
                            "commit-retouch-churn",
                            "repeated-correction-returns",
                            "correction-delta-expansion",
                        ],
                    },
                    "changed_file_count": 6,
                    "total_hunks": 7,
                    "total_added_lines": 7,
                    "total_deleted_lines": 7,
                    "correction_return_count": 2,
                    "directory_clusters": [{"directory": "pkg", "changed_file_count": 5}],
                    "scattered_files": [{"path": "pkg/split.txt", "hunk_count": 2}],
                    "retouch_history": retouch_history,
                    "round_delta": {
                        "newly_added_files": [*simple_paths, "pkg/split.txt"],
                        "modified_files": ["tracked.txt"],
                        "delta_directory_clusters": [{"directory": "pkg", "changed_file_count": 5}],
                    },
                },
                shape,
            )
            self.assertIn("Elevated diff shape (same-directory-fanout, commit-retouch-churn", prompt)
            self.assertIn("'tracked.txt' was touched in 3 commits", prompt)
            self.assertIn("Next-Sibling Memory-Site Check", prompt)

    def test_working_tree_correction_distinguishes_text_delta_from_exact_binary_patch(self) -> None:
        fixture = self.checkpoint_fixture(
            review_condition="missing",
            base_files=(("pkg/binary.dat", "\0base"), ("pkg/edit.txt", "base\n"), ("pkg/new.txt", "base\n")),
        )
        self.return_for_correction(fixture, "First repair.", "first")
        (fixture.project / "pkg/binary.dat").write_bytes(b"\0first")
        (fixture.project / "pkg/edit.txt").write_text("first\n")
        prior = self.submit_review(fixture, "first", "worker-first")
        prior_job = self.review_result(fixture, {"kind": "initial", "candidate_revision": prior})
        prior_snapshot_path = fixture.work / _as_str(_as_dict(prior_job["candidate_recovery"])["selector"])
        prior_snapshot = candidate_snapshots.decode_candidate_snapshot(
            read_artifact_bytes(fixture.work, _as_str(_as_dict(prior_job["candidate_recovery"])["selector"]))
        )
        history_id = self.return_for_correction(
            fixture,
            "Widen the repair.",
            "second",
            consolidation_decision={"kind": "patch-forward", "reason": "Testing binary delta patch shape."},
        )

        review_bytes = f"Candidate: {fixture.candidate_revision}\nFinding: independently recorded.\n".encode()
        (fixture.work / "attempts" / fixture.brief.attempt_id / "review.md").write_bytes(review_bytes)
        (fixture.project / "pkg/binary.dat").write_bytes(b"\0second")
        (fixture.project / "pkg/edit.txt").write_text("second\n")
        (fixture.project / "pkg/new.txt").write_text("also changed\n")
        candidate = self.submit_review(fixture, "second", "worker-second")
        choice: JsonObject = {
            "kind": "correction",
            "candidate_revision": candidate,
            "correction_history_id": history_id,
        }
        job = self.review_result(fixture, choice)
        self.assertEqual("ready", job["status"], job)
        wire = msgspec.json.decode(msgspec.json.encode(job), type=ReviewJobReady)
        shape = wire.verification_packet.diff_shape
        self.assertIsInstance(shape.signal, DiffShapeElevated)
        self.assertIsInstance(shape.retouch_history, RetouchHistoryObserved)
        assert isinstance(shape.retouch_history, RetouchHistoryObserved)
        self.assertEqual(RetouchSource.SUBMISSIONS, shape.retouch_history.source)
        self.assertEqual(
            [("tracked.txt", 3), ("pkg/edit.txt", 2)],
            [(hotspot.path, hotspot.touch_count) for hotspot in shape.retouch_history.hotspots],
        )
        delta = shape.round_delta
        assert delta is not None
        self.assertEqual(("pkg/new.txt",), delta.newly_added_files)
        self.assertEqual(("pkg/edit.txt", "tracked.txt"), delta.modified_files)
        self.assertIn("pkg/binary.dat", wire.verification_packet.changed_files)
        self.assertEqual(prior, _as_dict(job["review_round"])["candidate_revision"])
        self.assertEqual(hashlib.sha256(review_bytes).hexdigest(), _as_dict(job["review_round"])["review_sha256"])

        current_snapshot = candidate_snapshots.decode_candidate_snapshot(
            read_artifact_bytes(fixture.work, _as_str(_as_dict(job["candidate_recovery"])["selector"]))
        )
        for snapshot in (prior_snapshot, current_snapshot):
            self.assertIn(b"GIT binary patch", snapshot.diff)
        self.assertEqual(hashlib.sha256(current_snapshot.diff).hexdigest(), wire.verification_packet.diff_sha256)
        binary_header = b"diff --git a/pkg/binary.dat b/pkg/binary.dat\n"
        self.assertNotEqual(
            prior_snapshot.diff.split(binary_header, 1)[1].splitlines()[0],
            current_snapshot.diff.split(binary_header, 1)[1].splitlines()[0],
        )

        prompt = _read_bound_prompt(fixture, candidate, job)
        for requirement in (
            "'tracked.txt' was touched in 3 submissions",
            "'pkg/edit.txt' was touched in 2 submissions",
            "Correction delta (path appearances and +/- text-body changes)",
            "modified paths 'pkg/edit.txt', 'tracked.txt'",
            "'pkg' has 2 delta files",
            "Use the exact candidate patches to compare binary payloads and file modes",
            "For each working-tree identity, use the verified accepted snapshot patch and its recorded preimage",
            str(prior_snapshot_path.relative_to(fixture.work)),
            prior_snapshot.preimage_revision,
        ):
            self.assertIn(requirement, prompt)
        sibling_check = next(
            line for line in prompt.splitlines() if line.startswith("- Next-Sibling Memory-Site Check")
        )
        self.assertRegex(
            sibling_check,
            r"Look first in the correction delta.*If the delta is unavailable or offers no plausible sibling, "
            r"use retouch hotspots or scattered files",
        )
        self.assertIn(
            "Only when no such finding exists, search for a plausible next sibling.",
            sibling_check,
        )
        self.assertIn("enumerate that seam and skip the sibling search", sibling_check)
        self.assertIn(_ENUMERATION_RULE, prompt)
        self.assertIn(
            "Inspect the touched subsystem for parallel hand-synced inventories or formatters.",
            sibling_check,
        )
        self.assertIn(
            "Flag even 1 avoidable memory-enforced subset check or new single-variant policy predicate "
            "on an already-closed enum or sealed type",
            sibling_check,
        )
        self.assertIn("Apply accepted non_scope before selecting a sibling.", sibling_check)
        self.assertIn("Check declared best-effort heuristics against their supported behavior.", sibling_check)
        self.assertNotIn("'pkg/binary.dat' was touched", prompt)

    def test_missing_historical_snapshot_is_advisory_but_missing_current_snapshot_refuses(self) -> None:
        fixture = self.checkpoint_fixture(review_condition="missing")
        first = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        receipt = self.return_for_correction(fixture, "Repair the original candidate.", "missing")
        candidate = self.submit_review(fixture, "repair", "worker-missing")
        choice: JsonObject = {"kind": "correction", "candidate_revision": candidate, "correction_history_id": receipt}
        job = self.review_result(fixture, choice)
        self.assertIn("Verified return snapshot:", _read_bound_prompt(fixture, candidate, job))

        replace_artifact_payload(fixture.work, _as_str(_as_dict(first["candidate_recovery"])["selector"]), None)
        after = self.review_result(fixture, choice)
        self.assertEqual("ready", after["status"], after)
        degraded = _as_dict(_as_dict(after["verification_packet"])["diff_shape"])
        self.assertEqual({"kind": "unavailable"}, degraded["retouch_history"])
        self.assertIsNone(degraded["round_delta"])
        self.assertEqual(_as_dict(job["candidate_recovery"])["sha256"], _as_dict(after["candidate_recovery"])["sha256"])
        self.assertNotIn("Verified return snapshot:", _read_bound_prompt(fixture, candidate, after))
        replace_artifact_payload(fixture.work, _as_str(_as_dict(job["candidate_recovery"])["selector"]), None)
        rejected = self.review_result(fixture, choice)
        self.assertEqual("pinboard-mcp-review-job-result/v4", rejected["schema"])
        self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"])
        self.assertEqual([], rejected["changed_surfaces"])

    def test_working_tree_history_caps_prior_submissions_and_uses_the_selected_earlier_return(self) -> None:
        fixture = self.checkpoint_fixture(review_condition="missing")
        first_job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        first_snapshot = fixture.work / _as_str(_as_dict(first_job["candidate_recovery"])["selector"])
        first_return = self.return_for_correction(fixture, "First finding.", "window-first")
        candidate = self.submit_review(fixture, "version 1", "worker-version-1")
        for number in range(2, 8):
            if number == 7:
                context = fixture.store.read_candidate_snapshot_context(AttemptId(fixture.brief.attempt_id))
                assert context is not None
                _seed_other_attempt_history(fixture, int(context.receipt.history_id), "submit-review")
            approval = None
            if number >= 3:
                action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
                approval = self.correction_approval(fixture, action, candidate, f"Continue correction {number}.")
            self.return_for_correction(
                fixture,
                f"Finding {number}.",
                f"window-{number}",
                consolidation_decision={"kind": "patch-forward", "reason": f"Window round {number}."},
                human_continue=approval,
            )
            candidate = self.submit_review(fixture, f"version {number}", f"worker-version-{number}")

        choice: JsonObject = {
            "kind": "correction",
            "candidate_revision": candidate,
            "correction_history_id": first_return,
        }
        job = self.review_result(fixture, choice)
        self.assertEqual("ready", job["status"], job)
        shape = _as_dict(_as_dict(job["verification_packet"])["diff_shape"])
        self.assertEqual(
            {"kind": "observed", "source": "submissions", "hotspots": [{"path": "tracked.txt", "touch_count": 6}]},
            shape["retouch_history"],
        )
        self.assertEqual(
            {"newly_added_files": [], "modified_files": ["tracked.txt"], "delta_directory_clusters": []},
            shape["round_delta"],
        )
        self.assertIn(str(first_snapshot.relative_to(fixture.work)), _read_bound_prompt(fixture, candidate, job))

        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            (original_outcome,) = connection.execute(
                "SELECT outcome_json FROM transition_history WHERE history_id = ?", (first_return,)
            ).fetchone()
            drifted_outcome = _as_dict(msgspec.json.decode(original_outcome))
            drifted_outcome["candidate"] = candidate
            connection.execute(
                "UPDATE transition_history SET outcome_json = ? WHERE history_id = ?",
                (msgspec.json.encode(drifted_outcome, order="sorted").decode(), first_return),
            )
        drifted = self.review_result(fixture, choice)
        self.assertEqual("ready", drifted["status"], drifted)
        drifted_shape = _as_dict(_as_dict(drifted["verification_packet"])["diff_shape"])
        self.assertEqual(shape["retouch_history"], drifted_shape["retouch_history"])
        self.assertIsNone(drifted_shape["round_delta"])
        self.assertNotIn("Verified return snapshot:", _read_bound_prompt(fixture, candidate, drifted))
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET outcome_json = ? WHERE history_id = ?", (original_outcome, first_return)
            )

        replace_artifact_payload(fixture.work, _as_str(_as_dict(first_job["candidate_recovery"])["selector"]), None)
        reissued = self.review_result(fixture, choice)
        self.assertEqual("ready", reissued["status"], reissued)
        after = _as_dict(_as_dict(reissued["verification_packet"])["diff_shape"])
        self.assertEqual(shape["retouch_history"], after["retouch_history"])
        self.assertIsNone(after["round_delta"])

    def test_working_tree_history_includes_a_prior_commit_and_base_refresh(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        original_job, review = _record_commissioned_ready(
            self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
        )
        new_base, new_candidate = _advance_target_and_merge(
            fixture, base_revision=fixture.brief.base_revision, target_file="target.txt", target_content="target\n"
        )
        refreshed = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_candidate,
            prior_candidate_review_ref_id=_as_int(_as_dict(review["candidate_review"])["artifact_ref_id"]),
        )
        self.assertEqual("committed", refreshed["status"], refreshed)
        returned = self.return_for_correction(fixture, "Repair the refreshed candidate.", "refresh")
        _git(fixture.project, "reset", "--hard", new_base)
        candidate = self.submit_review(fixture, "working-tree repair", "worker-after-refresh")
        choice: JsonObject = {"kind": "correction", "candidate_revision": candidate, "correction_history_id": returned}
        job = self.review_result(fixture, choice)
        self.assertEqual("ready", job["status"], job)
        shape = _as_dict(_as_dict(job["verification_packet"])["diff_shape"])
        self.assertEqual(
            {"kind": "observed", "source": "submissions", "hotspots": [{"path": "tracked.txt", "touch_count": 2}]},
            shape["retouch_history"],
        )
        self.assertEqual(new_candidate, _as_dict(job["review_round"])["candidate_revision"])
        self.assertIn(new_base, _read_bound_prompt(fixture, candidate, job))

        replace_artifact_payload(fixture.work, _as_str(_as_dict(original_job["candidate_recovery"])["selector"]), None)
        after = self.review_result(fixture, choice)
        self.assertEqual("ready", after["status"], after)
        degraded = _as_dict(_as_dict(after["verification_packet"])["diff_shape"])
        self.assertEqual({"kind": "unavailable"}, degraded["retouch_history"])
        self.assertEqual(shape["round_delta"], degraded["round_delta"])

    def test_isolated_submission_refreshes_and_powers_disjoint_and_diverged_merge_delta_reviews(self) -> None:
        fixture = self.checkpoint_fixture(
            candidate_form="current-head", submitted=False, checkout_selection=work_models.CheckoutSelection.ISOLATED
        )
        old_base = fixture.brief.base_revision
        old_candidate = fixture.candidate_revision
        submitted = _submit_candidate(fixture, old_candidate)
        self.assertEqual("committed", submitted["status"], submitted)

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
        self.assertEqual("pinboard-mcp-transition-result/v2", refreshed["schema"])
        self.assertEqual(
            {
                "kind": "base-advance",
                "source": "refresh-base",
                "previous_base_revision": old_base,
                "accepted_base_revision": new_base,
            },
            refreshed["base_advance"],
        )
        self.assertEqual("unreviewed", _as_dict(_as_dict(refreshed["item_status"])["merge_readiness"])["kind"])

        self.assert_refreshed_attempt(fixture, new_base, new_candidate)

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
            {
                "kind": "base-advance",
                "source": "merge-delta",
                "previous_base_revision": old_base,
                "accepted_base_revision": new_base,
            },
            delta_job["base_context"],
        )
        self.assertIn("Product-Gap and No-Op Exclusion Audit", delta_prompt)
        self.assertIn("Apply accepted non_scope to both sides of the comparison.", delta_prompt)
        self.assertEqual(
            {"kind": "quiet"}, _as_dict(_as_dict(delta_job["verification_packet"])["diff_shape"])["signal"]
        )
        self.assertNotIn("Next-Sibling Memory-Site Check", delta_prompt)
        self.assertNotIn("First-Round Seam Sweep", delta_prompt)
        for requirement in (
            _ENUMERATION_RULE,
            _DELTA_SEAM_SWEEP,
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
        warning = ViewRefreshResult(1, ViewWarning("Views are stale.", "Rebuild the views."))
        with patch.object(mcp_common, "_refresh_affected_views", return_value=warning):
            refreshed_2 = _run_refresh_base(
                fixture,
                new_base_revision=new_base_2,
                candidate=new_candidate_2,
                prior_candidate_review_ref_id=second_review_ref_id,
            )
        self.assertEqual("committed-with-warning", refreshed_2["status"], refreshed_2)
        self.assertEqual("committed", refreshed_2["effect"])
        self.assertEqual(new_base_2, _as_dict(refreshed_2["base_advance"])["accepted_base_revision"])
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
        before = inspect_state(fixture.store)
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
            r"without a correction return.*pinboard_brief_draft_export.*base_revision.*reviewed_authorities"
            r".*pinboard_brief_publish_file.*independent brief review.*rebind-attempt.*submit-review.*candidate review",
        )
        self.assertEqual(before, inspect_state(fixture.store))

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
