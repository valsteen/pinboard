"""Shared checkpoint fixtures through native workflow boundaries and retained CLI checks."""

import atexit
import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Literal, assert_never
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.adapters.files.root import read_working_tree_candidate
from pinboard.adapters.sqlite.brief_lineage import upsert_brief_review_binding
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.persistence import SQLiteWorkTransaction
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    candidate_snapshots,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifacts import NewArtifact
from pinboard.application.candidate_identity import working_tree_identity
from pinboard.application.work_briefs import (
    canonical_checkpoint_review_package_bytes,
    canonical_work_brief_bytes,
    canonical_work_brief_review_bytes,
    decode_canonical_checkpoint_review_package,
)
from pinboard.cli.entrypoint import main
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId, CheckpointId, WorkItemId
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import mutation_operations as mcp_mutations
from pinboard.mcp import server as mcp_server
from tests import work_brief_support
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload, write_revision
from tests.native_support import call_advertised_tool, call_native_tool
from tests.sqlite_support import (
    inspect_state,
    sync_test_unblocker,
)
from tests.support import SQLITE_NOW, JsonObject, JsonValue, complete_sqlite_state, initialize_store
from tests.work_brief_support import ready_review, work_a_brief


def seed_brief_review_binding(database_path: Path, binding: work_models.BriefReviewBinding) -> None:
    with SQLiteWorkTransaction(database_path) as transaction:
        upsert_brief_review_binding(transaction.connection, binding)


def checkpoint_fixture_brief(
    state: stored_state.StoredWorkState,
    brief: work_brief_models.WorkBrief,
    checkpoint_id: str | None,
    definition: work_models.WorkItemDefinition | None,
    configure_brief: Callable[[work_brief_models.WorkBrief], work_brief_models.WorkBrief] | None,
) -> tuple[stored_state.StoredWorkState, work_brief_models.WorkBrief]:
    if checkpoint_id is not None:
        brief = replace_struct(brief, checkpoint=replace_struct(brief.checkpoint, checkpoint_id=checkpoint_id))
    if definition is not None:
        digest = history.work_item_definition_digest(definition)
        assert isinstance(digest, str), digest
        lifecycle = replace(
            state.lifecycle,
            definition_revisions=tuple(
                replace(record, definition=definition, digest=digest, after_digest=digest)
                if record.item_id == WorkItemId("work-a")
                else record
                for record in state.lifecycle.definition_revisions
            ),
            attempts=tuple(
                replace(value, accepted_scope_digest=digest) if value.attempt_id == AttemptId("work-a-1") else value
                for value in state.lifecycle.attempts
            ),
        )
        state = replace(state, lifecycle=lifecycle)
        brief = replace_struct(brief, accepted_scope=work_brief_models.AcceptedScope(1, digest))
    return state, brief if configure_brief is None else configure_brief(brief)


@contextlib.contextmanager
def predecessor_checkpoint_fixture() -> Generator[None]:
    """Seed saved edges through real persistence with the predecessor's authoring policy."""

    with (
        patch("pinboard.domain.definition_decisions.validate_added_dependencies", return_value=None),
        patch("pinboard.domain.proposal_decisions.validate_added_dependencies", return_value=None),
    ):
        yield


@dataclass(frozen=True, slots=True)
class CheckpointFixture:
    project: Path
    work: Path
    store: SQLiteWorkStore
    brief: work_brief_models.WorkBrief
    candidate_revision: str
    candidate_bytes: bytes
    payload: Path
    call_native_tool: Callable[[str, JsonObject], JsonObject]
    call_advertised_tool: Callable[[str, JsonObject], JsonObject]

    @property
    def common(self) -> tuple[str, ...]:
        return "--project-root", str(self.project), "--work-root", str(self.work)

    def checkpoint_key(self, role: artifact_identity.CheckpointRole) -> str:
        return artifact_identity.artifact_key(
            artifact_identity.CheckpointAddress(
                AttemptId(self.brief.attempt_id), CheckpointId(self.brief.checkpoint.checkpoint_id), role, 1
            )
        )


@dataclass(frozen=True, slots=True)
class AcceptedPackageFixture(CheckpointFixture):
    package_reference: stored_state.ArtifactReference


class CheckpointPackageSupport(unittest.TestCase):
    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main(arguments)
        return result, stdout.getvalue(), stderr.getvalue()

    def json_object(self, value: JsonValue) -> JsonObject:
        if not isinstance(value, dict):
            self.fail("JSON value must be an object")
        return value

    def json_array(self, value: JsonValue) -> list[JsonValue]:
        if not isinstance(value, list):
            self.fail("JSON value must be an array")
        return value

    def run_json_cli(self, *arguments: str) -> JsonObject:
        result, stdout, stderr = self.run_cli(*arguments, "--json")
        self.assertEqual(0, result, f"{stdout}\n{stderr}")
        return self.json_object(json.loads(stdout))

    @staticmethod
    def commit_all(project: Path, message: str, *options: str) -> str:
        subprocess.run(["git", "add", "--all"], cwd=project, check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Pinboard Tests",
                "-c",
                "user.email=pinboard@example.invalid",
                "commit",
                "-m",
                message,
                *options,
            ],
            cwd=project,
            check=True,
            capture_output=True,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=project, check=True, capture_output=True, text=True
        ).stdout.strip()

    @staticmethod
    @cache
    def _checkpoint_template() -> tuple[Path, str]:
        directory = tempfile.TemporaryDirectory()
        atexit.register(directory.cleanup)
        project = Path(directory.name)
        work_brief_support.work_a_brief(project)
        subprocess.run(["git", "init", "-b", "codex/work-a"], cwd=project, check=True, capture_output=True)
        (project / ".git" / "info" / "exclude").write_text("/.pinboard/\n", encoding="utf-8")
        (project / "tracked.txt").write_text("base\n", encoding="utf-8")
        return project, CheckpointPackageSupport.commit_all(project, "base")

    def native_actions(
        self,
        fixture: CheckpointFixture,
        kind: str,
        subject: str,
        *,
        role: str = "project",
        lease: JsonObject | None = None,
    ) -> JsonObject:
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "role": role,
            "action_id": {"kind": kind, "subject": subject},
        }
        if lease is not None:
            request.update(lease_id=lease["lease_id"], generation=lease["generation"])
        result = fixture.call_native_tool(mcp_server.ACTIONS_TOOL, {"request": request})
        self.assertEqual("ok", result["status"], result)
        values = result["actions"]
        if not isinstance(values, list) or len(values) != 1:
            self.fail("Expected one exact native action")
        return self.json_object(values[0])

    def actions_result(self, fixture: CheckpointFixture, query: JsonObject) -> JsonObject:
        return fixture.call_native_tool(
            mcp_server.ACTIONS_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    **query,
                }
            },
        )

    def review_result(self, fixture: CheckpointFixture, review: JsonObject) -> JsonObject:
        return fixture.call_advertised_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "attempt_id": fixture.brief.attempt_id,
                    "candidate_revision": "b" * 40,
                    "runtime": "codex",
                    "background": False,
                    **review,
                },
            },
        )

    def commission_review(self, fixture: CheckpointFixture, candidate: str) -> str:
        """Publish an initial reviewer launch for the current evidence and return its prompt digest."""

        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        self.assertEqual("ready", job["status"], job)
        digest = self.json_object(job["prompt_reference"])["sha256"]
        assert isinstance(digest, str)
        return digest

    def ready_review_request(
        self,
        fixture: CheckpointFixture,
        candidate: str,
        reviewer_task_id: str,
        reviewer_prompt_sha256: str,
    ) -> JsonObject:
        """Build the exact record-ready leaf for the current candidate, brief, result.md and review.md."""

        store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        snapshot = store.read_candidate_snapshot_context(AttemptId(fixture.brief.attempt_id))
        attempt = store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        assert snapshot is not None and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        attempt_root = fixture.work / "attempts" / fixture.brief.attempt_id
        return {
            "kind": "record-ready",
            "attempt_id": fixture.brief.attempt_id,
            "candidate_revision": candidate,
            "candidate_snapshot_sha256": snapshot.reference.content_sha256,
            "accepted_brief_sha256": attempt.brief_reference.content_sha256,
            "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
            "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
            "reviewer_prompt_sha256": reviewer_prompt_sha256,
            "reviewer_task_id": reviewer_task_id,
            "verdict": "ready",
            "acceptance_evidence": "The protected candidate satisfies the accepted brief.",
        }

    def record_commissioned_review(
        self, fixture: CheckpointFixture, candidate: str, reviewer_task_id: str
    ) -> JsonObject:
        """Commission a reviewer through the review job, then record its ready verdict as completion requires."""

        prompt = self.commission_review(fixture, candidate)
        recorded = fixture.call_native_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": self.ready_review_request(fixture, candidate, reviewer_task_id, prompt),
            },
        )
        self.assertEqual("recorded", recorded["status"], recorded)
        return recorded

    def transition_result(self, fixture: CheckpointFixture, action: JsonObject, payload: JsonObject) -> JsonObject:
        return fixture.call_native_tool(
            mcp_server.TRANSITION_TOOL,
            self.native_transition_request(fixture, action, payload),
        )

    def project_action(self, fixture: CheckpointFixture, action_id: str) -> JsonObject:
        kind, subject = action_id.split(":", 1)
        return self.native_actions(fixture, kind, subject)

    def _revise_item(
        self,
        fixture: CheckpointFixture,
        *,
        objective: str,
        dependencies: list[JsonValue] | None = None,
    ) -> None:
        snapshot = inspect_state(fixture.store)
        definitions = tuple(
            value for value in snapshot.lifecycle.definition_revisions if value.item_id == WorkItemId("work-a")
        )
        current = definitions[-1]
        definition_bytes = stored_state.stored_definition_bytes(current.definition)
        assert isinstance(definition_bytes, bytes)
        definition = self.json_object(json.loads(definition_bytes))
        definition["objective"] = objective
        if dependencies is not None:
            definition["dependencies"] = dependencies
        revised = self.transition_result(
            fixture,
            self.project_action(fixture, "revise-item:work-a"),
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current.revision,
                "expected_digest": current.digest,
                "source_task": "review-owner",
                "reason": objective,
                "definition": definition,
            },
        )
        self.assertEqual("committed", revised["status"], revised)

    def _publish_replacement_brief(self, fixture: CheckpointFixture, revision: int) -> int:
        snapshot = inspect_state(fixture.store)
        definitions = tuple(
            value for value in snapshot.lifecycle.definition_revisions if value.item_id == WorkItemId("work-a")
        )
        current = definitions[-1]
        new_scope = msgspec.structs.replace(
            fixture.brief.accepted_scope, revision=current.revision, digest=current.digest
        )
        checkpoint = fixture.brief.checkpoint
        if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
            checkpoint = msgspec.structs.replace(
                checkpoint,
                contracts=tuple(
                    msgspec.structs.replace(
                        contract,
                        authorization_basis=msgspec.structs.replace(
                            contract.authorization_basis, scope_revision=current.revision
                        )
                        if isinstance(contract.authorization_basis, work_brief_models.AcceptedScopeAuthorization)
                        else contract.authorization_basis,
                    )
                    for contract in checkpoint.contracts
                ),
                verification=tuple(
                    msgspec.structs.replace(
                        record,
                        authorization_basis=msgspec.structs.replace(
                            record.authorization_basis, scope_revision=current.revision
                        )
                        if isinstance(record.authorization_basis, work_brief_models.AcceptedScopeAuthorization)
                        else record.authorization_basis,
                    )
                    for record in checkpoint.verification
                ),
            )
        brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=revision,
            accepted_scope=new_scope,
            checkpoint=checkpoint,
            testing_strategy=f"Verify revised scope brief {revision}.",
        )
        published = fixture.call_advertised_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(brief))),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])["artifact_ref_id"]
        assert isinstance(reference, int)
        return reference

    def correction_approval(
        self, fixture: CheckpointFixture, action: JsonObject, candidate: str, words: str
    ) -> JsonObject:
        return {
            "attempt_id": fixture.brief.attempt_id,
            "subject_revision": action["subject_revision"],
            "candidate": candidate,
            "human_decision": words,
        }

    def _return_pf(
        self, fixture: CheckpointFixture, reason: str, tag: str, *, approved_candidate: str | None = None
    ) -> JsonObject:
        action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
        payload = self._pf(reason, tag)
        if approved_candidate is not None:
            payload["human_continue"] = self.correction_approval(
                fixture, action, approved_candidate, f"Continue the {tag} review return."
            )
        return self.transition_result(fixture, action, payload)

    def _pf(self, reason: str, tag: str) -> JsonObject:
        return {"reason": reason, "consolidation_decision": {"kind": "patch-forward", "reason": tag}}

    def active_fixture(self) -> CheckpointFixture:
        fixture = self.checkpoint_fixture()
        action = self.project_action(fixture, "return-for-correction:work-a-1")
        result = self.transition_result(fixture, action, {"reason": "Continue the current native attempt."})
        self.assertEqual("committed", result["status"])
        return fixture

    def native_attempt_acquire(self, fixture: CheckpointFixture, worker: str) -> JsonObject:
        result = mcp_mutations._attempt_authority(
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "acquire",
                    "attempt_id": fixture.brief.attempt_id,
                    "task_id": worker,
                    "host_id": "local",
                    "ttl_seconds": 300,
                }
            },
            mcp_execution.CancellationToken(),
        )
        content = mcp_execution.wire_content(result.record)
        self.assertEqual("committed", content["status"], content)
        return content

    def native_transition_request(
        self,
        fixture: CheckpointFixture,
        action: JsonObject,
        payload: JsonObject,
        *,
        task_id: str = "review-owner",
    ) -> JsonObject:
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "role": "project" if action["authorization"] == "project" else "worker",
            "receipt": {
                "action_id": action["action_id"],
                "subject_revision": action["subject_revision"],
            },
            "payload": payload,
        }
        if action["authorization"] == "project":
            request.update(actor_task_id=task_id, actor_host_id="local")
        else:
            request.update(lease_id=action["lease_id"], generation=action["generation"])
        return {"request": request}

    def transition_json(
        self,
        fixture: CheckpointFixture,
        action: JsonObject,
        payload: Path,
    ) -> JsonObject:
        result = mcp_mutations._transition(
            self.native_transition_request(fixture, action, self.json_object(json.loads(payload.read_bytes()))),
            mcp_execution.CancellationToken(),
        )
        content = mcp_execution.wire_content(result.record)
        self.assertEqual("committed", content["status"], content)
        return content

    def submit_review(self, fixture: CheckpointFixture, label: str, worker: str) -> str:
        """Write the labelled change and submit what observation says is submittable, committing past the base."""

        tracked = fixture.project / "tracked.txt"
        tracked.write_text(f"{label}\n", encoding="utf-8")
        observed = fixture.call_native_tool(
            mcp_server.CANDIDATE_OBSERVE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
            },
        )
        submission = self.json_object(observed["submission"])
        match submission["kind"], submission.get("next_step"):
            case "submittable", None:
                candidate = str(observed["candidate"])
            case "commit-required", "commit-tracked-changes":
                candidate = self.commit_all(fixture.project, label)
            case "commit-required", "submit-head-commit":
                candidate = str(submission["head_revision"])
            case unexpected:
                self.fail(f"Unexpected candidate submission fact: {unexpected}")
        lease = self.native_attempt_acquire(fixture, worker)
        selected = self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease)
        payload = fixture.work / f"submit-{candidate}.json"
        payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
        self.transition_json(fixture, selected, payload)
        return candidate

    def return_for_correction(
        self,
        fixture: CheckpointFixture,
        reason: str,
        suffix: str,
        *,
        consolidation_decision: JsonObject | None = None,
        pf: bool = False,
        human_continue: JsonObject | None = None,
    ) -> int:
        payload = fixture.project / f"return-{suffix}.json"
        body: JsonObject = {"reason": reason}
        if pf and consolidation_decision is None:
            body["consolidation_decision"] = {"kind": "patch-forward", "reason": suffix}
        elif consolidation_decision is not None:
            body["consolidation_decision"] = consolidation_decision
        if human_continue is not None:
            body["human_continue"] = human_continue
        payload.write_text(json.dumps(body), encoding="utf-8")
        rendered = self.transition_json(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            payload,
        )
        history_id = rendered["history_id"]
        if not isinstance(history_id, int):
            self.fail("Transition must expose its committed history ID")
        return history_id

    def accept_checkpoint(
        self,
        fixture: CheckpointFixture,
        action: JsonObject,
        payload: Path,
    ) -> None:
        self.transition_json(fixture, action, payload)

    @staticmethod
    def local_brief(project: Path) -> work_brief_models.WorkBrief:
        candidate = work_a_brief(project)
        checkpoint = candidate.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        return replace_struct(
            candidate,
            checkpoint=work_brief_models.LocalCheckpoint(
                "local-package",
                "Preserve local evidence",
                work_brief_models.NoArchitectureImpact("The package owner remains unchanged."),
                "The local package remains reusable.",
                candidate.checkpoint.disposition,
                checkpoint.acceptance_criteria,
                (
                    work_brief_models.VerificationRecord(
                        work_brief_models.AcceptedScopeAuthorization("work-a", 1),
                        "Run the installed package path.",
                    ),
                ),
                (),
            ),
            obligation_correspondence=(
                work_brief_models.CurrentObligationCorrespondence(
                    "next-decision",
                    work_brief_models.CriterionObligationTarget(checkpoint.acceptance_criteria[0].number),
                ),
            ),
        )

    def accept_candidate_snapshot(
        self,
        roots: DurableRoots,
        store: SQLiteWorkStore,
        attempt: stored_state.StoredAttempt,
        candidate_form: Literal["working-tree", "current-head"],
        candidate_revision: str,
        candidate_diff: bytes,
        preimage_revision: str,
        accepted_base_revision: str,
        recorded_at: datetime,
    ) -> None:
        if candidate_form == "working-tree":
            snapshot = candidate_snapshots.WorkingTreeCandidateSnapshot(
                "pinboard-candidate-snapshot/v2",
                str(attempt.attempt_id),
                str(attempt.item_id),
                candidate_revision,
                attempt.branch,
                preimage_revision,
                accepted_base_revision,
                recorded_at.isoformat(),
                candidate_diff,
            )
        else:
            snapshot = candidate_snapshots.CommitCandidateSnapshot(
                "pinboard-candidate-snapshot/v1",
                str(attempt.attempt_id),
                str(attempt.item_id),
                candidate_revision,
                attempt.branch,
                preimage_revision,
                accepted_base_revision,
                recorded_at.isoformat(),
                candidate_diff,
            )
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                candidate_snapshots.candidate_snapshot_key(snapshot),
                1,
                ".json",
                candidate_snapshots.canonical_candidate_snapshot_bytes(snapshot),
            ),
        )
        accepted = store.accept_artifact_reference(
            published,
            recorded_at,
            ownership=artifact_identity.source_artifact_owner(attempt.item_id, attempt.attempt_id),
        )
        if isinstance(accepted, DecisionFailure):
            self.fail(str(accepted))
        with contextlib.closing(sqlite3.connect(roots.database_path)) as connection, connection:
            history_id = connection.execute(
                "SELECT COALESCE(MAX(history_id), 0) + 1 FROM transition_history"
            ).fetchone()[0]
            project_revision = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()[0]
            reference_id = int(accepted.reference.artifact_ref_id)
            connection.execute(
                """
                INSERT INTO transition_history(
                    history_id, project_revision, action_id, action_kind, subject_id,
                    artifact_ref_id, artifact_kind, authorization_kind, actor_task_id, actor_host_id,
                    input_schema, input_json, outcome_schema, outcome_json, committed_at
                ) VALUES (?, ?, ?, 'submit-review', ?, ?, 'evidence',
                          'attempt', NULL, NULL, ?, ?,
                          'transition-receipt/v1', ?, ?)
                """,
                (
                    history_id,
                    project_revision,
                    f"submit-review:{attempt.attempt_id}",
                    str(attempt.attempt_id),
                    reference_id,
                    snapshot.schema,
                    msgspec.json.encode(
                        {"candidate": candidate_revision, "snapshot_artifact_ref_id": reference_id},
                        order="sorted",
                    ).decode(),
                    history.encode_transition_receipt_outcome(
                        evidence=None,
                        outcome="submit-review",
                        candidate=candidate_revision,
                    ).decode(),
                    recorded_at.isoformat(),
                ),
            )

    def record_review_candidate(self, fixture: AcceptedPackageFixture, candidate: str) -> None:
        state = inspect_state(fixture.store)
        attempt = next(value for value in state.lifecycle.attempts if value.attempt_id == AttemptId("work-a-1"))
        self.accept_candidate_snapshot(
            resolve_durable_roots(fixture.project),
            fixture.store,
            attempt,
            "current-head",
            candidate,
            fixture.candidate_bytes,
            attempt.base_revision,
            attempt.base_revision,
            SQLITE_NOW,
        )
        self.protect_recorded_candidate(fixture, candidate)

    def retain_working_tree_review(self, fixture: CheckpointFixture) -> str:
        """Protect the current working tree as a retained snapshot whose committed preimage may differ from the base.

        Submission now refuses such a preimage; snapshots recorded before that rule stay readable and are built here.
        """

        observed = read_working_tree_candidate(fixture.project)
        state = inspect_state(fixture.store)
        attempt = next(value for value in state.lifecycle.attempts if value.attempt_id == AttemptId("work-a-1"))
        self.accept_candidate_snapshot(
            resolve_durable_roots(fixture.project, fixture.work),
            fixture.store,
            attempt,
            "working-tree",
            observed.identity,
            observed.diff,
            observed.preimage_revision,
            attempt.base_revision,
            SQLITE_NOW,
        )
        self.protect_recorded_candidate(fixture, observed.identity)
        return observed.identity

    def protect_recorded_candidate(self, fixture: CheckpointFixture, candidate: str) -> None:
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            current_state = connection.execute("SELECT state FROM work_items WHERE item_id = 'work-a'").fetchone()[0]
            connection.execute("UPDATE work_items SET state = 'review' WHERE item_id = 'work-a'")
            sync_test_unblocker(connection, "work-a")
            if current_state != "review":
                connection.execute(
                    "UPDATE work_item_state_counts SET item_count = item_count - 1 WHERE state = ?",
                    (current_state,),
                )
                connection.execute(
                    "UPDATE work_item_state_counts SET item_count = item_count + 1 WHERE state = 'review'"
                )
            connection.execute(
                """
                UPDATE attempts
                SET state = 'review', candidate_revision = ?, candidate_recorded_at = ?
                WHERE attempt_id = 'work-a-1'
                """,
                (candidate, SQLITE_NOW.isoformat()),
            )

    def _bind_fixture_brief_review(
        self,
        roots: DurableRoots,
        store: SQLiteWorkStore,
        attempt: stored_state.StoredAttempt,
        brief: work_brief_models.WorkBrief,
        now: datetime,
        review_condition: Literal["ready", "malformed", "stale", "wrong-owner", "original"],
    ) -> None:
        checkpoint = brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        review_bytes = ready_review(brief)
        review = msgspec.json.decode(review_bytes, type=work_brief_models.WorkBriefReview)
        if review_condition == "malformed":
            review_bytes = b"not-json\n"
        elif review_condition == "stale":
            review_bytes = canonical_work_brief_review_bytes(replace_struct(review, checkpoint_sha256="f" * 64))
        elif review_condition == "wrong-owner":
            review_bytes = canonical_work_brief_review_bytes(
                replace_struct(review, reviewer_task_id=brief.owner_task_id)
            )
        elif review_condition == "original":
            original_review = msgspec.to_builtins(review)
            assert isinstance(original_review, dict)
            original_review["schema"] = "pinboard-work-brief-review/v2"
            del original_review["accepted_brief_sha256"]
            review_bytes = msgspec.json.encode(original_review, order="sorted") + b"\n"
        published_review = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"work-a-1-brief-review-{work_briefs.ready_review_key_sha256(brief)}",
                1,
                ".json",
                review_bytes,
            ),
        )
        accepted_review = store.accept_artifact_reference(
            published_review,
            now,
            ownership=artifact_identity.source_artifact_owner(WorkItemId(brief.item_id), AttemptId(brief.attempt_id)),
        )
        if isinstance(accepted_review, DecisionFailure):
            self.fail(str(accepted_review))
        seed_brief_review_binding(
            roots.database_path,
            work_models.BriefReviewBinding(
                attempt.brief_artifact_ref_id,
                AttemptId(brief.attempt_id),
                accepted_review.reference.artifact_ref_id,
                attempt.brief_artifact_ref_id,
                work_models.BriefReviewBindingKind.DIRECT,
            ),
        )

    def checkpoint_fixture(
        self,
        *,
        local: bool = False,
        candidate_form: Literal["working-tree", "current-head"] = "working-tree",
        accepted_base: str | None = None,
        committed_context: bool = False,
        base_files: tuple[tuple[str, str], ...] = (),
        checkpoint_id: str | None = None,
        review_condition: Literal["ready", "missing", "malformed", "stale", "wrong-owner", "original"] = "ready",
        additional_scope: tuple[str, ...] = (),
        submitted: bool = True,
        checkout_selection: work_models.CheckoutSelection = work_models.CheckoutSelection.MAIN,
        definition: work_models.WorkItemDefinition | None = None,
        configure_brief: Callable[[work_brief_models.WorkBrief], work_brief_models.WorkBrief] | None = None,
    ) -> CheckpointFixture:
        state = complete_sqlite_state()
        now = datetime.now(UTC)
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(
                        value,
                        state=stored_state.StoredWorkItemState.REVIEW
                        if submitted
                        else stored_state.StoredWorkItemState.ACTIVE,
                    )
                    if value.item_id == WorkItemId("work-a")
                    else value
                    for value in state.lifecycle.work_items
                ),
                attempts=tuple(
                    replace(
                        value,
                        state=work_models.AttemptState.REVIEW if submitted else work_models.AttemptState.ACTIVE,
                        candidate_revision="candidate-a" if submitted else None,
                        candidate_recorded_at=now if submitted else None,
                    )
                    if value.attempt_id == AttemptId("work-a-1")
                    else value
                    for value in state.lifecycle.attempts
                ),
            ),
            artifact_references=(state.artifact_references[0],),
            transition_receipts=(
                replace(
                    state.transition_receipts[0],
                    artifact_ref_id=None,
                    outcome_schema="transition-receipt/v1",
                ),
            ),
        )
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        template, base_revision = self._checkpoint_template()
        shutil.copytree(template, project, dirs_exist_ok=True)
        # A case can customize its brief without changing the worker's Git template.
        state, brief = checkpoint_fixture_brief(
            state,
            self.local_brief(project) if local else work_a_brief(project),
            checkpoint_id,
            definition,
            configure_brief,
        )
        if brief.branch != "codex/work-a":
            subprocess.run(["git", "branch", "-m", brief.branch], cwd=project, check=True, capture_output=True)
        for relative, contents in base_files:
            (project / relative).parent.mkdir(parents=True, exist_ok=True)
            (project / relative).write_text(contents, encoding="utf-8")
        if base_files:
            base_revision = self.commit_all(project, "base", "--amend")
        roots = resolve_durable_roots(project)
        if checkout_selection == work_models.CheckoutSelection.ISOLATED:
            isolated = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "attempt"
            subprocess.run(["git", "switch", "--detach"], cwd=project, check=True, capture_output=True)
            subprocess.run(
                ["git", "worktree", "add", str(isolated), brief.branch], cwd=project, check=True, capture_output=True
            )
            project = isolated
        preimage_revision = base_revision
        if committed_context:
            (project / "context.txt").write_text("committed surrounding state\n", encoding="utf-8")
            preimage_revision = self.commit_all(project, "context")
        (project / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        if candidate_form == "current-head":
            candidate_revision = self.commit_all(project, "candidate")
            candidate_diff = subprocess.run(
                ["git", "diff", "--binary", base_revision, candidate_revision, "--"],
                cwd=project,
                check=True,
                capture_output=True,
            ).stdout
        else:
            candidate_diff = subprocess.run(
                ["git", "diff", "--binary", "HEAD", "--"],
                cwd=project,
                check=True,
                capture_output=True,
            ).stdout
            candidate_revision = working_tree_identity(preimage_revision, candidate_diff)
        brief_base_revision = base_revision if accepted_base is None else accepted_base
        state = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                attempts=tuple(
                    replace(
                        value,
                        candidate_revision=candidate_revision if submitted else None,
                        base_revision=brief_base_revision,
                        branch=brief.branch,
                    )
                    if value.attempt_id == AttemptId("work-a-1")
                    else value
                    for value in state.lifecycle.attempts
                ),
            ),
        )
        initialize_database(roots, SQLITE_NOW)
        brief = replace_struct(
            brief,
            base_revision=brief_base_revision,
            checkout_selection=checkout_selection,
            scope=(*brief.scope, *additional_scope),
        )
        published_brief = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                brief.attempt_id,
                brief.artifact_revision,
                ".json",
                canonical_work_brief_bytes(brief),
            ),
        )
        brief_reference = replace(
            state.artifact_references[0],
            key=published_brief.key,
            revision=published_brief.revision,
            selector=published_brief.selector,
            content_sha256=published_brief.content_sha256,
            size_bytes=published_brief.size_bytes,
            owners=(
                artifact_identity.AttemptMembership(AttemptId(brief.attempt_id), artifact_identity.AttemptRole.SOURCE),
            ),
        )
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, replace(state, artifact_references=(brief_reference,)))
        attempt = next(value for value in state.lifecycle.attempts if value.attempt_id == AttemptId("work-a-1"))
        if submitted:
            self.accept_candidate_snapshot(
                roots,
                store,
                attempt,
                candidate_form,
                candidate_revision,
                candidate_diff,
                preimage_revision if candidate_form == "working-tree" else brief_base_revision,
                brief_base_revision,
                now,
            )
        if not local and review_condition != "missing":
            self._bind_fixture_brief_review(roots, store, attempt, brief, now, review_condition)
        attempt_root = roots.work_root / "attempts" / "work-a-1"
        attempt_root.mkdir(parents=True)
        (attempt_root / "result.md").write_text("candidate result\n", encoding="utf-8")
        (attempt_root / "review.md").write_text("implementation review\n", encoding="utf-8")
        checkpoint_id = brief.checkpoint.checkpoint_id
        payload = attempt_root / "accept-checkpoint.json"
        payload.write_text(
            json.dumps(
                {
                    "checkpoint": checkpoint_id,
                    "candidate": candidate_revision,
                    "evidence": "Accepted evidence.",
                }
            ),
            encoding="utf-8",
        )
        return CheckpointFixture(
            project,
            roots.work_root,
            store,
            brief,
            candidate_revision,
            candidate_diff,
            payload,
            call_native_tool,
            call_advertised_tool,
        )

    def accepted_package_fixture(
        self,
        *,
        local: bool = False,
        candidate_form: Literal["working-tree", "current-head"] = "working-tree",
        committed_context: bool = False,
        checkpoint_id: str | None = None,
    ) -> AcceptedPackageFixture:
        fixture = self.checkpoint_fixture(
            local=local,
            candidate_form=candidate_form,
            committed_context=committed_context,
            checkpoint_id=checkpoint_id,
        )
        self.record_commissioned_review(fixture, fixture.candidate_revision, "checkpoint-reviewer")
        self.accept_checkpoint(
            fixture,
            self.project_action(fixture, "accept-checkpoint:work-a-1"),
            fixture.payload,
        )
        reloaded = inspect_state(fixture.store)
        receipt = next(
            value for value in reloaded.transition_receipts if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        package_reference = next(
            value for value in reloaded.artifact_references if value.artifact_ref_id == receipt.artifact_ref_id
        )
        return AcceptedPackageFixture(
            fixture.project,
            fixture.work,
            fixture.store,
            fixture.brief,
            fixture.candidate_revision,
            fixture.candidate_bytes,
            fixture.payload,
            fixture.call_native_tool,
            fixture.call_advertised_tool,
            package_reference,
        )

    def rebind_after_checkpoint[T: CheckpointFixture](self, fixture: T) -> T:
        brief = replace_struct(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            checkpoint=replace_struct(fixture.brief.checkpoint, checkpoint_id="next-phase"),
        )
        published = fixture.call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": self.json_object(msgspec.to_builtins(brief)),
            },
        )
        self.assertEqual("committed", published["status"], published)
        result = self.transition_result(
            fixture,
            self.project_action(fixture, f"rebind-attempt:{brief.attempt_id}"),
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": self.json_object(published["reference"])["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", result["status"], result)
        return replace(fixture, brief=brief)

    def terminalize_brief[T: CheckpointFixture](self, fixture: T) -> T:
        return self.replace_brief_disposition(fixture, work_brief_models.TerminalCheckpointDisposition())

    def replace_brief_disposition[T: CheckpointFixture](
        self, fixture: T, disposition: work_brief_models.CheckpointDisposition
    ) -> T:
        checkpoint = fixture.brief.checkpoint
        latest = fixture.store.read_latest_artifact_reference(work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id)
        revision = fixture.brief.artifact_revision + 1 if latest is None else latest.revision + 1
        replacement = replace_struct(
            fixture.brief,
            artifact_revision=revision,
            checkpoint=replace_struct(checkpoint, disposition=disposition),
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        published = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                replacement.attempt_id,
                replacement.artifact_revision,
                ".json",
                canonical_work_brief_bytes(replacement),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            published,
            datetime.now(UTC),
            ownership=artifact_identity.source_artifact_owner(
                WorkItemId(replacement.item_id), AttemptId(replacement.attempt_id)
            ),
        )
        if isinstance(accepted, DecisionFailure):
            self.fail(str(accepted))
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE attempts SET brief_artifact_ref_id = ?, subject_revision = subject_revision + 1 "
                "WHERE attempt_id = ?",
                (int(accepted.reference.artifact_ref_id), fixture.brief.attempt_id),
            )
        return replace(fixture, brief=replacement)

    def package(self, fixture: AcceptedPackageFixture) -> work_brief_models.CheckpointReviewPackageV3:
        package = decode_canonical_checkpoint_review_package(
            read_artifact_bytes(fixture.work, fixture.package_reference.selector)
        )
        if isinstance(package, work_brief_models.ReviewEvidenceFailure):
            self.fail(str(package))
        return package

    def review_job_fixture(self, *, terminal: bool = False) -> tuple[AcceptedPackageFixture, int, int]:
        fixture = self.accepted_package_fixture()
        if terminal:
            fixture = self.terminalize_brief(self.rebind_after_checkpoint(fixture))
        package_receipt = next(
            value
            for value in inspect_state(fixture.store).transition_receipts
            if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        current_candidate = "b" * 40
        self.record_review_candidate(fixture, current_candidate)
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            revision = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()[0]
            correction_history_id = connection.execute("SELECT max(history_id) + 1 FROM transition_history").fetchone()[
                0
            ]
            connection.execute(
                """
                INSERT INTO transition_history(
                    history_id, project_revision, action_id, action_kind, subject_id,
                    artifact_ref_id, authorization_kind, actor_task_id, actor_host_id,
                    input_schema, input_json, outcome_schema, outcome_json, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    correction_history_id,
                    revision + 1,
                    "return-for-correction:work-a-1",
                    decision_models.ActionKind.RETURN_FOR_CORRECTION.value,
                    "work-a-1",
                    None,
                    decision_models.AuthorizationKind.PROJECT.value,
                    "review-owner",
                    "local",
                    "return-for-correction/v1",
                    '{"reason":"Fix the affected sibling."}',
                    "transition-receipt/v1",
                    history.encode_transition_receipt_outcome(
                        evidence="Fix the affected sibling.",
                        outcome=decision_models.ActionKind.RETURN_FOR_CORRECTION.value,
                        candidate="candidate-a",
                    ).decode(),
                    SQLITE_NOW.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE project_meta SET revision = ?, updated_at = ? WHERE singleton = 1",
                (revision + 1, SQLITE_NOW.isoformat()),
            )
            connection.commit()
        finally:
            connection.close()
        attempt_root = fixture.work / "attempts" / "work-a-1"
        (attempt_root / "result.md").write_text("candidate B result\n", encoding="utf-8")
        (attempt_root / "review.md").write_text(
            "Candidate: candidate-a\nFinding: affected sibling.\n", encoding="utf-8"
        )
        return fixture, int(package_receipt.history_id), correction_history_id

    def replace_artifact_bytes(
        self,
        fixture: CheckpointFixture,
        reference: stored_state.ArtifactReference,
        content: bytes,
    ) -> None:
        replace_artifact_payload(fixture.work, reference.selector, content)
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            connection.execute(
                "UPDATE artifact_refs SET content_sha256 = ?, size_bytes = ? WHERE artifact_ref_id = ?",
                (hashlib.sha256(content).hexdigest(), len(content), int(reference.artifact_ref_id)),
            )
            connection.execute(
                "UPDATE artifact_blobs SET content_encoding = 'raw', payload = ? WHERE artifact_ref_id = ?",
                (content, reference.artifact_ref_id),
            )
            connection.commit()
        finally:
            connection.close()

    def retain_v2_checkpoint(self, fixture: AcceptedPackageFixture) -> bytes:
        current = self.package(fixture)
        assert isinstance(current, work_brief_models.CheckpointReviewPackageV3)
        checkpoint = replace_struct(fixture.brief.checkpoint, checkpoint_id="historical-package")
        brief = replace_struct(
            fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1, checkpoint=checkpoint
        )
        roots = resolve_durable_roots(fixture.project)

        def accepted(
            role: Literal["accepted-brief", "candidate", "implementation-review", "result"],
            kind: work_models.ArtifactKind,
            key: str,
            revision: int,
            extension: str,
            content: bytes,
        ) -> work_brief_models.PortableArtifactIdentity:
            published = write_revision(roots, NewArtifact(kind, key, revision, extension, content))
            owner: artifact_identity.Ownership
            match role:
                case "accepted-brief":
                    owner = artifact_identity.AttemptMembership(
                        AttemptId(brief.attempt_id), artifact_identity.AttemptRole.SOURCE
                    )
                case "candidate":
                    owner = artifact_identity.CheckpointAddress(
                        AttemptId(brief.attempt_id),
                        CheckpointId(checkpoint.checkpoint_id),
                        artifact_identity.CheckpointRole.CANDIDATE,
                        revision,
                    )
                case "result":
                    owner = artifact_identity.CheckpointAddress(
                        AttemptId(brief.attempt_id),
                        CheckpointId(checkpoint.checkpoint_id),
                        artifact_identity.CheckpointRole.RESULT,
                        revision,
                    )
                case "implementation-review":
                    owner = artifact_identity.CheckpointAddress(
                        AttemptId(brief.attempt_id),
                        CheckpointId(checkpoint.checkpoint_id),
                        artifact_identity.CheckpointRole.REVIEW,
                        revision,
                    )
                case _ as unreachable:
                    assert_never(unreachable)
            reference = fixture.store.accept_artifact_reference(
                published, SQLITE_NOW, ownership=artifact_identity.ItemArtifactOwner(WorkItemId(brief.item_id), owner)
            )
            if isinstance(reference, DecisionFailure):
                self.fail(str(reference))
            return msgspec.convert(
                {
                    "role": role,
                    "kind": kind.value,
                    "key": key,
                    "revision": revision,
                    "selector": published.selector,
                    "content_sha256": published.content_sha256,
                    "size_bytes": published.size_bytes,
                },
                type=work_brief_models.PortableArtifactIdentity,
                strict=True,
            )

        brief_identity = accepted(
            "accepted-brief",
            work_models.ArtifactKind.BRIEF,
            brief.attempt_id,
            brief.artifact_revision,
            ".json",
            canonical_work_brief_bytes(brief),
        )
        prefix = f"{brief.attempt_id}-{checkpoint.checkpoint_id}"
        candidate_identity = accepted(
            "candidate", work_models.ArtifactKind.EVIDENCE, f"{prefix}-candidate", 1, ".patch", fixture.candidate_bytes
        )
        result_identity = accepted(
            "result",
            work_models.ArtifactKind.RESULT,
            f"{prefix}-result",
            1,
            ".md",
            read_artifact_bytes(fixture.work, current.result.selector),
        )
        review_identity = accepted(
            "implementation-review",
            work_models.ArtifactKind.EVIDENCE,
            f"{prefix}-review",
            1,
            ".md",
            read_artifact_bytes(fixture.work, current.implementation_review.selector),
        )
        checkpoint_identity = work_brief_models.CheckpointIdentity(
            checkpoint.checkpoint_id, hashlib.sha256(msgspec.json.encode(checkpoint, order="sorted")).hexdigest()
        )
        # The fixture supplies opaque historical bytes; production has no v2 semantic model.
        legacy = {
            "schema": "pinboard-checkpoint-review-package/v2",
            "attempt_id": brief.attempt_id,
            "item_id": brief.item_id,
            "candidate": current.candidate,
            "acceptance_evidence": current.acceptance_evidence,
            "accepted_scope": msgspec.to_builtins(current.accepted_scope),
            "checkpoint": msgspec.to_builtins(checkpoint_identity),
            "candidate_snapshot": msgspec.to_builtins(candidate_identity),
            "accepted_brief": msgspec.to_builtins(brief_identity),
            "result": msgspec.to_builtins(result_identity),
            "implementation_review": msgspec.to_builtins(review_identity),
            "verdict": "ready",
            "review_basis": msgspec.to_builtins(current.review_basis),
        }
        encoded = msgspec.json.encode(legacy, order="sorted") + b"\n"
        published_package = write_revision(
            roots, NewArtifact(work_models.ArtifactKind.EVIDENCE, f"{prefix}-review-package", 1, ".json", encoded)
        )
        accepted_package = fixture.store.accept_artifact_reference(
            published_package,
            SQLITE_NOW,
            ownership=artifact_identity.ItemArtifactOwner(
                WorkItemId(brief.item_id),
                artifact_identity.CheckpointAddress(
                    AttemptId(brief.attempt_id),
                    CheckpointId(checkpoint.checkpoint_id),
                    artifact_identity.CheckpointRole.PACKAGE,
                    1,
                ),
            ),
        )
        if isinstance(accepted_package, DecisionFailure):
            self.fail(str(accepted_package))
        package_reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE, published_package.key, 1
        )
        assert package_reference is not None
        with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            revision = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()[0] + 1
            receipt = connection.execute(
                """INSERT INTO transition_history(history_id, project_revision, action_id, action_kind, subject_id, artifact_ref_id, artifact_kind, authorization_kind, actor_task_id, actor_host_id, input_schema, input_json, outcome_schema, outcome_json, committed_at)
                SELECT (SELECT max(history_id) + 1 FROM transition_history), ?, action_id, action_kind, subject_id, ?, 'evidence', authorization_kind, actor_task_id, actor_host_id, input_schema, ?, outcome_schema, ?, committed_at FROM transition_history WHERE outcome_schema = 'checkpoint-acceptance/v2' LIMIT 1""",
                (
                    revision,
                    int(package_reference.artifact_ref_id),
                    msgspec.json.encode(
                        {
                            "candidate": current.candidate,
                            "checkpoint": checkpoint.checkpoint_id,
                            "evidence": current.acceptance_evidence,
                        },
                        order="sorted",
                    ).decode(),
                    msgspec.json.encode(
                        history.CheckpointAcceptanceOutcome(
                            current.candidate,
                            checkpoint.checkpoint_id,
                            current.acceptance_evidence,
                            "accept-checkpoint",
                        ),
                        order="sorted",
                    ).decode(),
                ),
            )
            connection.execute(
                "INSERT INTO checkpoint_acceptances(history_id, item_id, checkpoint_id) VALUES (?, ?, ?)",
                (receipt.lastrowid, brief.item_id, checkpoint.checkpoint_id),
            )
            connection.execute(
                "UPDATE project_meta SET revision = ?, updated_at = ? WHERE singleton = 1",
                (revision, SQLITE_NOW.isoformat()),
            )
        return encoded

    def replace_package(
        self,
        fixture: AcceptedPackageFixture,
        package: work_brief_models.CheckpointReviewPackageV3,
    ) -> None:
        self.replace_artifact_bytes(
            fixture,
            fixture.package_reference,
            canonical_checkpoint_review_package_bytes(package),
        )
