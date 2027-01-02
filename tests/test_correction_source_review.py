import contextlib
import dataclasses
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timedelta, tzinfo
from itertools import count, pairwise
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard.adapters import dispatch_operations
from pinboard.adapters.files import brief_sources, root
from pinboard.adapters.files.brief_sources import observe_checkout_brief_source
from pinboard.adapters.files.errors import RootError, RootErrorCode
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteEvidenceSnapshot, SQLiteWorkStore
from pinboard.application import (
    action_models,
    artifact_identity,
    candidate_snapshots,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application import (
    dispatch as application_dispatch,
)
from pinboard.application.artifact_publication import ArtifactAcceptanceFailure
from pinboard.application.brief_source_models import (
    AuthoritySelector,
    BriefSourceFailure,
    BriefSourceResult,
    SelectedBriefSource,
    parse_authority_selector,
)
from pinboard.application.brief_sources import AbsentBriefSource
from pinboard.application.dispatch_models import DispatchArtifactPort
from pinboard.application.ports import EvidenceSelectionSnapshot, WorkStore
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CheckpointId, HistoryId, ReviewId, WorkItemId
from pinboard.mcp import contracts, server
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import job_operations as mcp_jobs
from pinboard.mcp.contracts import JsonValue
from tests import test_dispatch
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload
from tests.candidate_diff_support import historical_candidate_diffs
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport, seed_brief_review_binding
from tests.native_support import advertised_reply, call_advertised_tool, validate_advertised_result
from tests.sqlite_support import (
    block_sqlite_commit,
    inspect_state,
    trace_evidence_read,
)
from tests.support import HOLD_UNBLOCKER, SQLITE_NOW, JsonObject
from tests.test_merge_delta_and_refresh_base import _git
from tests.work_brief_support import (
    correction_dispatch_review,
    ready_review,
    set_correction_contract_review,
    work_a_brief,
)

EXTERNAL_AUTHORITY = "# Architecture\n\n## Contract\n\nChanged outside the attempt.\n"
# Each change loses the cited selection of the fixture's architecture.md. A None text deletes the file.
REMOVED_SELECTIONS: tuple[tuple[str, str, str | None], ...] = (
    ("deleted file", "architecture.md#Contract", None),
    ("shortened range", "/lines/3-5:architecture.md", "# Architecture\n\n## Contract\n"),
    ("removed heading", "architecture.md#Contract", "# Architecture\n"),
    ("renamed heading", "architecture.md#Contract", "# Architecture\n\n## Agreement\n\nTyped JSON is canonical.\n"),
)


class CorrectionSourceReviewTest(CheckpointPackageSupport):
    def test_correction_dispatch_recovers_after_binding_and_prompt_contention(self) -> None:
        self.fixed_native_time()
        fixture = self.correction_fixture(review_condition="missing")
        _, choice = self.submit_and_return(fixture, "binding-contention", committed=True)
        binding_failure = self.dispatch_binding_busy(fixture, choice)
        self.assertEqual(["accepted-artifact-reference", "ledger"], binding_failure["changed_surfaces"])
        attempt = inspect_state(fixture.store).lifecycle.attempts[0]
        self.assertIsNone(fixture.store.read_brief_review_binding(attempt.brief_artifact_ref_id))
        accept = SQLiteWorkStore.accept_artifact_reference

        def block_prompt[**Params, Result](operation: Callable[Params, Result]) -> Callable[Params, Result]:
            def commit(*args: Params.args, **kwargs: Params.kwargs) -> Result:
                with block_sqlite_commit(fixture.work / "state.sqlite3"):
                    return operation(*args, **kwargs)

            return commit

        # The correction and plain review references already exist, so only the prompt tries acceptance.
        with patch.object(
            SQLiteWorkStore, "accept_artifact_reference", autospec=True, side_effect=block_prompt(accept)
        ):
            prompt_failure = self.dispatch_native(fixture, choice)
        self.assertEqual("STORAGE_BUSY", prompt_failure["code"])
        self.assertEqual("retry-same-input", prompt_failure["retry"])
        self.assertEqual(["ledger"], prompt_failure["changed_surfaces"])
        facts = tuple(self.json_object(fact) for fact in self.json_array(prompt_failure["observed"]))
        self.assertEqual(
            {"binding_review_selector", "artifact_selector", "inspection_tool", "inspection_input"},
            {fact["field"] for fact in facts},
        )
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        binding = fresh.read_brief_review_binding(attempt.brief_artifact_ref_id)
        self.assertIsNotNone(binding)
        ready = self.dispatch_native(fixture, choice)
        self.assertEqual("ready", ready["status"], ready)
        self.assertEqual(["accepted-artifact-reference", "ledger"], ready["changed_surfaces"])
        self.assertEqual(binding, fresh.read_brief_review_binding(attempt.brief_artifact_ref_id))
        self.assertEqual([], self.dispatch_native(fixture, choice)["changed_surfaces"])
        self.assert_divergent_dispatch_refused(fixture, choice)

    def test_return_preflight_refuses_incompatible_interrupted_coverage_before_projection(self) -> None:
        for route in ("current", "historical"):
            with self.subTest(route=route):
                fixture = self.correction_fixture(review_condition="missing")
                history, original = self.submit_and_return(fixture, "interrupted-return", committed=True)
                candidate = fixture.project / "tests" / "test_only.py"
                if route == "historical":
                    fixture, _ = self.bind_replacement(
                        fixture,
                        msgspec.structs.replace(fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1),
                    )
                    _, first_head = root.observe_candidate_checkout_identity(fixture.project)
                    first = self.readiness_choice(fixture, history, first_head)
                else:
                    first = self.current_candidate_choice(fixture, history, original)
                interrupted = self.dispatch_binding_busy(fixture, first, begin=True)
                self.assertEqual("failed-after-publication", interrupted["status"], interrupted)
                if route == "historical":
                    collision = deepcopy(first)
                    collision["review_id"] = "different-assessment-of-same-proof"
                    self.json_object(collision["brief_review"])["assessment"] = (
                        "Different assessment of the exact candidate."
                    )
                    refused = self.dispatch_native(fixture, collision)
                    self.assertEqual(
                        ("failed-after-publication", "DISPATCH_BRIEF_REVIEW_COLLISION", "committed"),
                        (refused["status"], refused["code"], refused["effect"]),
                        refused,
                    )

                baseline = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
                attempt = baseline.lifecycle.attempts[0]
                self.assertIsNone(fixture.store.read_brief_review_binding(attempt.brief_artifact_ref_id))
                label = str(self.project_action(fixture, "dispatch:work-a-1")["label"])
                self.assertIn("exact ready review to finish binding", label)
                self.assertIn("publish a new brief revision and rebind", label)

                prior = candidate.read_bytes()
                candidate.write_bytes(prior + b"\nassert 'another assessed candidate'\n")
                if route == "historical":
                    next_head = self.commit_all(fixture.project, "Another independently assessed candidate")
                    second = self.readiness_choice(fixture, history, next_head)
                    assessment = self.json_object(second["brief_review"])
                else:
                    second = self.current_candidate_choice(fixture, history, original)
                    assessment = self.json_object(self.json_object(second["brief_review"])["source_review"])
                assessment["reviewer_task_id"] = "different-independent-reviewer"
                second["review_id"] = "different-return-assessment"
                self.assert_incompatible_coverage_unchanged(fixture, second, baseline)

                # Retry on the assessed checkout that published the interrupted evidence.
                if route == "historical":
                    first_head = first["current_candidate"]
                    assert isinstance(first_head, str)
                    _git(fixture.project, "reset", "--hard", first_head)
                else:
                    candidate.write_bytes(prior)
                ready = self.dispatch_native(fixture, first)
                self.assertEqual("replacement-ready" if route == "historical" else "ready", ready["status"], ready)
                self.assertIsNotNone(fixture.store.read_brief_review_binding(attempt.brief_artifact_ref_id))
                self.assertEqual("unchanged", self.dispatch_native(fixture, first)["effect"])
                self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
                self.assertEqual("pinboard-project-export/v13", self.run_json_cli(*fixture.common, "export")["schema"])

    def assert_incompatible_coverage_unchanged(
        self, fixture: CheckpointFixture, choice: JsonObject, baseline: stored_state.StoredWorkState
    ) -> None:
        inputs = fixture.work / "views" / "artifact-inputs"
        for path in inputs.glob("*.json"):
            path.unlink()
        before = {path.name: path.read_bytes() for path in inputs.iterdir()}
        rejected = self.dispatch_native(fixture, choice)
        self.assertEqual(
            ("rejected", "DISPATCH_BRIEF_REVIEW_COLLISION", "unchanged", []),
            (rejected["status"], rejected["code"], rejected["effect"], rejected["changed_surfaces"]),
            rejected,
        )
        self.assertIn("Publish a new brief revision and rebind", str(rejected["message"]))
        self.assertEqual(baseline, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
        self.assertEqual(before, {path.name: path.read_bytes() for path in inputs.iterdir()})

    def test_second_current_candidate_assessment_keeps_the_accepted_brief_binding(self) -> None:
        fixture = self.correction_fixture(review_condition="missing")
        history, original = self.submit_and_return(fixture, "returned", committed=True)
        brief_ref = inspect_state(fixture.store).lifecycle.attempts[0].brief_artifact_ref_id
        first = self.current_candidate_choice(fixture, history, original)
        self.assertEqual("ready", self.dispatch_native(fixture, first)["status"])
        incumbent = fixture.store.read_brief_review_binding(brief_ref)
        self.assertIsNotNone(incumbent)

        self.change_architecture(fixture, "# Architecture\n\n## Contract\n\nAn independently reassessed candidate.\n")
        second = self.current_candidate_choice(fixture, history, original)
        assessed = self.json_object(self.json_object(second["brief_review"])["source_review"])
        assessed["reviewer_task_id"] = "second-independent-reviewer"
        second["review_id"] = "second-assessment-on-same-return"
        self.assertEqual(first["receipt"], second["receipt"])
        self.assertNotEqual(
            self.json_object(first["brief_review"])["current_candidate"],
            self.json_object(second["brief_review"])["current_candidate"],
        )
        stale = deepcopy(second)
        original_review = self.json_object(self.json_object(first["brief_review"])["source_review"])
        stale_review = self.json_object(self.json_object(stale["brief_review"])["source_review"])
        original_contract = self.json_object(original_review["contract_review"])
        stale_contract = self.json_object(stale_review["contract_review"])
        self.assertNotEqual(original_contract["accepted_brief_sha256"], stale_contract["accepted_brief_sha256"])
        stale_review["contract_review"] = original_contract
        before = inspect_state(fixture.store)
        rejected = self.dispatch_native(fixture, stale)
        self.assertEqual(("DISPATCH_BRIEF_REVIEW_STALE", "unchanged"), (rejected["code"], rejected["effect"]), rejected)
        self.assertEqual(before, inspect_state(fixture.store))

        ready = self.dispatch_native(fixture, second)
        self.assertEqual(("ready", "committed"), (ready["status"], ready["effect"]), ready)
        reopened = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertEqual(incumbent, reopened.read_brief_review_binding(brief_ref))
        new_references = set(inspect_state(reopened).artifact_references) - set(before.artifact_references)
        (proof,) = (reference for reference in new_references if "-brief-review-" in reference.key)
        self.assertIn(b"second-independent-reviewer", read_artifact_bytes(fixture.work, proof.selector))
        self.assertEqual("unchanged", self.dispatch_native(fixture, second)["effect"])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v13", self.run_json_cli(*fixture.common, "export")["schema"])

    def test_candidate_only_assessment_leaves_the_accepted_brief_unbound(self) -> None:
        fixture = self.correction_fixture(review_condition="missing")
        history, original = self.submit_and_return(fixture, "returned", committed=True)
        self.change_architecture(fixture, "# Architecture\n\n## Contract\n\nA candidate-only authority digest.\n")
        choice = self.current_candidate_choice(fixture, history, original)
        attempt = inspect_state(fixture.store).lifecycle.attempts[0]
        ready = self.dispatch_native(fixture, choice)
        self.assertEqual("ready", ready["status"], ready)
        self.assertEqual("unchanged", self.dispatch_native(fixture, choice)["effect"])
        reopened = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertIsNone(reopened.read_brief_review_binding(attempt.brief_artifact_ref_id))
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v13", self.run_json_cli(*fixture.common, "export")["schema"])

        candidate = self.submit_review(fixture, "candidate-only coverage", "correction-worker")
        self.record_commissioned_review(fixture, candidate, "candidate-reviewer")
        protected = inspect_state(reopened)
        refused = fixture.call_native_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "project",
                    "action_id": {"kind": "accept-checkpoint", "subject": fixture.brief.attempt_id},
                },
            },
        )
        self.assertEqual(("ACTION_NOT_AVAILABLE", "unchanged"), (refused["code"], refused["effect"]), refused)
        self.assertEqual(protected, inspect_state(reopened))

        returned = self._return_pf(
            fixture, "Repair the test-only candidate.", "new brief coverage", approved_candidate=candidate
        )
        self.assertEqual("committed", returned["status"], returned)
        later_history = returned["history_id"]
        assert isinstance(later_history, int)
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1)
        rebound, reference = self.bind_replacement(fixture, replacement)
        choice = self.readiness_choice(rebound, later_history, candidate)
        set_correction_contract_review(self.json_object(choice["brief_review"]), ready_review(replacement))
        ready = self.dispatch_native(rebound, choice)
        self.assertEqual("replacement-ready", ready["status"], ready)
        replacement_ref_id = reference["artifact_ref_id"]
        assert isinstance(replacement_ref_id, int)
        self.assertIsNotNone(reopened.read_brief_review_binding(ArtifactRefId(replacement_ref_id)))
        self.assertIsNone(reopened.read_brief_review_binding(attempt.brief_artifact_ref_id))
        candidate = self.submit_review(rebound, "valid brief and candidate coverage", "replacement-worker")
        self.record_commissioned_review(rebound, candidate, "replacement-candidate-reviewer")
        accepted = self.transition_result(
            rebound,
            self.project_action(rebound, "accept-checkpoint:work-a-1"),
            {
                "checkpoint": replacement.checkpoint.checkpoint_id,
                "candidate": candidate,
                "evidence": "Verified coverage after rebind.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v13", self.run_json_cli(*fixture.common, "export")["schema"])

    def test_late_correction_reads_report_committed_effects_under_sqlite_contention(self) -> None:
        self.fixed_native_time()
        for invocation in (1, 2):
            with self.subTest(invocation=invocation):
                fixture = self.correction_fixture(review_condition="missing")
                _, choice = self.submit_and_return(fixture, "late-read", committed=True)
                self.check_late_correction_read(fixture, choice, invocation)

    def check_late_correction_read(self, fixture: CheckpointFixture, choice: JsonObject, invocation: int) -> None:
        database = fixture.work / "state.sqlite3"
        calls = 0

        def block_read[**Params, Result](operation: Callable[Params, Result]) -> Callable[Params, Result]:
            def blocked(*args: Params.args, **kwargs: Params.kwargs) -> Result:
                nonlocal calls
                calls += 1
                if calls == invocation:
                    with (
                        contextlib.closing(sqlite3.connect(database, isolation_level=None)) as other,
                        patch("pinboard.adapters.sqlite.database.BUSY_TIMEOUT_MS", 0),
                    ):
                        self.assertEqual("delete", other.execute("PRAGMA journal_mode = DELETE").fetchone()[0])
                        other.execute("BEGIN EXCLUSIVE")
                        return operation(*args, **kwargs)
                return operation(*args, **kwargs)

            return blocked

        operation = block_read(dispatch_operations._recheck_published_correction)
        with patch.object(dispatch_operations, "_recheck_published_correction", side_effect=operation):
            failure = self.dispatch_native(fixture, choice)
        self.assertEqual(invocation, calls)
        self.assertEqual("DISPATCH_REVIEW_READ_FAILED", failure["code"], failure)
        self.assertEqual(("committed", "do-not-retry"), (failure["effect"], failure["retry"]))
        self.assertEqual(["accepted-artifact-reference", "ledger"], failure["changed_surfaces"])
        observed = {
            fact["field"]: fact["value"]
            for entry in self.json_array(failure["observed"])
            for fact in (self.json_object(entry),)
        }
        published = {"published_review_selector", "published_ready_review_selector", "binding_review_selector"}
        if invocation == 2:
            published.add("published_prompt_selector")
        self.assertEqual(published | {"inspection_tool", "inspection_input"}, observed.keys())
        fresh = SQLiteWorkStore(database)
        snapshot = inspect_state(fresh)
        binding = fresh.read_brief_review_binding(snapshot.lifecycle.attempts[0].brief_artifact_ref_id)
        assert binding is not None
        reference = fresh.read_artifact_reference_by_id(binding.review_artifact_ref_id)
        assert reference is not None
        self.assertEqual(reference.selector, observed["binding_review_selector"])
        self.assertLessEqual(
            {observed[key] for key in published}, {value.selector for value in snapshot.artifact_references}
        )
        inspection = fixture.call_native_tool(
            server.ATTEMPT_INSPECT_TOOL, self.json_object(json.loads(str(observed["inspection_input"])))
        )
        self.assertEqual("ok", inspection["status"], inspection)

    def assert_divergent_dispatch_refused(self, fixture: CheckpointFixture, choice: JsonObject) -> None:
        database = fixture.work / "state.sqlite3"
        fresh = SQLiteWorkStore(database)
        state = inspect_state(fresh)
        attempt = state.lifecycle.attempts[0]
        binding = fresh.read_brief_review_binding(attempt.brief_artifact_ref_id)
        assert binding is not None
        other = next(
            ref
            for ref in state.artifact_references
            if ref.kind == work_models.ArtifactKind.EVIDENCE and ref.artifact_ref_id != binding.review_artifact_ref_id
        )
        competing = dataclasses.replace(binding, review_artifact_ref_id=other.artifact_ref_id)
        seed_brief_review_binding(database, competing)
        self.assertIn(
            "Publish a new brief revision and rebind", str(self.project_action(fixture, "dispatch:work-a-1")["label"])
        )
        rejected = self.dispatch_native(fixture, choice)
        self.assertEqual(
            ("STALE_ACTION", "unchanged", "refresh-action"),
            (rejected["code"], rejected["effect"], rejected["retry"]),
            rejected,
        )
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertIn("Publish a new brief revision and rebind", str(rejected["message"]))
        self.assertEqual(competing, fresh.read_brief_review_binding(attempt.brief_artifact_ref_id))

    def dispatch_binding_busy(
        self, fixture: CheckpointFixture, choice: JsonObject, *, begin: bool = False
    ) -> JsonObject:
        bind = SQLiteWorkStore.record_dispatch_review_binding

        def blocked(
            writer: SQLiteWorkStore,
            binding: work_models.BriefReviewBinding,
            action: decision_models.DispatchAction,
        ) -> DecisionResult[bool, DecisionFailureCode]:
            if begin:
                with (
                    contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3", isolation_level=None)) as other,
                    patch("pinboard.adapters.sqlite.database.BUSY_TIMEOUT_MS", 0),
                ):
                    other.execute("BEGIN IMMEDIATE")
                    return bind(writer, binding, action)
            with block_sqlite_commit(fixture.work / "state.sqlite3"):
                return bind(writer, binding, action)

        with patch.object(SQLiteWorkStore, "record_dispatch_review_binding", autospec=True, side_effect=blocked):
            failure = self.dispatch_native(fixture, choice)
        self.assertEqual(
            "STORAGE_BUSY" if self.json_array(failure["changed_surfaces"]) else "DISPATCH_BINDING_FAILED",
            failure["code"],
        )
        self.assertEqual("retry-same-input", failure["retry"])
        return failure

    def test_brief_entry_refuses_an_owner_no_runtime_can_issue(self) -> None:
        self.fixed_native_time()
        fixture = self.correction_fixture()
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        database = fixture.work / "state.sqlite3"
        for owner in ("owner/other", ".."):
            with self.subTest(owner=owner):
                brief = msgspec.structs.replace(
                    fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1, owner_task_id=owner
                )
                before = inspect_state(SQLiteWorkStore(database))
                files_before = sorted((fixture.work / "artifacts").rglob("*"))

                published = fixture.call_advertised_tool(
                    server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(brief)}
                )

                self.assertEqual("rejected", published["status"], published)
                self.assertIn("owner_task_id", str(published["message"]))
                after = inspect_state(SQLiteWorkStore(database))
                self.assertEqual(before.artifact_references, after.artifact_references)
                self.assertEqual(before.lifecycle.project.revision, after.lifecycle.project.revision)
                self.assertEqual(files_before, sorted((fixture.work / "artifacts").rglob("*")))
                decoded = work_briefs.decode_canonical_accepted_brief(work_briefs.canonical_work_brief_bytes(brief))
                assert isinstance(decoded, work_brief_models.WorkBriefFailure)
                self.assertIn("owner_task_id", decoded.message)

    def test_sdk_correction_dispatch_preserves_historical_diff_evidence_across_abbreviation_changes(self) -> None:
        self.fixed_native_time()
        for abbreviation, committed in (("7", False), ("8", False), ("7", True), ("8", True)):
            with self.subTest(abbreviation=abbreviation, committed=committed):
                fixture = self.correction_fixture()
                with historical_candidate_diffs(abbreviation):
                    history_id, choice = self.submit_and_return(fixture, "historical", committed=committed)
                context = fixture.store.read_returned_candidate_context(AttemptId("work-a-1"), HistoryId(history_id))
                assert context is not None and context.returned_candidate_snapshot is not None
                reference = context.returned_candidate_snapshot.reference
                original = read_artifact_bytes(fixture.work, reference.selector)
                snapshot = candidate_snapshots.decode_candidate_snapshot(original)
                subprocess.run(["git", "config", "core.abbrev", "no"], cwd=fixture.project, check=True)
                result = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                )
                self.assertEqual("ready", result["status"], result)
                self.assertEqual(original, read_artifact_bytes(fixture.work, reference.selector))
                self.assertEqual(reference.content_sha256, hashlib.sha256(original).hexdigest())
                self.assertEqual(reference.size_bytes, len(original))
                reloaded = dispatch_operations.read_returned_evidence(
                    SQLiteWorkStore(fixture.work / "state.sqlite3"),
                    AttemptId("work-a-1"),
                    HistoryId(history_id),
                )
                assert not isinstance(reloaded, dispatch_operations.CorrectionReadFailure)
                self.assertEqual(snapshot, reloaded.snapshot)

    def correction_fixture(
        self,
        *,
        review_condition: Literal["ready", "missing", "malformed", "stale", "wrong-owner"] = "ready",
        test_baseline: str = "assert True\n",
        base_authority: str | None = None,
    ) -> CheckpointFixture:
        """Return the fixture candidate for correction on an accepted base that already holds the test file.

        A drifted authority gives the accepted base reviewed-source bytes that differ from the brief's pin, so any
        difference from the pin is external drift rather than the returned candidate's own edit.
        """

        drift = () if base_authority is None else (("architecture.md", base_authority),)
        fixture = self.checkpoint_fixture(
            review_condition=review_condition,
            base_files=(("tests/test_only.py", test_baseline), *drift),
        )
        payload = fixture.work / "bootstrap-return.json"
        payload.write_text('{"reason":"Prepare the real correction scenario."}', encoding="utf-8")
        self.transition_json(fixture, self.project_action(fixture, "return-for-correction:work-a-1"), payload)
        (fixture.project / "tracked.txt").write_text("base\n", encoding="utf-8")
        return fixture

    def submit_and_return(
        self,
        fixture: CheckpointFixture,
        label: str,
        *,
        committed: bool,
        reason: str = "Repair the test-only candidate.",
        approved: bool = False,
    ) -> tuple[int, JsonObject]:
        (fixture.project / "tests" / "test_only.py").write_text(f"assert {label!r}\n", encoding="utf-8")
        candidate = (
            self.commit_all(fixture.project, label)
            if committed
            else root.read_working_tree_candidate(fixture.project).identity
        )
        lease = self.native_attempt_acquire(fixture, label)
        action = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        payload = fixture.work / "submit.json"
        payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
        self.transition_json(fixture, action, payload)
        context = SQLiteWorkStore(fixture.work / "state.sqlite3").read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert context is not None
        reference = context.reference
        receipt = self._return_pf(fixture, reason, label, approved_candidate=candidate if approved else None)
        self.assertEqual("committed", receipt["status"], receipt)
        history_id = receipt["history_id"]
        assert isinstance(history_id, int)
        return history_id, self.correction_choice(fixture, label, reference, history_id, reason)

    def correction_choice(
        self,
        fixture: CheckpointFixture,
        label: str,
        reference: stored_state.ArtifactReference,
        history_id: int,
        reason: str,
    ) -> JsonObject:
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authorities: list[work_brief_models.ReviewedAuthority] = []
        for authority in checkpoint.reviewed_authorities:
            selector = parse_authority_selector(authority.selector)
            assert not isinstance(selector, BriefSourceFailure)
            selected = observe_checkout_brief_source(fixture.project, selector, True)
            assert not isinstance(selected, BriefSourceFailure)
            if isinstance(selected, AbsentBriefSource):
                authorities.append(authority)
                continue
            authorities.append(
                msgspec.structs.replace(authority, reviewed_sha256=hashlib.sha256(selected.content).hexdigest())
            )
        effective_brief = msgspec.structs.replace(
            fixture.brief, checkpoint=msgspec.structs.replace(checkpoint, reviewed_authorities=tuple(authorities))
        )
        review = work_brief_models.CorrectionSourceReview(
            "pinboard-correction-source-review/v1",
            msgspec.json.decode(ready_review(effective_brief), type=work_brief_models.WorkBriefReview),
            work_brief_models.PortableArtifactIdentity(
                "candidate",
                "evidence",
                reference.key,
                reference.revision,
                reference.selector,
                reference.content_sha256,
                reference.size_bytes,
            ),
            action_models.ReasonInputPayload(reason),
            "The complete accepted starting snapshot includes the changed test; the proposed repair preserves the reviewed contracts.",
        )
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=fixture.brief.branch,
            starting_revision=fixture.brief.base_revision,
        )
        choice = msgspec.to_builtins(
            {
                "kind": "correction",
                "receipt": {
                    "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                    "subject_revision": action["subject_revision"],
                },
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "environment": environment,
                "prompt": None,
                "brief_review": correction_dispatch_review(review),
                "review_id": label,
                "correction_history_id": history_id,
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(choice, dict)
        return choice

    def dispatch_native(self, fixture: CheckpointFixture, choice: JsonObject) -> JsonObject:
        return mcp_execution.wire_content(
            mcp_jobs._dispatch_job(
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                mcp_execution.CancellationToken(),
            ).record
        )

    def reuse_choice(self, fixture: CheckpointFixture, choice: JsonObject) -> JsonObject:
        selected = deepcopy(choice)
        original = self.json_object(selected["brief_review"])
        selected["kind"] = "reuse-correction"
        selected["brief_review"] = {
            "schema": "pinboard-correction-source-review/v2",
            "accepted_brief_sha256": hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest(),
            "reviewer_task_id": original["reviewer_task_id"],
            "starting_candidate": original["starting_candidate"],
            "correction_input": original["correction_input"],
            "assessment": original["assessment"],
        }
        return selected

    def fixed_native_time(self) -> None:
        for module in (
            "pinboard.mcp.mutation_operations",
            "pinboard.mcp.read_operations",
            "pinboard.mcp.job_operations",
            "tests.checkpoint_support",
        ):
            clock = self.enterContext(patch(f"{module}.datetime", wraps=datetime))
            clock.now.return_value = SQLITE_NOW

    def pause_and_resume(self, fixture: CheckpointFixture, rounds: int) -> CheckpointFixture:
        action = self.project_action(fixture, "close:work-c")
        closed = fixture.call_native_tool(
            server.CLOSE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                "payload": {
                    "outcome": "done",
                    "reason": "The prerequisite is satisfied.",
                    "human_decision": "Close the satisfied prerequisite.",
                },
                "actor_task_id": "review-owner",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", closed["status"], closed)
        for _ in range(rounds):
            paused = self.transition_result(
                fixture,
                self.project_action(fixture, "pause:work-a-1"),
                {"reason": "Wait for the maintainer.", "unblocker": HOLD_UNBLOCKER},
            )
            self.assertEqual("committed", paused["status"], paused)
            resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), {})
            self.assertEqual("committed", resumed["status"], resumed)
        return dataclasses.replace(fixture, store=SQLiteWorkStore(fixture.work / "state.sqlite3"))

    def test_native_correction_survives_same_brief_pause_resume_with_fresh_dispatch_receipt(self) -> None:
        self.fixed_native_time()
        for rounds, reuse in ((1, False), (3, False), (1, True), (3, True)):
            with self.subTest(rounds=rounds, reuse=reuse):
                fixture = self.correction_fixture()
                history_id, choice = self.submit_and_return(fixture, "paused-test", committed=True)
                if reuse:
                    choice = self.reuse_choice(fixture, choice)
                fixture = self.pause_and_resume(fixture, rounds)
                before = inspect_state(fixture.store)
                context = fixture.call_native_tool(
                    server.CORRECTION_CONTEXT_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "correction_history_id": history_id,
                    },
                )
                self.assertEqual("ready", context["status"], context)
                self.assertEqual(history_id, context["correction_history_id"])
                self.assertEqual("Repair the test-only candidate.", context["correction_reason"])
                self.assertEqual(before, inspect_state(fixture.store))
                stale = self.dispatch_native(fixture, choice)
                self.assertEqual("STALE_ACTION", stale["code"], stale)
                self.assertEqual(before, inspect_state(fixture.store))
                action = self.project_action(fixture, "dispatch:work-a-1")
                choice["receipt"] = {
                    "action_id": action["action_id"],
                    "subject_revision": action["subject_revision"],
                }
                dispatched = fixture.call_native_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                )
                self.assertEqual("ready", dispatched["status"], dispatched)

    def test_multiline_return_reason_reaches_correction_context_and_dispatch_unchanged(self) -> None:
        self.fixed_native_time()
        reason = (
            "The test-only candidate drops one assertion.\n\n"
            "Problem:\n- `tests/test_only.py` asserts a label.\nFix:\n1. Restore the assertion.\n\n"
            "References: review.md finding 1."
        )
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                fixture = self.correction_fixture()
                history_id, choice = self.submit_and_return(fixture, "multiline", committed=True, reason=reason)
                if reuse:
                    choice = self.reuse_choice(fixture, choice)
                context = fixture.call_advertised_tool(
                    server.CORRECTION_CONTEXT_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "correction_history_id": history_id,
                    },
                )
                self.assertEqual(reason, context["correction_reason"])
                dispatched = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                )
                self.assertEqual("ready", dispatched["status"], dispatched)
                prompt_reference = self.json_object(dispatched["prompt_reference"])
                prompt = read_artifact_bytes(fixture.work, str(prompt_reference["selector"])).decode("utf-8")
                self.assertIn(
                    f"- Canonical return reason (JSON string): {msgspec.json.encode(reason).decode()}\n", prompt
                )

    def test_accepted_continuation_supersedes_paused_correction_return(self) -> None:
        self.fixed_native_time()
        fixture = self.correction_fixture()
        history_id, choice = self.submit_and_return(fixture, "returned-test", committed=True)
        fixture = self.pause_and_resume(fixture, 1)
        (fixture.project / "tests" / "test_only.py").write_text("assert 'corrected'\n", encoding="utf-8")
        candidate = self.commit_all(fixture.project, "corrected candidate")
        lease = self.native_attempt_acquire(fixture, "correction-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
            {"candidate": candidate},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        self.record_commissioned_review(fixture, candidate, "independent-reviewer")
        continued = self.transition_result(
            fixture,
            self.project_action(fixture, "accept-review-and-continue:work-a-1"),
            {"candidate": candidate, "evidence": "Accepted; continue the attempt."},
        )
        self.assertEqual("committed", continued["status"], continued)
        fixture = dataclasses.replace(fixture, store=SQLiteWorkStore(fixture.work / "state.sqlite3"))
        before = inspect_state(fixture.store)
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", context["code"], context)
        action = self.project_action(fixture, "dispatch:work-a-1")
        choice["receipt"] = {"action_id": action["action_id"], "subject_revision": action["subject_revision"]}
        dispatched = self.dispatch_native(fixture, choice)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", dispatched["code"], dispatched)
        self.assertEqual(before, inspect_state(fixture.store))

    def test_reuse_correction_requires_fresh_independent_candidate_assessment(self) -> None:
        fixture = self.correction_fixture()
        history_id, full = self.submit_and_return(fixture, "reuse-review", committed=True)
        choice = self.reuse_choice(fixture, full)
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertTrue(context["reuse_eligible"])
        self.assertEqual([], context["reuse_blockers"])
        before = inspect_state(fixture.store)
        changes: tuple[tuple[str, work_brief_models.WorkBriefJsonValue, str], ...] = (
            ("reviewer_task_id", fixture.brief.owner_task_id, "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT"),
            ("accepted_brief_sha256", "f" * 64, "DISPATCH_BRIEF_REVIEW_STALE"),
            ("correction_input", {"reason": "different"}, "DISPATCH_BRIEF_REVIEW_STALE"),
        )
        for field, value, code in changes:
            invalid = deepcopy(choice)
            self.json_object(invalid["brief_review"])[field] = value
            self.assertEqual(code, self.dispatch_native(fixture, invalid)["code"])
            self.assertEqual(before, inspect_state(fixture.store))
        invalid = deepcopy(choice)
        self.json_object(self.json_object(invalid["brief_review"])["starting_candidate"])["content_sha256"] = "f" * 64
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", self.dispatch_native(fixture, invalid)["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        malformed = deepcopy(choice)
        self.json_object(malformed["brief_review"])["unknown"] = True
        self.assertEqual("DISPATCH_INVALID", self.dispatch_native(fixture, malformed)["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        ready = fixture.call_native_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
        )
        self.assertEqual("ready", ready["status"])
        fresh = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        persisted = [
            read_artifact_bytes(fixture.work, reference.selector)
            for reference in fresh.artifact_references
            if reference.kind == work_models.ArtifactKind.EVIDENCE
            and b"pinboard-correction-source-review/v2" in read_artifact_bytes(fixture.work, reference.selector)
        ]
        self.assertEqual(1, len(persisted))
        decoded = msgspec.json.decode(persisted[0], type=work_brief_models.ReusedCoverageCorrectionReview)
        self.assertEqual(persisted[0], work_briefs.canonical_correction_source_review_bytes(decoded))

    def test_correction_authority_matrix(self) -> None:
        # Activation has its preparation fixture in test_first_worker_dispatch_recovery, ordinary/reviewed
        # dispatch in test_dispatch and a rebound return in cross_base_replacement_recovery.
        for drift in (False, True):
            for kind in ("correction", "reuse-correction", "candidate-correction"):
                with self.subTest(base_drift=drift, kind=kind):
                    fixture = self.correction_fixture(base_authority=EXTERNAL_AUTHORITY if drift else None)
                    text = "Typed JSON is canonical." if drift else "Candidate edit."
                    (fixture.project / "architecture.md").write_text(f"# Architecture\n\n## Contract\n\n{text}\n")
                    history, choice = self.submit_and_return(fixture, "matrix", committed=True)
                    set_correction_contract_review(
                        self.json_object(choice["brief_review"]), ready_review(fixture.brief)
                    )
                    if kind == "candidate-correction":
                        choice = self.current_candidate_choice(fixture, history, choice)
                    elif kind == "reuse-correction":
                        choice = self.reuse_choice(fixture, choice)
                    result = self.dispatch_native(fixture, choice)
                    if drift and kind == "reuse-correction":
                        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
                        self.assertEqual(
                            [
                                {
                                    "field": "reviewed_authorities.architecture.reviewed_sha256",
                                    "expected": hashlib.sha256(
                                        b"## Contract\n\nTyped JSON is canonical.\n"
                                    ).hexdigest(),
                                    "observed": hashlib.sha256(
                                        b"## Contract\n\nChanged outside the attempt.\n"
                                    ).hexdigest(),
                                }
                            ],
                            result["mismatches"],
                        )
                    else:
                        self.assertEqual("ready", result["status"], result)

    def removal_fixture(self, selector: str) -> CheckpointFixture:
        """Pin the fixture's contract through the given selector. Its heading and line range select equal bytes."""

        def selected_brief(project: Path) -> work_brief_models.WorkBrief:
            brief = work_a_brief(project)
            checkpoint = brief.checkpoint
            assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
            authority = msgspec.structs.replace(checkpoint.reviewed_authorities[0], selector=selector)
            return msgspec.structs.replace(
                brief, checkpoint=msgspec.structs.replace(checkpoint, reviewed_authorities=(authority,))
            )

        with patch("tests.checkpoint_support.work_a_brief", selected_brief):
            return self.correction_fixture()

    def change_architecture(self, fixture: CheckpointFixture, text: str | None) -> None:
        source = fixture.project / "architecture.md"
        if text is None:
            source.unlink()
        else:
            source.write_text(text, encoding="utf-8")

    def correction_contexts(self, fixture: CheckpointFixture, history_id: int) -> tuple[JsonObject, JsonObject]:
        roots: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
        }
        return (
            fixture.call_native_tool(server.CORRECTION_CONTEXT_TOOL, roots | {"correction_history_id": history_id}),
            fixture.call_native_tool(
                server.RETURN_CONTEXT_TOOL,
                roots | {"selection": {"kind": "current-candidate", "return_history_id": history_id}},
            ),
        )

    def test_returned_removals_require_full_correction(self) -> None:
        for removal, selector, text in REMOVED_SELECTIONS:
            with self.subTest(removal=removal):
                fixture = self.removal_fixture(selector)
                self.change_architecture(fixture, text)
                history_id, full = self.submit_and_return(fixture, "removal", committed=True)
                exact, current = self.correction_contexts(fixture, history_id)
                self.assertEqual("ready", current["status"], current)
                for context in (exact, self.json_object(self.json_object(current["context"])["review_context"])):
                    self.assertFalse(context["reuse_eligible"], context)
                    self.assertIn(selector, str(context["reuse_blockers"]))
                    # The accepted pin survives the removal.
                    self.assertEqual(
                        fixture.brief,
                        msgspec.convert(context["effective_brief"], type=work_brief_models.WorkBrief, strict=True),
                    )
                before = inspect_state(fixture.store)
                reuse = self.dispatch_native(fixture, self.reuse_choice(fixture, full))
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", reuse["code"], reuse)
                self.assertIn(
                    {"field": "removed_authority_selectors", "value": selector}, self.json_array(reuse["observed"])
                )
                self.assertEqual(before, inspect_state(fixture.store))
                for choice in (full, self.current_candidate_choice(fixture, history_id, full)):
                    ready = self.dispatch_native(fixture, choice)
                    self.assertEqual("ready", ready["status"], ready)

    def test_removals_after_return_require_a_current_candidate_assessment(self) -> None:
        for removal, selector, text in REMOVED_SELECTIONS:
            for staged in (False, True):
                with self.subTest(removal=removal, staged=staged):
                    fixture = self.removal_fixture(selector)
                    history_id, full = self.submit_and_return(fixture, "later-removal", committed=True)
                    self.change_architecture(fixture, text)
                    if staged:
                        subprocess.run(["git", "add", "--all"], cwd=fixture.project, check=True)
                    before = inspect_state(fixture.store)
                    exact, _ = self.correction_contexts(fixture, history_id)
                    self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", exact["code"], exact)
                    for choice in (full, self.reuse_choice(fixture, full)):
                        refused = self.dispatch_native(fixture, choice)
                        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", refused["code"], refused)
                    self.assertEqual(before, inspect_state(fixture.store))
                    ready = self.dispatch_native(fixture, self.current_candidate_choice(fixture, history_id, full))
                    self.assertEqual("ready", ready["status"], ready)

    def test_hidden_removals_are_refused_even_beside_a_tracked_edit(self) -> None:
        tracked_edit = "# Architecture\n\n## Contract\n\nTyped JSON is canonical.\n\n## Other\n\nUnrelated edit.\n"
        for removal, selector, text in REMOVED_SELECTIONS:
            for edited in (False, True):
                with self.subTest(removal=removal, edited=edited):
                    fixture = self.removal_fixture(selector)
                    if edited:
                        self.change_architecture(fixture, tracked_edit)
                    history_id, full = self.submit_and_return(fixture, "hidden", committed=True)
                    if edited:
                        # The edit leaves the pinned base bytes alone, so the accepted digests still apply.
                        set_correction_contract_review(
                            self.json_object(full["brief_review"]), ready_review(fixture.brief)
                        )
                    current = self.current_candidate_choice(fixture, history_id, full)
                    subprocess.run(
                        ["git", "update-index", "--skip-worktree", "architecture.md"], cwd=fixture.project, check=True
                    )
                    self.change_architecture(fixture, text)
                    before = inspect_state(fixture.store)
                    for refused in (
                        *self.correction_contexts(fixture, history_id),
                        *(
                            self.dispatch_native(fixture, choice)
                            for choice in (full, self.reuse_choice(fixture, full), current)
                        ),
                    ):
                        self.assertEqual("DISPATCH_AUTHORITY_UNREADABLE", refused["code"], refused)
                        self.assertEqual("unchanged", refused["effect"])
                        self.assertIn("outside the tracked candidate removals", str(refused["message"]))
                    self.assertEqual(before, inspect_state(fixture.store))

    def test_removal_recheck_reports_a_selection_restored_in_tracked_content(self) -> None:
        fixture = self.removal_fixture("architecture.md#Contract")
        self.change_architecture(fixture, "# Architecture\n")
        _, full = self.submit_and_return(fixture, "restored-later", committed=True)
        observe = dispatch_operations.observe_tracked_candidate_source
        observations = count()

        def restored_after_publication(
            source_checkout_root: Path, base_revision: str, selector: AuthoritySelector, require_utf8: bool
        ) -> BriefSourceResult[SelectedBriefSource] | AbsentBriefSource:
            if next(observations):
                return brief_sources.select_base_brief_source(
                    source_checkout_root, base_revision, selector, require_utf8
                )
            return observe(source_checkout_root, base_revision, selector, require_utf8)

        with patch.object(
            dispatch_operations, "observe_tracked_candidate_source", side_effect=restored_after_publication
        ):
            failed = self.dispatch_native(fixture, full)
        self.assertEqual("failed-after-publication", failed["status"], failed)
        self.assertEqual("DISPATCH_AUTHORITY_UNREADABLE", failed["code"], failed)

    def test_unusable_candidate_text_is_not_a_removal(self) -> None:
        contract = "## Contract\n\nTyped JSON is canonical.\n"
        for cause, content in (("ambiguous", (contract * 2).encode()), ("not UTF-8", b"\xff\n")):
            with self.subTest(cause=cause):
                fixture = self.removal_fixture("architecture.md#Contract")
                history_id, full = self.submit_and_return(fixture, "unusable", committed=True)
                current = self.current_candidate_choice(fixture, history_id, full)
                (fixture.project / "architecture.md").write_bytes(content)
                binding = self.json_object(self.json_object(current["brief_review"])["current_candidate"])
                binding["candidate"] = root.read_working_tree_candidate(fixture.project).identity
                _, context = self.correction_contexts(fixture, history_id)
                for refused in (context, self.dispatch_native(fixture, current)):
                    self.assertEqual("DISPATCH_AUTHORITY_UNREADABLE", refused["code"], refused)
                    self.assertEqual("unchanged", refused["effect"])

    def test_replacement_readiness_accepts_candidates_that_lost_a_base_source(self) -> None:
        self.fixed_native_time()
        for removal, selector, text in REMOVED_SELECTIONS:
            with self.subTest(removal=removal):
                fixture = self.removal_fixture(selector)
                self.change_architecture(fixture, text)
                history_id, _ = self.submit_and_return(fixture, "lost-source", committed=True)
                candidate = root.observe_checkout_identity(fixture.project)[1]
                checkpoint = fixture.brief.checkpoint
                assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
                fixture, _ = self.bind_replacement(
                    fixture,
                    msgspec.structs.replace(
                        fixture.brief,
                        artifact_revision=fixture.brief.artifact_revision + 1,
                        checkpoint=msgspec.structs.replace(checkpoint, title="Replacement citing a base source"),
                    ),
                )
                ready = self.dispatch_native(fixture, self.readiness_choice(fixture, history_id, candidate))
                self.assertEqual("replacement-ready", ready["status"], ready)

    def test_ambiguous_base_requires_full_correction_despite_restored_candidate_text(self) -> None:
        fixture = self.correction_fixture(base_authority=EXTERNAL_AUTHORITY * 2)
        (fixture.project / "architecture.md").write_text("# Architecture\n\n## Contract\n\nTyped JSON is canonical.\n")
        _, choice = self.submit_and_return(fixture, "restored", committed=True)
        reuse = self.dispatch_native(fixture, self.reuse_choice(fixture, choice))
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", reuse["code"], reuse)
        self.assertIn("not unique", str(reuse))
        self.assertEqual("unchanged", reuse["effect"])
        full = self.dispatch_native(fixture, choice)
        self.assertEqual("ready", full["status"], full)

    def test_historical_return_in_shallow_clone_cannot_reuse_an_unavailable_base(self) -> None:
        fixture = self.checkpoint_fixture(committed_context=True)
        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert snapshot is not None
        reason = "Repair the historical working tree."
        fixture.payload.write_text(json.dumps({"reason": reason}), encoding="utf-8")
        receipt = self.transition_json(
            fixture, self.project_action(fixture, "return-for-correction:work-a-1"), fixture.payload
        )
        history = receipt["history_id"]
        assert isinstance(history, int)
        shallow = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        test_dispatch.DispatchTest().run_git(shallow, "clone", "--depth=1", fixture.project.as_uri(), ".")
        (shallow / "tracked.txt").write_bytes((fixture.project / "tracked.txt").read_bytes())
        self.assertIsNone(root.resolve_local_ref_revision(shallow, fixture.brief.base_revision))
        self.assertEqual(root.read_working_tree_candidate(fixture.project), root.read_working_tree_candidate(shallow))
        fixture = dataclasses.replace(fixture, project=shallow)
        full = self.correction_choice(fixture, "shallow", snapshot.reference, history, reason)
        before = sorted((fixture.work / "artifacts").rglob("*"))
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(shallow),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history,
            },
        )
        reuse = self.dispatch_native(fixture, self.reuse_choice(fixture, full))
        self.assertFalse(context["reuse_eligible"], context)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", reuse["code"], reuse)
        self.assertIn(fixture.brief.base_revision, str(reuse["observed"]))
        self.assertEqual("unchanged", reuse["effect"])
        self.assertEqual(before, sorted((fixture.work / "artifacts").rglob("*")))
        assessed = self.dispatch_native(fixture, full)
        self.assertEqual("ready", assessed["status"], assessed)

    def test_missing_heading_allows_structural_reuse_only_after_successful_base_read(self) -> None:
        fixture = self.correction_fixture(base_authority="# Architecture\n")
        (fixture.project / "architecture.md").write_text("# Architecture\n\n## Contract\n\nTyped JSON is canonical.\n")
        _, choice = self.submit_and_return(fixture, "added-heading", committed=True)
        request = self.reuse_choice(fixture, choice)
        for cause in (OSError("cannot read Git blob"), b"\xff"):
            with self.subTest(cause=cause), patch.object(root, "read_commit_file", side_effect=[cause]):
                refused = self.dispatch_native(fixture, request)
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", refused["code"], refused)
                self.assertEqual("unchanged", refused["effect"])
        accepted = self.dispatch_native(fixture, request)
        self.assertEqual("ready", accepted["status"], accepted)

    def test_reuse_reports_changed_pin_alongside_tracked_removal(self) -> None:
        def two_authorities(project: Path) -> work_brief_models.WorkBrief:
            brief = work_a_brief(project)
            checkpoint = brief.checkpoint
            assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
            removed = work_brief_models.ReviewedAuthority(
                "tracked", "tracked.txt", hashlib.sha256(b"base\n").hexdigest(), ("contract",)
            )
            return msgspec.structs.replace(
                brief,
                checkpoint=msgspec.structs.replace(
                    checkpoint,
                    reviewed_authorities=(*checkpoint.reviewed_authorities, removed),
                    coverage=(
                        *checkpoint.coverage,
                        msgspec.structs.replace(checkpoint.coverage[0], authority_id="tracked"),
                    ),
                ),
            )

        with patch("tests.checkpoint_support.work_a_brief", two_authorities):
            fixture = self.correction_fixture(base_authority=EXTERNAL_AUTHORITY)
        (fixture.project / "tracked.txt").unlink()
        _, choice = self.submit_and_return(fixture, "mixed", committed=True)
        reuse = self.dispatch_native(fixture, self.reuse_choice(fixture, choice))
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", reuse["code"], reuse)
        self.assertIn(
            {"field": "removed_authority_selectors", "value": "tracked.txt"}, self.json_array(reuse["observed"])
        )
        self.assertEqual(
            [
                {
                    "field": "reviewed_authorities.architecture.reviewed_sha256",
                    "expected": hashlib.sha256(b"## Contract\n\nTyped JSON is canonical.\n").hexdigest(),
                    "observed": hashlib.sha256(b"## Contract\n\nChanged outside the attempt.\n").hexdigest(),
                }
            ],
            reuse["mismatches"],
        )

    def test_reuse_correction_accepts_the_returned_candidates_own_source_edit(self) -> None:
        fixture = self.correction_fixture()
        source = fixture.project / "architecture.md"
        source.write_text(
            "# Architecture\n\n## Contract\n\nTyped JSON stays canonical after the candidate's edit.\n",
            encoding="utf-8",
        )
        history_id, full = self.submit_and_return(fixture, "own-edit", committed=True)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        accepted_bytes = work_briefs.canonical_work_brief_bytes(fixture.brief)
        accepted_sha256 = hashlib.sha256(accepted_bytes).hexdigest()
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            roots | {"attempt_id": "work-a-1", "correction_history_id": history_id},
        )
        self.assertEqual("ready", context["status"], context)
        self.assertEqual(
            (accepted_sha256, True, []),
            (context["effective_brief_sha256"], context["reuse_eligible"], context["reuse_blockers"]),
        )
        self.assertEqual(
            fixture.brief, msgspec.convert(context["effective_brief"], type=work_brief_models.WorkBrief, strict=True)
        )
        before = inspect_state(fixture.store)
        # The full correction binds the same accepted pins, so a review of the candidate's refreshed digests is stale.
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", self.dispatch_native(fixture, full)["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        # Drift past the returned candidate is not the returned candidate's own edit and keeps refreshed digests.
        committed = source.read_bytes()
        source.write_bytes(committed + b"Edited after the return.\n")
        current = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            roots
            | {
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", current["status"], current)
        drifted = self.json_object(self.json_object(current["context"])["review_context"])
        self.assertFalse(drifted["reuse_eligible"])
        self.assertNotEqual(accepted_sha256, drifted["effective_brief_sha256"])
        source.write_bytes(committed)
        ready = self.dispatch_native(fixture, self.reuse_choice(fixture, full))
        self.assertEqual("ready", ready["status"], ready)
        prompt_reference = self.json_object(ready["prompt_reference"])
        self.assertIn(accepted_bytes, read_artifact_bytes(fixture.work, str(prompt_reference["selector"])))

    def test_reuse_correction_reports_changed_source_and_missing_review(self) -> None:
        review_conditions: tuple[Literal["ready", "missing", "malformed", "stale", "wrong-owner"], ...] = (
            "ready",
            "missing",
            "malformed",
            "stale",
            "wrong-owner",
        )
        # A ready review with an externally drifted source is stale; each other condition names its review defect.
        expected_codes = {
            "ready": "DISPATCH_BRIEF_REVIEW_STALE",
            "missing": "DISPATCH_BRIEF_REVIEW_MISSING",
            "malformed": "DISPATCH_BRIEF_REVIEW_INVALID",
            "stale": "DISPATCH_BRIEF_REVIEW_STALE",
            "wrong-owner": "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT",
        }
        for review_condition in review_conditions:
            with self.subTest(review_condition=review_condition):
                fixture = self.correction_fixture(
                    review_condition=review_condition,
                    base_authority=EXTERNAL_AUTHORITY if review_condition == "ready" else None,
                )
                history_id, full = self.submit_and_return(fixture, review_condition, committed=True)
                choice = self.reuse_choice(fixture, full)
                before = inspect_state(fixture.store)
                context = fixture.call_native_tool(
                    server.CORRECTION_CONTEXT_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "correction_history_id": history_id,
                    },
                )
                self.assertEqual("ready", context["status"], context)
                self.assertFalse(context["reuse_eligible"])
                self.assertEqual(1, len(self.json_array(context["reuse_blockers"])))
                rejected = self.dispatch_native(fixture, choice)
                self.assertEqual(("rejected", expected_codes[review_condition]), (rejected["status"], rejected["code"]))
                self.assertEqual(before, inspect_state(fixture.store))

    def test_exact_correction_rejects_source_deleted_after_return(self) -> None:
        fixture = self.correction_fixture()
        history_id, full = self.submit_and_return(fixture, "missing-source", committed=True)
        (fixture.project / "architecture.md").unlink()
        choice = self.reuse_choice(fixture, full)
        before = inspect_state(fixture.store)
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", context["code"])
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", self.dispatch_native(fixture, full)["code"])
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", self.dispatch_native(fixture, choice)["code"])
        self.assertEqual(before, inspect_state(fixture.store))

    def test_current_candidate_rejects_missing_authority_outside_tracked_removals(self) -> None:
        fixture = self.correction_fixture()
        history_id, _ = self.submit_and_return(fixture, "missing-source", committed=True)
        subprocess.run(["git", "update-index", "--skip-worktree", "architecture.md"], cwd=fixture.project, check=True)
        (fixture.project / "architecture.md").unlink()
        rejected = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("DISPATCH_AUTHORITY_UNREADABLE", rejected["code"], rejected)
        self.assertEqual("unchanged", rejected["effect"])
        self.assertIn("outside the tracked candidate removals", str(rejected["message"]))

    def test_local_return_dispatches_and_corrected_commit_reaches_disposition(self) -> None:  # noqa: PLR0915 - one native recovery journey
        fixture = self.checkpoint_fixture(local=True)
        context = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert context is not None
        reason = "Submit a clean commit for repository disposition."
        history_id = self.return_for_correction(fixture, reason, "local")
        fixture = self.pause_and_resume(fixture, 2)
        reference = context.reference
        review = work_brief_models.LocalCorrectionSourceReview(
            "pinboard-local-correction-source-review/v1",
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest(),
            "independent-local-reviewer",
            work_brief_models.PortableArtifactIdentity(
                "candidate",
                "evidence",
                reference.key,
                reference.revision,
                reference.selector,
                reference.content_sha256,
                reference.size_bytes,
            ),
            action_models.ReasonInputPayload(reason),
            "The accepted working-tree snapshot is complete and the clean commit preserves local scope.",
        )
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=fixture.brief.branch,
            starting_revision=fixture.brief.base_revision,
        )
        choice = msgspec.to_builtins(
            {
                "kind": "local-correction",
                "receipt": {
                    "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                    "subject_revision": action["subject_revision"],
                },
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "environment": environment,
                "prompt": None,
                "brief_review": review,
                "review_id": "local-correction-review",
                "correction_history_id": history_id,
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(choice, dict)
        before = inspect_state(fixture.store)
        for changed, code in (
            ({"accepted_brief_sha256": "f" * 64}, "DISPATCH_BRIEF_REVIEW_STALE"),
            ({"reviewer_task_id": fixture.brief.owner_task_id}, "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT"),
        ):
            invalid = deepcopy(choice)
            self.json_object(invalid["brief_review"]).update(changed)
            rejected = self.dispatch_native(fixture, invalid)
            self.assertEqual(code, rejected["code"], rejected)
            self.assertEqual("unchanged", rejected["effect"])
            self.assertEqual(before, inspect_state(fixture.store))
        wrong_shape = self.dispatch_native(fixture, choice | {"kind": "correction"})
        self.assertEqual("DISPATCH_INVALID", wrong_shape["code"])
        wrong_snapshot = deepcopy(choice)
        self.json_object(self.json_object(wrong_snapshot["brief_review"])["starting_candidate"])["content_sha256"] = (
            "f" * 64
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", self.dispatch_native(fixture, wrong_snapshot)["code"])
        stale_return = self.dispatch_native(fixture, choice | {"correction_history_id": history_id + 999})
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", stale_return["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        (fixture.project / "tracked.txt").write_text("drift\n", encoding="utf-8")
        drifted = self.dispatch_native(fixture, choice)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", drifted["code"])
        self.assertEqual("unchanged", drifted["effect"])
        (fixture.project / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        dispatched = fixture.call_native_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
        )
        self.assertEqual("ready", dispatched["status"], dispatched)

        (fixture.project / "tracked.txt").write_text("independently assessed local drift\n", encoding="utf-8")
        current_context = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", current_context["status"], current_context)
        current_choice = deepcopy(choice)
        current_choice["kind"] = "candidate-correction"
        current_choice["review_id"] = "local-drift-review"
        current_choice["brief_review"] = {
            "schema": "pinboard-current-correction-source-review/v1",
            "boundary": "local",
            "source_review": choice["brief_review"],
            "current_candidate": self.json_object(current_context["context"])["current_candidate"],
        }
        current_result = fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": current_choice},
        )
        self.assertEqual("ready", current_result["status"], current_result)

        (fixture.project / "tracked.txt").write_text("corrected\n", encoding="utf-8")
        candidate = self.commit_all(fixture.project, "corrected local candidate")
        lease = self.native_attempt_acquire(fixture, "local-correction-worker")
        submit = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        payload = fixture.work / "submit-local.json"
        payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
        self.transition_json(fixture, submit, payload)
        review_job = fixture.call_native_tool(
            server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "kind": "correction",
                    "attempt_id": "work-a-1",
                    "candidate_revision": candidate,
                    "correction_history_id": history_id,
                    "runtime": "codex",
                    "background": False,
                },
            },
        )
        self.assertEqual("ready", review_job["status"], review_job)
        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        attempt = fixture.store.read_attempt_context(AttemptId("work-a-1"))
        assert snapshot is not None and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        attempt_root = fixture.work / "attempts" / "work-a-1"
        recorded = fixture.call_native_tool(
            server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "kind": "record-ready",
                    "attempt_id": "work-a-1",
                    "candidate_revision": candidate,
                    "candidate_snapshot_sha256": snapshot.reference.content_sha256,
                    "accepted_brief_sha256": attempt.brief_reference.content_sha256,
                    "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
                    "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
                    "reviewer_prompt_sha256": self.json_object(review_job["prompt_reference"])["sha256"],
                    "reviewer_task_id": "independent-candidate-reviewer",
                    "verdict": "ready",
                    "acceptance_evidence": "The corrected commit satisfies the same accepted local brief.",
                },
            },
        )
        self.assertEqual("recorded", recorded["status"], recorded)
        inspected = fixture.call_native_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": {
                    "target_revision": "accepted-base",
                    "relation": "candidate-pending-on-accepted-base",
                    "permissions": {
                        "source-checkout": "allowed",
                        "shared-work-root": "allowed",
                        "git-metadata": "allowed",
                    },
                },
            },
        )
        operation = self.json_object(self.json_object(inspected["continuation"])["next_operation"])
        self.assertEqual("repository-disposition", operation["kind"], inspected)

    def test_cross_base_replacement_reviews_rebased_candidate_and_preserves_history(self) -> None:
        self.fixed_native_time()
        for candidate_form in ("commit", "working-tree", "masked-drift", "ambiguous"):
            with self.subTest(candidate_form=candidate_form):
                self.cross_base_replacement_recovery(candidate_form, prior_review=True)

    def test_cross_base_replacement_before_first_review_takes_an_initial_review(self) -> None:
        """A candidate returned for a base move before any review gets an initial, not a correction, review."""

        self.fixed_native_time()
        self.cross_base_replacement_recovery("commit", prior_review=False)

    def rebase_returned_candidate(
        self, fixture: CheckpointFixture, old_base: str, original: str, candidate_form: str
    ) -> tuple[str, str]:
        subprocess.run(
            ["git", "switch", "-c", "new-base", old_base], cwd=fixture.project, check=True, capture_output=True
        )
        (fixture.project / "tracked.txt").write_text("new base\n", encoding="utf-8")
        if candidate_form in ("masked-drift", "ambiguous"):
            external = "# Architecture\n\n## Contract\n\nExternal change.\n"
            (fixture.project / "architecture.md").write_text(external * (2 if candidate_form == "ambiguous" else 1))
        new_base = self.commit_all(fixture.project, "new accepted base")
        subprocess.run(["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True)
        rebase_environment = os.environ.copy()
        for variable in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
            rebase_environment.pop(variable, None)
        rebase_environment.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        rebase = subprocess.run(
            [
                "git",
                "-c",
                "user.useConfigOnly=true",
                "-c",
                "user.name=Pinboard Tests",
                "-c",
                "user.email=pinboard@example.invalid",
                "rebase",
                "--onto",
                new_base,
                old_base,
            ],
            cwd=fixture.project,
            env=rebase_environment,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, rebase.returncode, rebase.stderr)
        rebased = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=fixture.project, check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertNotEqual(original, rebased)
        self.assertNotEqual(fixture.brief.base_revision, new_base)
        if candidate_form in ("masked-drift", "ambiguous"):
            (fixture.project / "architecture.md").write_text(
                "# Architecture\n\n## Contract\n\nTyped JSON is canonical.\n"
            )
            rebased = self.commit_all(fixture.project, "restore old authority in candidate")
        return new_base, rebased

    def cross_base_replacement_recovery(self, candidate_form: str, *, prior_review: bool) -> None:  # noqa: PLR0915 - one native persisted cross-base journey
        fixture = self.correction_fixture()
        old_base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=fixture.project, check=True, capture_output=True, text=True
        ).stdout.strip()
        (fixture.project / "tests" / "test_only.py").write_text("assert 'original'\n", encoding="utf-8")
        if candidate_form not in ("masked-drift", "ambiguous"):
            (fixture.project / "architecture.md").write_text("# Architecture\n\n## Contract\n\nCandidate edit.\n")
        original = self.commit_all(fixture.project, "original candidate")
        lease = self.native_attempt_acquire(fixture, "original-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
            {"candidate": original},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        attempt_root = fixture.work / "attempts" / "work-a-1"
        original_verdict: JsonObject | None = None
        original_review_evidence: tuple[Path, bytes] | None = None
        if prior_review:
            original_review = self.record_commissioned_review(fixture, original, "original-reviewer")
            original_review_reference = self.json_object(original_review["candidate_review"])
            original_review_path = fixture.work / str(original_review_reference["selector"])
            original_review_evidence = (
                original_review_path,
                read_artifact_bytes(fixture.work, str(original_review_reference["selector"])),
            )
            original_verdict = self.json_object(json.loads(original_review_evidence[1]))
        else:
            (attempt_root / "review.md").unlink()
        original_context = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert original_context is not None
        original_snapshot = read_artifact_bytes(fixture.work, original_context.reference.selector)
        returned = self._return_pf(fixture, "Reassess the candidate on its new accepted base.", "cross-base")
        history_id = returned["history_id"]
        assert isinstance(history_id, int)
        new_base, rebased = self.rebase_returned_candidate(fixture, old_base, original, candidate_form)
        rebased_head = rebased
        if candidate_form == "working-tree":
            (fixture.project / "tests" / "test_only.py").write_text("assert 'rebased working tree'\n", encoding="utf-8")
            rebased = root.read_working_tree_candidate(fixture.project).identity
        replacement = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            base_revision=new_base,
        )
        before = inspect_state(fixture.store)
        wrong_scope = msgspec.to_builtins(replacement)
        assert isinstance(wrong_scope, dict)
        self.json_object(wrong_scope["accepted_scope"])["revision"] = 2
        rejected = fixture.call_native_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": wrong_scope,
            },
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual(before, inspect_state(fixture.store))
        published = fixture.call_native_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": msgspec.to_builtins(replacement),
            },
        )
        self.assertEqual("committed", published["status"], published)
        brief_reference = self.json_object(published["reference"])
        before = inspect_state(fixture.store)
        rejected = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement.branch,
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": brief_reference["artifact_ref_id"],
            },
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual(before, inspect_state(fixture.store))
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement.branch,
                "base_revision": new_base,
                "brief_artifact_ref_id": brief_reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = dataclasses.replace(fixture, brief=replacement, store=SQLiteWorkStore(fixture.work / "state.sqlite3"))
        choice = self.correction_choice(
            fixture,
            "cross-base-readiness",
            original_context.reference,
            history_id,
            "Reassess the candidate on its new accepted base.",
        )
        return_context: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
        }
        historical = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            return_context | {"selection": {"kind": "historical", "return_history_id": history_id}},
        )
        self.assertEqual("ready", historical["status"], historical)
        recovered = self.json_object(historical["context"])
        self.assertEqual(original, self.json_object(recovered["starting_snapshot_metadata"])["candidate"])
        read = self.json_object(recovered["starting_candidate_read"])
        page = fixture.call_advertised_tool(str(read["tool"]), self.json_object(read["arguments"]))
        self.assertEqual("ok", page["status"], page)
        self.assertEqual(
            original_context.reference.artifact_ref_id, self.json_object(page["source"])["artifact_ref_id"]
        )
        self.assertEqual(history_id, self.json_object(recovered["return_receipt"])["history_id"])
        self.assertEqual(
            original_context.reference.content_sha256,
            self.json_object(recovered["starting_candidate"])["content_sha256"],
        )
        set_correction_contract_review(self.json_object(choice["brief_review"]), ready_review(replacement))
        self.json_object(choice["brief_review"])["starting_candidate"] = recovered["starting_candidate"]
        self.json_object(choice["brief_review"])["correction_input"] = {"reason": recovered["correction_reason"]}
        forbidden = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            return_context | {"selection": {"kind": "current-candidate", "return_history_id": history_id}},
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", forbidden["code"], forbidden)
        choice["kind"] = "replacement-readiness"
        choice["current_candidate"] = rebased
        del choice["environment"]
        del choice["prompt"]
        before = inspect_state(fixture.store)
        artifacts = {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()}
        for field, value in (("current_candidate", original), ("current_candidate", "f" * 40)):
            rejected = self.dispatch_native(fixture, choice | {field: value})
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"], rejected)
            self.assertEqual(before, inspect_state(fixture.store))
            self.assertEqual(
                artifacts,
                {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()},
            )
        correction = self.correction_choice(
            fixture,
            "stale-correction",
            original_context.reference,
            history_id,
            "Reassess the candidate on its new accepted base.",
        )
        rejected = self.dispatch_native(fixture, correction)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected["code"], rejected)
        self.assertEqual(before, inspect_state(fixture.store))
        current_correction = deepcopy(correction)
        current_correction["kind"] = "candidate-correction"
        current_correction["brief_review"] = {
            "schema": "pinboard-dispatch-current-correction-source-review/v1",
            "boundary": "cross-boundary",
            "source_review": correction["brief_review"],
            "current_candidate": {
                "candidate": root.read_working_tree_candidate(fixture.project).identity,
                "omitted_untracked_paths": list(root.read_untracked_paths(fixture.project)),
            },
        }
        rejected = fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": current_correction},
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected["code"], rejected)
        self.assertEqual(before, inspect_state(fixture.store))
        if candidate_form == "working-tree":
            refused = self.dispatch_native(fixture, choice)
            self.assertEqual(
                ("DISPATCH_BRIEF_REVIEW_STALE", False), (refused["code"], refused["state_changed"]), refused
            )
            self.assertIn(rebased_head, str(refused["message"]))
            self.assertIn("Commit the tracked changes on the attempt branch", str(refused["message"]))
            self.assertEqual(
                [{"field": "preimage_revision", "expected": new_base, "observed": rebased_head}],
                refused["mismatches"],
            )
            self.assertEqual(before, inspect_state(fixture.store))
            self.assertEqual(
                artifacts,
                {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()},
            )
            rebased = self.commit_all(fixture.project, "commit the rebased working tree")
            choice["current_candidate"] = rebased
        observed: list[tuple[str, sqlite3.Connection]] = []
        reader = SQLiteEvidenceSnapshot
        with (
            patch.object(reader, "read", trace_evidence_read(reader.read, "payload", observed)),
            patch.object(
                reader, "read_decision_facts", trace_evidence_read(reader.read_decision_facts, "decision", observed)
            ),
        ):
            ready = self.dispatch_native(fixture, choice)
        if candidate_form == "ambiguous":
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", ready["code"], ready)
            self.assertIn("not unique", str(ready))
            self.assertEqual(before, inspect_state(fixture.store))
            self.assertEqual("unchanged", ready["effect"])
            return
        if candidate_form == "masked-drift":
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", ready["code"], ready)
            self.assertEqual(
                [
                    {
                        "field": "reviewed_authorities.architecture.reviewed_sha256",
                        "expected": hashlib.sha256(b"## Contract\n\nTyped JSON is canonical.\n").hexdigest(),
                        "observed": hashlib.sha256(b"## Contract\n\nExternal change.\n").hexdigest(),
                    }
                ],
                ready["mismatches"],
            )
            self.assertEqual(before, inspect_state(fixture.store))
            return
        self.assertEqual("replacement-ready", ready["status"], ready)
        self.assertEqual(
            2,
            sum(before == ("payload", after[1]) and after[0] == "decision" for before, after in pairwise(observed)),
        )
        self.assertEqual(rebased, ready["candidate_revision"])
        proof = msgspec.json.decode(
            read_artifact_bytes(fixture.work, str(self.json_object(ready["proof_reference"])["selector"])),
            type=dispatch_operations.ReplacementReadinessProof,
        )
        self.assertEqual(rebased, proof.current_candidate)
        self.assertEqual(
            original_context.reference.content_sha256, proof.source_review.starting_candidate.content_sha256
        )
        lease = self.native_attempt_acquire(fixture, "rebased-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
            {"candidate": rebased},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        current = fresh.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert current is not None
        snapshot = candidate_snapshots.verify_candidate_snapshot_context(
            current,
            rebased,
            read_artifact_bytes(fixture.work, current.reference.selector),
        ).snapshot
        self.assertEqual(new_base, snapshot.accepted_base_revision)
        (attempt_root / "result.md").write_bytes(b"Complete rebased result on the new accepted base.\n")
        correction_round: JsonObject = {
            "kind": "correction",
            "candidate_revision": rebased,
            "correction_history_id": history_id,
        }
        if not prior_review:
            before = inspect_state(fresh)
            refused = self.review_result(fixture, correction_round)
            self.assertEqual("rejected", refused["status"], refused)
            self.assertIn("review.md", str(refused["message"]))
            self.assertEqual(before, inspect_state(fresh))
        (attempt_root / "review.md").write_bytes(
            b"New candidate satisfies the replacement; historical finding revalidated.\n"
        )
        job = self.review_result(
            fixture,
            correction_round if prior_review else {"kind": "initial", "candidate_revision": rebased},
        )
        self.assertEqual("ready", job["status"], job)
        prompt = self.json_object(job["prompt_reference"])["sha256"]
        assert isinstance(prompt, str)
        before = inspect_state(fresh)
        current_request = self.ready_review_request(fixture, rebased, "new-reviewer", prompt)
        old_bindings: dict[str, JsonValue] = {
            "candidate_revision": original,
            "candidate_snapshot_sha256": original_context.reference.content_sha256,
        }
        if original_verdict is not None:
            old_prompt = original_verdict["reviewer_prompt_sha256"]
            assert isinstance(old_prompt, str)
            stale = fixture.call_native_tool(
                server.REVIEW_JOB_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "review": self.ready_review_request(fixture, rebased, "new-reviewer", old_prompt),
                },
            )
            self.assertEqual("REVIEWER_PROMPT_NOT_COMMISSIONED", stale["code"], stale)
            old_bindings |= {
                "accepted_brief_sha256": self.json_object(original_verdict["accepted_brief"])["content_sha256"],
                "result_sha256": original_verdict["result_sha256"],
                "review_sha256": original_verdict["review_sha256"],
                "reviewer_prompt_sha256": old_prompt,
            }
        for field, value in old_bindings.items():
            with self.subTest(stale_review_binding=field):
                stale = fixture.call_native_tool(
                    server.REVIEW_JOB_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "review": current_request | {field: value},
                    },
                )
                self.assertEqual("rejected", stale["status"], stale)
                self.assertFalse(stale["state_changed"], stale)
                self.assertEqual(before, inspect_state(fresh))
        recorded = fixture.call_native_tool(
            server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": self.ready_review_request(fixture, rebased, "new-reviewer", prompt),
            },
        )
        self.assertEqual("recorded", recorded["status"], recorded)
        self.assertEqual(original_snapshot, read_artifact_bytes(fixture.work, original_context.reference.selector))
        if original_review_evidence is not None:
            original_review_path, original_review_bytes = original_review_evidence
            self.assertEqual(
                original_review_bytes,
                read_artifact_bytes(fixture.work, str(original_review_path.relative_to(fixture.work))),
            )
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.run_json_cli(*fixture.common, "export")

    def test_replacement_brief_uses_historical_findings_but_requires_a_new_current_return(self) -> None:
        with (
            patch("pinboard.mcp.job_operations.datetime", wraps=datetime) as boundary_clock,
            patch("pinboard.adapters.dispatch_operations.datetime", wraps=datetime) as dispatch_clock,
            patch("tests.checkpoint_support.datetime", wraps=datetime) as fixture_clock,
        ):
            clock_ticks = count()

            def sampled_time(_: tzinfo) -> datetime:
                return SQLITE_NOW + timedelta(seconds=next(clock_ticks))

            boundary_clock.now.side_effect = sampled_time
            dispatch_clock.now.side_effect = sampled_time
            fixture_clock.now.return_value = SQLITE_NOW
            for publish_ready, failure in (
                (False, "infrastructure"),
                (True, "infrastructure"),
                (True, "base-read"),
                (True, "candidate"),
            ):
                with self.subTest(publish_ready=publish_ready, failure=failure):
                    self.replacement_brief_recovery(publish_ready, failure)

    def replacement_readiness_checks(self, fixture: CheckpointFixture, choice: JsonObject, failure: str) -> None:  # noqa: PLR0915 - one ordered rejection/publication recovery matrix
        mutations: tuple[tuple[tuple[str, ...], JsonValue], ...] = (
            (("checkpoint_id",), "wrong-checkpoint"),
            (("current_candidate",), "f" * 40),
            (("current_candidate",), "working-tree-state-sha256:" + "f" * 64),
            (("correction_history_id",), 999999),
            (("receipt", "subject_revision"), "1"),
            (("brief_review", "reviewer_task_id"), fixture.brief.owner_task_id),
            (("brief_review", "contract_review", "coverage"), []),
            (("brief_review", "contract_review", "accepted_brief_sha256"), "f" * 64),
            (("brief_review", "starting_candidate", "content_sha256"), "f" * 64),
            (("brief_review", "starting_candidate", "size_bytes"), 1),
            (("brief_review", "correction_input", "reason"), "Another return's reason."),
        )
        before = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        files = {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()}
        for keys, value in mutations:
            with self.subTest(invalid=keys):
                changed = deepcopy(choice)
                target = changed
                for key in keys[:-1]:
                    target = self.json_object(target[key])
                target[keys[-1]] = value
                rejected = self.dispatch_native(fixture, changed)
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertFalse(rejected["state_changed"], rejected)
                self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
                self.assertEqual(
                    files,
                    {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()},
                )
        for relative in ("new-authority.md", "tests/test_only.py"):
            selected = fixture.project / relative
            original = selected.read_bytes()
            selected.write_bytes(b"changed candidate\n")
            rejected = self.dispatch_native(fixture, choice)
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"], rejected)
            self.assertFalse(rejected["state_changed"])
            selected.write_bytes(original)
        publish = dispatch_operations.publish_dispatch_review
        changed_path = fixture.project / "tests/test_only.py"
        original = changed_path.read_bytes()
        unreadable_base = patch.object(
            root,
            "read_commit_file",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "controlled base read failure"),
        )

        def second_publication_fails(
            store: WorkStore,
            artifacts: DispatchArtifactPort,
            item_id: WorkItemId,
            attempt_id: AttemptId,
            key: str,
            content: bytes,
            review_id: ReviewId,
            accepted_at: datetime,
        ) -> (
            application_dispatch.DispatchResult[application_dispatch.AcceptedDispatchReview] | ArtifactAcceptanceFailure
        ):
            if not key.startswith("replacement-readiness-") and failure == "infrastructure":
                raise StorageError(StorageErrorCode.IO_ERROR, "readiness write failed")
            result = publish(store, artifacts, item_id, attempt_id, key, content, review_id, accepted_at)
            if key.startswith("replacement-readiness-"):
                if failure == "candidate":
                    changed_path.write_bytes(b"Controlled change after proof publication.\n")
                elif failure == "base-read":
                    unreadable_base.start()
                    self.addCleanup(patch.stopall)
            return result

        with patch(
            "pinboard.adapters.dispatch_operations.publish_dispatch_review", side_effect=second_publication_fails
        ):
            failed = self.dispatch_native(fixture, choice)
        patch.stopall()
        self.assertEqual("failed-after-publication", failed["status"], failed)
        self.assertEqual("do-not-retry", failed["retry"])
        self.assertEqual(["accepted-artifact-reference", "ledger"], failed["changed_surfaces"])
        if failure != "infrastructure":
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", failed["code"], failed)
            cause = {"candidate": "checkout_state", "base-read": "controlled base read failure"}[failure]
            self.assertIn(cause, str((failed["observed"], failed["mismatches"])))
            changed_path.write_bytes(original)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertIsNone(
            fresh.read_artifact_reference(
                work_models.ArtifactKind.EVIDENCE,
                f"work-a-1-brief-review-{work_briefs.ready_review_key_sha256(fixture.brief)}",
                1,
            )
        )

        def pause_after_plain_publication(
            store: WorkStore,
            artifacts: DispatchArtifactPort,
            item_id: WorkItemId,
            attempt_id: AttemptId,
            key: str,
            content: bytes,
            review_id: ReviewId,
            accepted_at: datetime,
        ) -> (
            application_dispatch.DispatchResult[application_dispatch.AcceptedDispatchReview] | ArtifactAcceptanceFailure
        ):
            result = publish(store, artifacts, item_id, attempt_id, key, content, review_id, accepted_at)
            if not key.startswith("replacement-readiness-"):
                paused = self.transition_result(
                    fixture,
                    self.project_action(fixture, "pause:work-a-1"),
                    {"reason": "Controlled concurrent action.", "unblocker": HOLD_UNBLOCKER},
                )
                self.assertEqual("committed", paused["status"], paused)
            return result

        with patch(
            "pinboard.adapters.dispatch_operations.publish_dispatch_review", side_effect=pause_after_plain_publication
        ):
            failed = self.dispatch_native(fixture, choice)
        self.assertEqual("failed-after-publication", failed["status"], failed)
        self.assertEqual("do-not-retry", failed["retry"])
        self.assertEqual(["accepted-artifact-reference", "ledger"], failed["changed_surfaces"])
        self.pause_and_resume(fixture, 0)
        self.assertEqual(
            "committed", self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), {})["status"]
        )
        action = self.project_action(fixture, "dispatch:work-a-1")
        choice["receipt"] = {"action_id": action["action_id"], "subject_revision": action["subject_revision"]}

    def bind_replacement(
        self, fixture: CheckpointFixture, replacement: work_brief_models.WorkBrief
    ) -> tuple[CheckpointFixture, JsonObject]:
        published = fixture.call_native_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": msgspec.to_builtins(replacement),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement.branch,
                "base_revision": replacement.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        return dataclasses.replace(fixture, brief=replacement), reference

    def readiness_choice(self, fixture: CheckpointFixture, history_id: int, candidate: str) -> JsonObject:
        returned = SQLiteWorkStore(fixture.work / "state.sqlite3").read_review_job_context(
            AttemptId("work-a-1"), None, HistoryId(history_id), None, None
        )
        assert returned is not None and returned.returned_candidate_snapshot is not None
        choice = self.correction_choice(
            fixture,
            "replacement-readiness",
            returned.returned_candidate_snapshot.reference,
            history_id,
            "Repair the test-only candidate.",
        )
        choice["kind"] = "replacement-readiness"
        choice["current_candidate"] = candidate
        del choice["environment"]
        del choice["prompt"]
        return choice

    def replacement_brief_recovery(self, publish_ready: bool, failure: str) -> None:  # noqa: PLR0915 - one complete causal recovery journey
        fixture = self.correction_fixture()
        old_history, old_choice = self.submit_and_return(fixture, "returned-test", committed=True)
        # Candidate sources moved, removed and added after base; its accepted snapshot owns those bytes.
        (fixture.project / "architecture.md").rename(fixture.project / "replacement.md")
        (fixture.project / "new-authority.md").write_text("New candidate authority.\n", encoding="utf-8")
        candidate = self.commit_all(fixture.project, "moved and newly added candidate authorities")
        lease = self.native_attempt_acquire(fixture, "structural-return")
        self.assertEqual(
            "committed",
            self.transition_result(
                fixture,
                self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
                {"candidate": candidate},
            )["status"],
        )
        returned = self._return_pf(fixture, "Repair the test-only candidate.", "replacement")
        old_history = returned["history_id"]
        assert isinstance(old_history, int)
        old_choice["correction_history_id"] = old_history
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        moved = msgspec.structs.replace(checkpoint.reviewed_authorities[0], selector="replacement.md#Contract")
        added = msgspec.structs.replace(
            moved,
            authority_id="new-authority",
            selector="new-authority.md",
            reviewed_sha256=hashlib.sha256((fixture.project / "new-authority.md").read_bytes()).hexdigest(),
        )
        replacement = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            checkpoint=msgspec.structs.replace(
                checkpoint,
                title="Review a genuinely distinct replacement checkpoint",
                reviewed_authorities=(moved, added),
                coverage=(
                    *checkpoint.coverage,
                    msgspec.structs.replace(checkpoint.coverage[0], authority_id="new-authority"),
                ),
            ),
            bootstrap=(
                *fixture.brief.bootstrap,
                "Reassess the protected candidate against the complete replacement brief.",
            ),
        )
        fixture, brief_reference = self.bind_replacement(fixture, replacement)
        ready_key = f"work-a-1-brief-review-{work_briefs.ready_review_key_sha256(replacement)}"
        self.assertIsNone(fixture.store.read_artifact_reference(work_models.ArtifactKind.EVIDENCE, ready_key, 1))
        action = self.project_action(fixture, "dispatch:work-a-1")
        old_choice["receipt"] = {
            "action_id": {"kind": "dispatch", "subject": "work-a-1"},
            "subject_revision": action["subject_revision"],
        }
        before = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        stale = fixture.call_native_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": old_choice},
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", stale["code"], stale)
        self.assertFalse(stale["state_changed"])
        self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))

        replacement_choice: JsonObject | None = None
        if publish_ready:
            reviewed = deepcopy(old_choice)
            reviewed["kind"] = "reviewed"
            reviewed["brief_review"] = msgspec.json.decode(ready_review(replacement))
            del reviewed["correction_history_id"]
            rejected = self.dispatch_native(fixture, reviewed)
            self.assertEqual(
                ("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", "unchanged", False),
                (rejected["code"], rejected["effect"], rejected["state_changed"]),
                rejected,
            )
            self.assertIn("dispatch.kind 'replacement-readiness'", str(rejected["message"]))
            # Candidate bytes match both pins, but neither source exists at the replacement base.
            refused = self.dispatch_native(fixture, self.readiness_choice(fixture, old_history, candidate))
            self.assertEqual(
                ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged", False),
                (refused["code"], refused["effect"], refused["state_changed"]),
                refused,
            )
            self.assertEqual(
                ["reviewed_authorities.architecture.base", "reviewed_authorities.new-authority.base"],
                [self.json_object(fact)["field"] for fact in self.json_array(refused["observed"])[:2]],
            )
            self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
            replacement = msgspec.structs.replace(
                replacement,
                artifact_revision=replacement.artifact_revision + 1,
                checkpoint=msgspec.structs.replace(
                    checkpoint, title="Review a replacement checkpoint pinned to base sources"
                ),
            )
            fixture, brief_reference = self.bind_replacement(fixture, replacement)
            ready_key = f"work-a-1-brief-review-{work_briefs.ready_review_key_sha256(replacement)}"
            replacement_choice = self.readiness_choice(fixture, old_history, candidate)
            replacement_review = self.json_object(replacement_choice["brief_review"])
            replacement_review["reviewer_task_id"] = "replacement-reviewer"
            replacement_review["assessment"] = (
                "The unchanged returned structural candidate satisfies the complete replacement contracts."
            )
            self.replacement_readiness_checks(fixture, replacement_choice, failure)
            published_ready = fixture.call_native_tool(
                server.DISPATCH_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "dispatch": replacement_choice,
                },
            )
            self.assertEqual("replacement-ready", published_ready["status"], published_ready)
            self.assertNotIn("native_launch", published_ready)
            self.assertNotIn("prompt_reference", published_ready)
            proof = self.json_object(published_ready["proof_reference"])
            proof_key, proof_revision = proof["key"], proof["revision"]
            assert isinstance(proof_key, str) and isinstance(proof_revision, int)
            accepted = SQLiteWorkStore(fixture.work / "state.sqlite3").read_artifact_reference(
                work_models.ArtifactKind.EVIDENCE, proof_key, proof_revision
            )
            assert accepted is not None
            self.assertEqual(proof["sha256"], accepted.content_sha256)
            persisted_review = msgspec.convert(
                self.json_object(json.loads(read_artifact_bytes(fixture.work, accepted.selector)))["source_review"],
                type=work_brief_models.CorrectionSourceReview,
                strict=True,
            )
            self.assertEqual(replacement_choice["brief_review"], correction_dispatch_review(persisted_review))
            reused = self.dispatch_native(fixture, replacement_choice)
            self.assertEqual("replacement-ready", reused["status"], reused)
            self.assertFalse(reused["state_changed"])
            collision = deepcopy(replacement_choice)
            collision["review_id"] = "different-replacement-assessment"
            self.json_object(collision["brief_review"])["assessment"] = "A differing independent assessment."
            rejected = self.dispatch_native(fixture, collision)
            self.assertEqual("DISPATCH_BRIEF_REVIEW_COLLISION", rejected["code"], rejected)
            self.assertEqual("do-not-retry", rejected["retry"])
            self.assertTrue(rejected["state_changed"])
        ready_reference = SQLiteWorkStore(fixture.work / "state.sqlite3").read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE, ready_key, 1
        )
        self.assertEqual(publish_ready, ready_reference is not None)

        lease = self.native_attempt_acquire(fixture, "replacement-owner")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
            {"candidate": candidate},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        historical_review = self.review_result(
            fixture,
            {"kind": "correction", "candidate_revision": candidate, "correction_history_id": old_history},
        )
        self.assertEqual("ready", historical_review["status"], historical_review)
        self.assertEqual(candidate, historical_review["candidate_revision"])
        self.assertEqual(brief_reference["sha256"], historical_review["brief_sha256"])
        self.assertEqual(old_history, self.json_object(historical_review["review_round"])["history_id"])
        denied_dispatch = self.actions_result(
            fixture, {"role": "project", "action_id": {"kind": "dispatch", "subject": "work-a-1"}}
        )
        self.assertFalse(denied_dispatch.get("actions"), denied_dispatch)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3")
        context = reloaded.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert context is not None
        protected = candidate_snapshots.decode_candidate_snapshot(
            read_artifact_bytes(fixture.work, context.reference.selector)
        )
        self.assertEqual(candidate, protected.candidate)
        current = reloaded.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(current, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(brief_reference["artifact_ref_id"], int(current.brief_artifact_ref_id))

        # A deterministic reviewer verdict is evidence input, not a prose-semantic assertion.
        fresh_verdict = b"Complete replacement-brief review: prior finding revalidated; correction remains required.\n"
        (fixture.work / "attempts" / "work-a-1" / "review.md").write_bytes(fresh_verdict)
        reason = "Repair the test-only candidate."
        returned = self._return_pf(fixture, reason, "replacement", approved_candidate=candidate)
        self.assertEqual("committed", returned["status"], returned)
        new_history = returned["history_id"]
        assert isinstance(new_history, int)
        self.assertNotEqual(old_history, new_history)
        if publish_ready:
            assert replacement_choice is not None
            current_action = self.project_action(fixture, "dispatch:work-a-1")
            replacement_choice["receipt"] = {
                "action_id": current_action["action_id"],
                "subject_revision": current_action["subject_revision"],
            }
            rejected = self.dispatch_native(fixture, replacement_choice)
            self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected["code"], rejected)
            self.assertFalse(rejected["state_changed"])
        current_choice = self.correction_choice(
            fixture, "replacement-correction", context.reference, new_history, reason
        )
        dispatched = fixture.call_native_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": current_choice},
        )
        self.assertEqual("ready", dispatched["status"], dispatched)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3")
        fresh_context = reloaded.read_review_job_context(
            AttemptId("work-a-1"), None, HistoryId(new_history), None, None
        )
        assert fresh_context is not None and fresh_context.correction_receipt is not None
        self.assertEqual(new_history, int(fresh_context.correction_receipt.history_id))
        self.assertEqual(fresh_verdict, (fixture.work / "attempts" / "work-a-1" / "review.md").read_bytes())
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

        stored_ready = reloaded.read_artifact_reference(work_models.ArtifactKind.EVIDENCE, ready_key, 1)
        if publish_ready:
            self.assertEqual(ready_reference, stored_ready)
        else:
            self.assertIsNotNone(stored_ready)
            ready_reference = stored_ready
        (fixture.project / "tests" / "test_only.py").write_text("assert 'corrected'\n", encoding="utf-8")
        corrected = self.commit_all(fixture.project, "corrected replacement candidate")
        worker_lease = self.native_attempt_acquire(fixture, "replacement-correction-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=worker_lease),
            {"candidate": corrected},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        corrected_review = self.review_result(
            fixture, {"kind": "correction", "candidate_revision": corrected, "correction_history_id": new_history}
        )
        self.assertEqual("ready", corrected_review["status"], corrected_review)
        attempt_root = fixture.work / "attempts" / "work-a-1"
        result_bytes = b"Complete corrected frozen result.\n"
        review_bytes = b"Complete favorable current candidate verdict.\n"
        (attempt_root / "result.md").write_bytes(result_bytes)
        (attempt_root / "review.md").write_bytes(review_bytes)
        self.record_commissioned_review(fixture, corrected, "checkpoint-reviewer")
        outcome = self.transition_result(
            fixture,
            self.project_action(fixture, "accept-checkpoint:work-a-1"),
            {
                "checkpoint": replacement.checkpoint.checkpoint_id,
                "candidate": corrected,
                "evidence": "Exact favorable corrected review.",
            },
        )
        fresh_store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertEqual("committed", outcome["status"], outcome)
        current = fresh_store.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(current, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(work_models.AttemptState.ACTIVE, current.state)
        self.assertIsNone(current.candidate_revision)
        package_reference = fresh_store.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE,
            artifact_identity.artifact_key(
                artifact_identity.CheckpointAddress(
                    AttemptId("work-a-1"),
                    CheckpointId(replacement.checkpoint.checkpoint_id),
                    artifact_identity.CheckpointRole.PACKAGE,
                    1,
                )
            ),
            1,
        )
        assert package_reference is not None and ready_reference is not None
        package = work_briefs.decode_canonical_checkpoint_review_package(
            read_artifact_bytes(fixture.work, package_reference.selector)
        )
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        assert isinstance(package.review_basis, work_brief_models.CrossBoundaryReviewBasis)
        self.assertEqual(corrected, package.candidate)
        self.assertEqual(ready_reference.selector, package.review_basis.brief_review.selector)
        self.assertEqual(result_bytes, read_artifact_bytes(fixture.work, package.result.selector))
        self.assertEqual(review_bytes, read_artifact_bytes(fixture.work, package.implementation_review.selector))
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_old_same_patch_snapshot_cannot_authorize_a_newer_returned_start(self) -> None:
        fixture = self.correction_fixture()
        first_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=fixture.project, check=True, capture_output=True, text=True
        ).stdout.strip()
        _, first = self.submit_and_return(fixture, "same-test", committed=False)
        first_candidate = root.read_working_tree_candidate(fixture.project)
        test_file = fixture.project / "tests" / "test_only.py"
        test_file.write_text("assert True\n", encoding="utf-8")
        (fixture.project / "tracked.txt").write_text("another committed state\n", encoding="utf-8")
        second_head = self.commit_all(fixture.project, "different starting code")
        _, second = self.submit_and_return(fixture, "same-test", committed=True, approved=True)
        self.assertNotEqual(first_head, second_head)
        old_snapshot = deepcopy(second)
        self.json_object(old_snapshot["brief_review"])["starting_candidate"] = self.json_object(first["brief_review"])[
            "starting_candidate"
        ]
        subprocess.run(["git", "switch", "--detach", first_head], cwd=fixture.project, check=True, capture_output=True)
        subprocess.run(
            ["git", "switch", "-C", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True
        )
        test_file.write_text("assert 'same-test'\n", encoding="utf-8")
        self.assertEqual(first_candidate, root.read_working_tree_candidate(fixture.project))
        before = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        artifacts = {
            path.relative_to(fixture.work): path.read_bytes()
            for path in (fixture.work / "artifacts").rglob("*")
            if path.is_file()
        }
        outcome = self.dispatch_native(fixture, old_snapshot)
        self.assertNotEqual("ready", outcome["status"], outcome)
        self.assertFalse(outcome["state_changed"])
        self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
        self.assertEqual(
            artifacts,
            {
                path.relative_to(fixture.work): path.read_bytes()
                for path in (fixture.work / "artifacts").rglob("*")
                if path.is_file()
            },
        )

    def test_real_native_two_test_only_candidates_reload_distinct_subjects_and_initial_proof(self) -> None:
        fixture = self.correction_fixture()
        initial_key = f"work-a-1-brief-review-{work_briefs.ready_review_key_sha256(fixture.brief)}"
        initial_reference = fixture.store.read_artifact_reference(work_models.ArtifactKind.EVIDENCE, initial_key, 1)
        assert initial_reference is not None
        initial_bytes = read_artifact_bytes(fixture.work, initial_reference.selector)
        first_history, first = self.submit_and_return(fixture, "first-test", committed=False)
        first_dispatch = self.dispatch_native(fixture, first)
        self.assertEqual("ready", first_dispatch["status"])
        first_reference = self.json_object(first_dispatch["prompt_reference"])
        first_prompt = read_artifact_bytes(fixture.work, str(first_reference["selector"])).decode("utf-8")
        self.assertIn(f"Selected return history ID: {first_history}", first_prompt)
        self.assertIn('Canonical return reason (JSON string): "Repair the test-only candidate."', first_prompt)
        self.assertIn(
            f"Read current review evidence before editing: {fixture.work / 'attempts' / 'work-a-1' / 'review.md'}",
            first_prompt,
        )
        first_state = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        first_reviews = {value.key for value in first_state.artifact_references if "-brief-review-" in value.key}
        replay = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": first},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "unchanged", mcp_execution.wire_content(replay.record)["effect"], mcp_execution.wire_content(replay.record)
        )
        second_history, second = self.submit_and_return(fixture, "second-test", committed=False, approved=True)
        self.assertEqual(
            self.json_object(first["brief_review"])["contract_review"],
            self.json_object(second["brief_review"])["contract_review"],
        )
        ready = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": second},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "ready", mcp_execution.wire_content(ready.record)["status"], mcp_execution.wire_content(ready.record)
        )
        second_reference = self.json_object(mcp_execution.wire_content(ready.record)["prompt_reference"])
        second_prompt = read_artifact_bytes(fixture.work, str(second_reference["selector"])).decode("utf-8")
        self.assertIn(f"Selected return history ID: {second_history}", second_prompt)
        self.assertNotIn(f"Selected return history ID: {first_history}", second_prompt)
        second_state = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        second_reviews = {value.key for value in second_state.artifact_references if "-brief-review-" in value.key}
        self.assertEqual(1, len(second_reviews - first_reviews))
        self.assertEqual(initial_bytes, read_artifact_bytes(fixture.work, initial_reference.selector))
        collision = deepcopy(second)
        self.json_object(collision["brief_review"])["assessment"] = (
            "Different evidence about the actually identical complete subject."
        )
        collision["review_id"] = "different-proof"
        outcome = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": collision},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_COLLISION", mcp_execution.wire_content(outcome.record)["code"])
        self.assertEqual("failed-after-publication", mcp_execution.wire_content(outcome.record)["status"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(outcome.record)["retry"])
        replay_collision = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": collision},
            mcp_execution.CancellationToken(),
        )
        self.assertFalse(mcp_execution.wire_content(replay_collision.record)["state_changed"])

    def test_wrong_snapshot_reason_candidate_preimage_and_stale_return_reject_before_publication(self) -> None:
        fixture = self.correction_fixture()
        first_history, first = self.submit_and_return(fixture, "first-test", committed=False)
        _, choice = self.submit_and_return(fixture, "second-test", committed=False, approved=True)
        fixture = self.pause_and_resume(fixture, 1)
        action = self.project_action(fixture, "dispatch:work-a-1")
        choice["receipt"] = {"action_id": action["action_id"], "subject_revision": action["subject_revision"]}
        changed_reason = deepcopy(choice)
        self.json_object(self.json_object(changed_reason["brief_review"])["correction_input"])["reason"] = "Wrong fix."
        changed_identity = deepcopy(choice)
        self.json_object(self.json_object(changed_identity["brief_review"])["starting_candidate"])["content_sha256"] = (
            "a" * 64
        )
        wrong_candidate = deepcopy(choice)
        self.json_object(wrong_candidate["brief_review"])["starting_candidate"] = self.json_object(
            first["brief_review"]
        )["starting_candidate"]
        stale_history = choice | {"correction_history_id": first_history}
        for invalid in (changed_reason, changed_identity, wrong_candidate, stale_history):
            with self.subTest(invalid=invalid):
                before = inspect_state(fixture.store)
                outcome = self.dispatch_native(fixture, invalid)
                self.assertNotEqual("ready", outcome["status"], outcome)
                self.assertFalse(outcome["state_changed"])
                self.assertEqual(before, inspect_state(fixture.store))
        self.commit_all(fixture.project, "different preimage")
        before = inspect_state(fixture.store)
        rejected = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", mcp_execution.wire_content(rejected.record)["code"])
        self.assertEqual(before, inspect_state(fixture.store))

    def test_large_correction_evidence_fits_complete_sdk_replies_and_dispatches(self) -> None:  # noqa: PLR0915 - native input journey
        fixture = self.correction_fixture(test_baseline="assert True\n" * 600_000)
        history_id, choice = self.submit_and_return(fixture, "large-return", committed=False)
        expected_diff = root.read_working_tree_candidate(fixture.project).diff
        (fixture.work / "artifacts").rename(fixture.work / "legacy-artifacts")
        views = fixture.work / "views" / "artifact-inputs"
        existing_projections = tuple(views.glob("*"))
        before_reads = inspect_state(fixture.store)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        common = roots | {"attempt_id": "work-a-1"}
        routes: tuple[tuple[str, JsonObject], ...] = (
            (server.CORRECTION_CONTEXT_TOOL, {**common, "correction_history_id": history_id}),
            (
                server.RETURN_CONTEXT_TOOL,
                {**common, "selection": {"kind": "historical", "return_history_id": history_id}},
            ),
            (
                server.RETURN_CONTEXT_TOOL,
                {**common, "selection": {"kind": "current-candidate", "return_history_id": history_id}},
            ),
        )
        replies = [advertised_reply(tool, arguments) for tool, arguments in routes]
        for (tool, arguments), reply in zip(routes, replies, strict=True):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertFalse(reply.is_error)
                serialized = reply.model_dump_json(by_alias=True, exclude_none=True).encode()
                self.assertLess(len(serialized), 16 << 20)
        for index, reply in enumerate(replies):
            content = reply.structured_content
            assert isinstance(content, dict)
            self.assertEqual("ready", content["status"], content)
            companion = reply.content[0]
            assert companion.type == "text"
            self.assertEqual(content, json.loads(companion.text))
            self.assertEqual(1, len(reply.content))
            selected = content if index == 0 else self.json_object(content["context"])
            evidence = self.json_object(selected["review_context"]) if index == 2 else selected
            self.assertNotIn("starting_snapshot", evidence)
            metadata = self.json_object(evidence["starting_snapshot_metadata"])
            self.assertNotIn("diff_base64", metadata)
            identity = self.json_object(evidence["starting_candidate"])
            reference = self.json_object(evidence["starting_candidate_reference"])
            verification = self.json_object(evidence["starting_candidate_read"])
            page = call_advertised_tool(str(verification["tool"]), self.json_object(verification["arguments"]))
            self.assertEqual("ok", page["status"], page)
            self.assertEqual(reference["artifact_ref_id"], self.json_object(page["source"])["artifact_ref_id"])
            self.assertIsNotNone(page["continuation"])
            snapshot_bytes = read_artifact_bytes(fixture.work, str(reference["selector"]))
            self.assertGreaterEqual(len(snapshot_bytes), 9_256_373)
            self.assertEqual(len(snapshot_bytes), reference["size_bytes"])
            self.assertEqual(hashlib.sha256(snapshot_bytes).hexdigest(), reference["sha256"])
            self.assertEqual(identity["content_sha256"], reference["sha256"])
            snapshot = candidate_snapshots.decode_candidate_snapshot(snapshot_bytes)
            self.assertEqual(expected_diff, snapshot.diff)
            self.assertEqual(snapshot.candidate, metadata["candidate"])
            self.assertEqual(len(expected_diff), metadata["diff_size_bytes"])
            self.assertEqual(hashlib.sha256(expected_diff).hexdigest(), metadata["diff_sha256"])
        self.assertEqual(existing_projections, tuple(views.glob("*")))
        self.assertEqual(before_reads, inspect_state(fixture.store))
        context = replies[0].structured_content
        assert isinstance(context, dict)
        review = self.json_object(choice["brief_review"])
        review["starting_candidate"] = context["starting_candidate"]
        review["correction_input"] = {"reason": context["correction_reason"]}
        set_correction_contract_review(
            review,
            ready_review(msgspec.convert(context["effective_brief"], type=work_brief_models.WorkBrief, strict=True)),
        )
        dispatched = fixture.call_advertised_tool(server.DISPATCH_TOOL, roots | {"dispatch": choice})
        self.assertEqual("ready", dispatched["status"], dispatched)
        selected_reference = self.json_object(context["starting_candidate_reference"])
        snapshot_path = views / f"{selected_reference['sha256']}.json"
        self.assertEqual(expected_diff, candidate_snapshots.decode_candidate_snapshot(snapshot_path.read_bytes()).diff)
        prompt_reference = self.json_object(dispatched["prompt_reference"])
        prompt = read_artifact_bytes(fixture.work, str(prompt_reference["selector"])).decode()
        self.assertIn(str(snapshot_path), prompt)
        self.assertIn(str(selected_reference["sha256"]), prompt)
        self.assertFalse((fixture.work / "artifacts").exists())

    def test_compact_sdk_schemas_preserve_reuse_and_reject_inline_predecessors(self) -> None:
        fixture = self.correction_fixture()
        history_id, _choice = self.submit_and_return(fixture, "schema-review", committed=False)
        common: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
        }
        routes: tuple[tuple[str, JsonObject], ...] = (
            (server.CORRECTION_CONTEXT_TOOL, {**common, "correction_history_id": history_id}),
            (
                server.RETURN_CONTEXT_TOOL,
                {**common, "selection": {"kind": "current-candidate", "return_history_id": history_id}},
            ),
        )
        for tool, arguments in routes:
            reply = advertised_reply(tool, arguments)
            assert isinstance(reply.structured_content, dict)
            result_type = (
                (
                    contracts.CorrectionContextReusable
                    if reply.structured_content["reuse_eligible"]
                    else contracts.CorrectionContextNotReusable
                )
                if tool == server.CORRECTION_CONTEXT_TOOL
                else contracts.ReturnContextReady
            )
            changes: tuple[JsonObject, ...] = (
                {"reuse_eligible": True, "reuse_blockers": ["Cannot reuse coverage."]},
                {"reuse_eligible": False, "reuse_blockers": []},
                {"starting_snapshot": {"diff_base64": ""}},
            )
            for change in changes:
                invalid = deepcopy(reply.structured_content)
                evidence = (
                    invalid
                    if tool == server.CORRECTION_CONTEXT_TOOL
                    else self.json_object(self.json_object(invalid["context"])["review_context"])
                )
                evidence.update(change)
                with self.subTest(tool=tool, change=change), self.assertRaises(RuntimeError):
                    validate_advertised_result(tool, invalid)
                if tool == server.RETURN_CONTEXT_TOOL and "reuse_eligible" in change:
                    # The nested reuse correlation is declared only on its field's schema.
                    msgspec.convert(invalid, type=result_type, strict=True)
                    continue
                with self.assertRaises(msgspec.ValidationError):
                    msgspec.convert(invalid, type=result_type, strict=True)
            predecessor = reply.structured_content | {
                "schema": "pinboard-correction-context/v1"
                if tool == server.CORRECTION_CONTEXT_TOOL
                else "pinboard-return-context/v1"
            }
            with self.assertRaises(RuntimeError):
                validate_advertised_result(tool, predecessor)
            with self.assertRaises(msgspec.ValidationError):
                msgspec.convert(predecessor, type=result_type, strict=True)

    def test_native_correction_context_binds_fresh_review_before_dispatch(self) -> None:
        fixture = self.correction_fixture(base_authority=EXTERNAL_AUTHORITY)
        (fixture.project / "architecture.md").write_text(
            "# Architecture\n\n## Contract\n\nTyped JSON stays canonical after correction.\n", encoding="utf-8"
        )
        history_id, choice = self.submit_and_return(fixture, "changed-source", committed=True)
        before = inspect_state(fixture.store)
        artifact_files = {
            path.relative_to(fixture.work): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (fixture.work / "artifacts").rglob("*")
            if path.is_file()
        }
        context = fixture.call_native_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertEqual("ready", context["status"], context)
        identity = self.json_object(context["starting_candidate"])
        snapshot_bytes = read_artifact_bytes(fixture.work, str(identity["selector"]))
        self.assertEqual(identity["content_sha256"], hashlib.sha256(snapshot_bytes).hexdigest())
        accepted_snapshot = candidate_snapshots.decode_candidate_snapshot(snapshot_bytes)
        snapshot = self.json_object(context["starting_snapshot_metadata"])
        self.assertEqual(accepted_snapshot.candidate, snapshot["candidate"])
        self.assertEqual(hashlib.sha256(accepted_snapshot.diff).hexdigest(), snapshot["diff_sha256"])
        self.assertEqual(len(accepted_snapshot.diff), snapshot["diff_size_bytes"])
        self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual(
            artifact_files,
            {
                path.relative_to(fixture.work): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (fixture.work / "artifacts").rglob("*")
                if path.is_file()
            },
        )
        effective = msgspec.convert(context["effective_brief"], type=work_brief_models.WorkBrief, strict=True)
        self.assertEqual(
            context["effective_brief_sha256"],
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(effective)).hexdigest(),
        )
        self.assertNotEqual(
            context["effective_brief_sha256"],
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest(),
        )
        review = self.json_object(choice["brief_review"])
        set_correction_contract_review(review, ready_review(effective))
        review["starting_candidate"] = context["starting_candidate"]
        review["correction_input"] = {"reason": context["correction_reason"]}
        stale = deepcopy(choice)
        set_correction_contract_review(self.json_object(stale["brief_review"]), ready_review(fixture.brief))
        rejected = self.dispatch_native(fixture, stale)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        wrong_snapshot = deepcopy(choice)
        self.json_object(self.json_object(wrong_snapshot["brief_review"])["starting_candidate"])["content_sha256"] = (
            "f" * 64
        )
        rejected = self.dispatch_native(fixture, wrong_snapshot)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual("ready", self.dispatch_native(fixture, choice)["status"])

    def test_dirty_commit_and_late_checkout_change_preserve_truthful_effects(self) -> None:
        fixture = self.correction_fixture()
        _, choice = self.submit_and_return(fixture, "committed-test", committed=True)
        test_file = fixture.project / "tests" / "test_only.py"
        exact = test_file.read_bytes()
        test_file.write_bytes(b"assert 'dirty'\n")
        before = inspect_state(fixture.store)
        rejected = self.dispatch_native(fixture, choice)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"])
        self.assertEqual(before, inspect_state(fixture.store))
        test_file.write_bytes(exact)
        observe = dispatch_operations._read_correction_start
        calls = 0

        def change_before_recheck(
            store: EvidenceSelectionSnapshot,
            source_checkout_root: Path,
            brief: work_brief_models.WorkBrief,
            dispatch: dispatch_operations.CorrectionDispatch,
        ) -> dispatch_operations.DispatchResult[dispatch_operations.CorrectionCheckoutWitness]:
            nonlocal calls
            calls += 1
            if calls == 2:
                test_file.write_bytes(b"assert 'changed during publication'\n")
            return observe(store, source_checkout_root, brief, dispatch)

        with patch.object(dispatch_operations, "_read_correction_start", side_effect=change_before_recheck):
            outcome = mcp_jobs._dispatch_job(
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                mcp_execution.CancellationToken(),
            )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", mcp_execution.wire_content(outcome.record)["code"])
        self.assertEqual("failed-after-publication", mcp_execution.wire_content(outcome.record)["status"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(outcome.record)["retry"])
        after = inspect_state(fixture.store)
        self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
        self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
        self.assertGreater(len(after.artifact_references), len(before.artifact_references))

    def test_correction_requires_complete_strict_record_and_initial_review_stays_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            initial = ready_review(work_a_brief(Path(directory)))
            self.assertIsInstance(work_briefs.decode_work_brief_review(initial), work_brief_models.WorkBriefReview)

        fixture = self.correction_fixture()
        _history_id, choice = self.submit_and_return(fixture, "strict-record", committed=False)
        fresh = self.json_object(choice["brief_review"])
        contract = self.json_object(fresh["contract_review"])
        changes: tuple[JsonObject, ...] = (
            {"unknown": True},
            {"starting_candidate": {}},
            {"correction_input": {"reason": ""}},
            {"reviewer_task_id": ""},
            {"contract_review": contract | {"reviewer_task_id": fresh["reviewer_task_id"]}},
            {"contract_review": contract | {"reviewer_task_id": "different-reviewer"}},
        )
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        before = inspect_state(fixture.store)
        for change in changes:
            review = fresh | change
            for file_input in (False, True):
                with self.subTest(change=change, file_input=file_input):
                    selected: JsonObject = choice | {"brief_review": review}
                    if file_input:
                        path = fixture.work / "invalid-review.json"
                        data = msgspec.json.encode(selected.pop("brief_review"))
                        path.write_bytes(data)
                        selected |= {
                            "kind": "correction-file",
                            "brief_review_path": str(path),
                            "brief_review_sha256": hashlib.sha256(data).hexdigest(),
                        }
                    rejected = fixture.call_advertised_tool(server.DISPATCH_TOOL, roots | {"dispatch": selected})
                    self.assertEqual("DISPATCH_INVALID", rejected["code"])
                    self.assertFalse(rejected["state_changed"])
                    self.assertEqual(before, inspect_state(fixture.store))

    def current_candidate_choice(self, fixture: CheckpointFixture, history_id: int, choice: JsonObject) -> JsonObject:
        context = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", context["status"], context)
        selected = self.json_object(context["context"])
        correction = self.json_object(selected["review_context"])
        result = deepcopy(choice)
        source = self.json_object(result["brief_review"])
        effective = msgspec.convert(correction["effective_brief"], type=work_brief_models.WorkBrief, strict=True)
        set_correction_contract_review(source, ready_review(effective))
        source["starting_candidate"] = correction["starting_candidate"]
        source["correction_input"] = {"reason": correction["correction_reason"]}
        result["kind"] = "candidate-correction"
        result["brief_review"] = {
            "schema": "pinboard-dispatch-current-correction-source-review/v1",
            "boundary": "cross-boundary",
            "source_review": source,
            "current_candidate": selected["current_candidate"],
        }
        return result

    def test_advertised_candidate_correction_accepts_tracked_and_untracked_drift(self) -> None:
        for tracked_drift in (False, True):
            with self.subTest(tracked_drift=tracked_drift):
                fixture = self.correction_fixture()
                history_id, choice = self.submit_and_return(fixture, "returned", committed=True)
                scratch = fixture.project / "scratch.txt"
                scratch.write_text("untracked content is not candidate identity\n")
                if tracked_drift:
                    (fixture.project / "tests" / "test_only.py").write_text("assert 'reviewed drift'\n")
                before = inspect_state(fixture.store)
                ordinary = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                )
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", ordinary["code"], ordinary)
                self.assertEqual(before, inspect_state(fixture.store))
                current = self.current_candidate_choice(fixture, history_id, choice)
                binding = self.json_object(self.json_object(current["brief_review"])["current_candidate"])
                self.assertEqual(["scratch.txt"], binding["omitted_untracked_paths"])
                scratch.write_text("different omitted bytes\n")
                ready = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": current},
                )
                self.assertEqual("ready", ready["status"], ready)
                prompt_reference = self.json_object(ready["prompt_reference"])
                prompt = read_artifact_bytes(fixture.work, str(prompt_reference["selector"]))
                self.assertEqual(prompt_reference["sha256"], hashlib.sha256(prompt).hexdigest())
                self.assertIn(msgspec.json.encode(binding, order="sorted"), prompt)
                fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
                accepted = [
                    ref
                    for ref in inspect_state(fresh).artifact_references
                    if b"pinboard-current-correction-source-review/v1"
                    in read_artifact_bytes(fixture.work, ref.selector)
                ]
                self.assertEqual(1, len(accepted))
                evidence = msgspec.json.decode(
                    read_artifact_bytes(fixture.work, accepted[0].selector),
                    type=work_brief_models.CurrentCorrectionReview,
                )
                self.assertEqual(binding, msgspec.json.decode(msgspec.json.encode(evidence.current_candidate)))

    def test_sdk_cross_boundary_candidate_correction_separates_input_and_persisted_identities(self) -> None:
        fixture = self.correction_fixture()
        history_id, choice = self.submit_and_return(fixture, "returned", committed=True)
        current = self.current_candidate_choice(fixture, history_id, choice)
        review = self.json_object(current["brief_review"])
        current_bytes = msgspec.json.encode(review)
        self.assertIsInstance(
            msgspec.json.decode(current_bytes, type=contracts.CurrentCorrectionReviewInput),
            contracts.CurrentCrossBoundaryCorrectionReviewInput,
        )
        with self.assertRaises(msgspec.ValidationError):
            msgspec.json.decode(current_bytes, type=work_brief_models.CurrentCorrectionReview)

        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        selected = fixture.work / "selected-current-review.json"
        file_choice = {key: value for key, value in current.items() if key != "brief_review"} | {
            "kind": "candidate-correction-file",
            "brief_review_path": str(selected),
        }

        def dispatch_file(data: bytes) -> JsonObject:
            selected.write_bytes(data)
            return fixture.call_advertised_tool(
                server.DISPATCH_TOOL,
                roots | {"dispatch": file_choice | {"brief_review_sha256": hashlib.sha256(data).hexdigest()}},
            )

        ready = fixture.call_advertised_tool(server.DISPATCH_TOOL, roots | {"dispatch": current})
        self.assertEqual("ready", ready["status"], ready)
        from_file = dispatch_file(current_bytes)
        self.assertEqual("ready", from_file["status"], from_file)
        inline_prompt = self.json_object(ready["prompt_reference"])
        file_prompt = self.json_object(from_file["prompt_reference"])
        self.assertEqual(inline_prompt["sha256"], file_prompt["sha256"])

        before = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        artifacts = [
            read_artifact_bytes(fixture.work, ref.selector)
            for ref in before.artifact_references
            if b"pinboard-current-correction-source-review/v1" in read_artifact_bytes(fixture.work, ref.selector)
        ]
        self.assertEqual(1, len(artifacts))
        persisted = artifacts[0]
        self.assertIsInstance(
            msgspec.json.decode(persisted, type=work_brief_models.CurrentCorrectionReview),
            work_brief_models.CurrentCrossBoundaryCorrectionReview,
        )
        with self.assertRaises(msgspec.ValidationError):
            msgspec.json.decode(persisted, type=contracts.CurrentCorrectionReviewInput)

        for result in (
            fixture.call_advertised_tool(
                server.DISPATCH_TOOL, roots | {"dispatch": current | {"brief_review": msgspec.json.decode(persisted)}}
            ),
            dispatch_file(persisted),
        ):
            self.assertEqual("DISPATCH_INVALID", result["code"], result)
            self.assertFalse(result["state_changed"])
            self.assertEqual("unchanged", result["effect"])
            self.assertEqual([], result["changed_surfaces"])
        self.assertEqual(before, inspect_state(fixture.store))

    def test_advertised_correction_reviews_a_removed_authority(self) -> None:  # noqa: PLR0915 - one correction and re-review journey
        for committed in (False, True):
            with self.subTest(committed=committed):
                fixture = self.correction_fixture()
                history_id, choice = self.submit_and_return(fixture, "original-return", committed=True)
                source = fixture.project / "architecture.md"
                roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
                if committed:
                    source.rename(fixture.project / "replacement.md")
                    candidate = self.commit_all(fixture.project, "rename reviewed authority")
                    lease = self.native_attempt_acquire(fixture, "removed-authority")
                    submitted = self.transition_result(
                        fixture,
                        self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
                        {"candidate": candidate},
                    )
                    self.assertEqual("committed", submitted["status"], submitted)
                    returned = self._return_pf(fixture, "Review the renamed source.", "renamed")
                    self.assertEqual("committed", returned["status"], returned)
                    history_id = returned["history_id"]
                    assert isinstance(history_id, int)
                    context = fixture.call_advertised_tool(
                        server.CORRECTION_CONTEXT_TOOL,
                        {**roots, "attempt_id": "work-a-1", "correction_history_id": history_id},
                    )
                    self.assertEqual("ready", context["status"], context)
                    self.assertFalse(context["reuse_eligible"])
                    self.assertIn("architecture.md", str(context["reuse_blockers"]))
                    action = self.project_action(fixture, "dispatch:work-a-1")
                    choice["receipt"] = {
                        "action_id": action["action_id"],
                        "subject_revision": action["subject_revision"],
                    }
                    choice["correction_history_id"] = history_id
                    review = self.json_object(choice["brief_review"])
                    effective = msgspec.convert(
                        context["effective_brief"], type=work_brief_models.WorkBrief, strict=True
                    )
                    set_correction_contract_review(review, ready_review(effective))
                    review["starting_candidate"] = context["starting_candidate"]
                    review["correction_input"] = {"reason": context["correction_reason"]}
                    before = inspect_state(fixture.store)
                    reuse = fixture.call_advertised_tool(
                        server.DISPATCH_TOOL, {**roots, "dispatch": self.reuse_choice(fixture, choice)}
                    )
                    self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", reuse["code"], reuse)
                    self.assertEqual(before, inspect_state(fixture.store))
                else:
                    source.unlink()
                    choice = self.current_candidate_choice(fixture, history_id, choice)
                    binding = self.json_object(self.json_object(choice["brief_review"])["current_candidate"])
                    self.assertEqual([], binding["omitted_untracked_paths"])
                    review_bytes = msgspec.json.encode(choice.pop("brief_review"), order="sorted") + b"\n"
                    review_file = fixture.work / "current-correction-review.json"
                    review_file.write_bytes(review_bytes)
                    choice.update(
                        kind="candidate-correction-file",
                        brief_review_path=str(review_file),
                        brief_review_sha256=hashlib.sha256(review_bytes).hexdigest(),
                    )
                ready = fixture.call_advertised_tool(server.DISPATCH_TOOL, {**roots, "dispatch": choice})
                self.assertEqual("ready", ready["status"], ready)
                self.assertFalse(source.exists())
                (fixture.project / "tests" / "test_only.py").write_text("assert 'corrected'\n", encoding="utf-8")
                corrected = self.commit_all(fixture.project, "correct the returned commit")
                lease = self.native_attempt_acquire(fixture, "correction")
                submitted = self.transition_result(
                    fixture,
                    self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
                    {"candidate": corrected},
                )
                self.assertEqual("committed", submitted["status"], submitted)
                fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
                resubmission = fresh.read_candidate_snapshot_context(AttemptId("work-a-1"))
                assert resubmission is not None
                snapshot = candidate_snapshots.decode_candidate_snapshot(
                    read_artifact_bytes(fixture.work, resubmission.reference.selector)
                )
                self.assertEqual(corrected, snapshot.candidate)
                self.assertFalse(source.exists())
                rereview = fixture.call_advertised_tool(
                    server.REVIEW_JOB_TOOL,
                    {
                        **roots,
                        "review": {
                            "kind": "correction",
                            "attempt_id": "work-a-1",
                            "candidate_revision": corrected,
                            "correction_history_id": history_id,
                            "runtime": "codex",
                            "background": False,
                        },
                    },
                )
                self.assertEqual("ready", rereview["status"], rereview)

    def test_current_candidate_binding_and_independent_source_gates_reject_before_effects(self) -> None:
        fixture = self.correction_fixture()
        history_id, exact = self.submit_and_return(fixture, "returned", committed=False)
        tracked = fixture.project / "tests" / "test_only.py"
        tracked.write_text("assert 'reviewed drift'\n")
        current = self.current_candidate_choice(fixture, history_id, exact)
        binding = self.json_object(self.json_object(current["brief_review"])["current_candidate"])
        wrong = deepcopy(current)
        self.json_object(self.json_object(wrong["brief_review"])["current_candidate"])["candidate"] = (
            "working-tree-state-sha256:" + "f" * 64
        )
        wrong_reason = deepcopy(current)
        self.json_object(
            self.json_object(self.json_object(wrong_reason["brief_review"])["source_review"])["correction_input"]
        )["reason"] = "wrong reason"
        wrong_identity = deepcopy(current)
        self.json_object(
            self.json_object(self.json_object(wrong_identity["brief_review"])["source_review"])["starting_candidate"]
        )["content_sha256"] = "f" * 64
        for invalid in (wrong, wrong_reason, wrong_identity):
            before = inspect_state(fixture.store)
            result = self.dispatch_native(fixture, invalid)
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
            self.assertFalse(result["state_changed"])
            self.assertEqual(before, inspect_state(fixture.store))
        scratch = fixture.project / "scratch.txt"
        scratch.write_text("new omitted name\n")
        before = inspect_state(fixture.store)
        result = self.dispatch_native(fixture, current)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
        self.assertEqual(before, inspect_state(fixture.store))
        scratch.unlink()
        source = fixture.project / "architecture.md"
        previous = source.read_bytes()
        source.write_bytes(previous + b"Changed reviewed source.\n")
        result = self.dispatch_native(fixture, current)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
        source.write_bytes(previous)
        subprocess.run(["git", "switch", "-c", "wrong-branch"], cwd=fixture.project, check=True, capture_output=True)
        result = self.dispatch_native(fixture, current)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
        subprocess.run(["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True)
        self.commit_all(fixture.project, "changed returned HEAD")
        self.json_object(self.json_object(current["brief_review"])["current_candidate"])["candidate"] = (
            root.read_working_tree_candidate(fixture.project).identity
        )
        result = self.dispatch_native(fixture, current)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", result["code"], result)
        self.assertEqual([], binding["omitted_untracked_paths"])

    def test_current_candidate_publication_rechecks_paths_and_reports_committed_effects(self) -> None:
        for publication_stage in (2, 3):
            with self.subTest(publication_stage=publication_stage):
                self.check_publication_recheck(publication_stage)

    def check_publication_recheck(self, publication_stage: int) -> None:
        fixture = self.correction_fixture()
        history_id, exact = self.submit_and_return(fixture, "returned", committed=True)
        current = self.current_candidate_choice(fixture, history_id, exact)
        observed = dispatch_operations._read_correction_start
        calls = 0

        def change_after_review(
            store: EvidenceSelectionSnapshot,
            source_checkout_root: Path,
            brief: work_brief_models.WorkBrief,
            choice: dispatch_operations.CorrectionPreparation,
        ) -> dispatch_operations.DispatchResult[dispatch_operations.CorrectionCheckoutWitness]:
            nonlocal calls
            calls += 1
            if calls == publication_stage:
                (fixture.project / "late-scratch.txt").write_text("late omitted name\n")
            return observed(store, source_checkout_root, brief, choice)

        before = inspect_state(fixture.store)
        with patch.object(dispatch_operations, "_read_correction_start", side_effect=change_after_review):
            result = self.dispatch_native(fixture, current)
        self.assertEqual("failed-after-publication", result["status"], result)
        self.assertEqual("do-not-retry", result["retry"])
        after = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
        self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
        self.assertGreater(len(after.artifact_references), len(before.artifact_references))

    def test_historical_return_read_rejects_wrong_absent_and_damaged_selected_evidence(self) -> None:
        fixture = self.correction_fixture()
        history_id, choice = self.submit_and_return(fixture, "returned", committed=True)
        arguments: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
            "selection": {"kind": "historical", "return_history_id": history_id},
        }
        returned = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
        selected = self.json_object(returned["context"])
        before = inspect_state(fixture.store)
        absent_selection: JsonObject = {"kind": "historical", "return_history_id": 999999}
        invalid_requests: tuple[JsonObject, ...] = (
            arguments | {"attempt_id": "work-b-1"},
            arguments | {"selection": absent_selection},
        )
        for invalid in invalid_requests:
            result = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, invalid)
            self.assertEqual("rejected", result["status"], result)
            self.assertEqual(before, inspect_state(fixture.store))
        reference = self.json_object(selected["starting_candidate"])
        original = read_artifact_bytes(fixture.work, str(reference["selector"]))
        common = arguments.copy()
        del common["selection"]
        current_arguments = common.copy()
        current_arguments["selection"] = {"kind": "current-candidate", "return_history_id": history_id}
        routes: tuple[tuple[str, JsonObject], ...] = (
            (server.CORRECTION_CONTEXT_TOOL, common | {"correction_history_id": history_id}),
            (server.RETURN_CONTEXT_TOOL, arguments),
            (server.RETURN_CONTEXT_TOOL, current_arguments),
        )
        for damage in ("missing", "corrupt"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    replace_artifact_payload(fixture.work, str(reference["selector"]), None)
                else:
                    replace_artifact_payload(fixture.work, str(reference["selector"]), b"damaged selected snapshot\n")
                try:
                    for tool, request in routes:
                        with self.subTest(tool=tool, request=request):
                            result = fixture.call_advertised_tool(tool, request)
                            self.assertEqual("DISPATCH_BRIEF_REVIEW_INVALID", result["code"], result)
                            self.assertFalse(result["state_changed"])
                            self.assertEqual("unchanged", result["effect"])
                            self.assertEqual([], result["changed_surfaces"])
                    verification = self.json_object(selected["starting_candidate_read"])
                    rejected = fixture.call_advertised_tool(
                        str(verification["tool"]), self.json_object(verification["arguments"])
                    )
                    self.assertEqual("EVIDENCE_READ_INVALID", rejected["code"], rejected)
                    self.assertFalse(rejected["state_changed"])
                finally:
                    replace_artifact_payload(fixture.work, str(reference["selector"]), original)
                self.assertEqual(before, inspect_state(fixture.store))

        for change in ({"status": "drifted"}, {"schema": "pinboard-return-context/v99"}, {"unknown": True}):
            with self.assertRaises(msgspec.ValidationError):
                msgspec.convert(returned | change, type=contracts.ReturnContextReady, strict=True)
        invalid = deepcopy(choice)
        invalid["kind"] = "candidate-correction"
        invalid["brief_review"] = {
            "schema": "pinboard-dispatch-current-correction-source-review/v1",
            "boundary": "unknown",
            "source_review": choice["brief_review"],
            "current_candidate": {"candidate": "f" * 64, "omitted_untracked_paths": ["scratch.txt"]},
        }
        self.assertEqual("DISPATCH_INVALID", self.dispatch_native(fixture, invalid)["code"])

    def test_historical_read_preserves_selected_evidence_with_unrelated_damaged_receipts_before_and_after_return(
        self,
    ) -> None:
        fixture = self.correction_fixture()
        (fixture.project / "tests" / "test_only.py").write_text("assert 'returned'\n", encoding="utf-8")
        candidate = self.commit_all(fixture.project, "returned")
        lease = self.native_attempt_acquire(fixture, "returned")
        action = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        payload = fixture.work / "submit.json"
        payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
        submission = self.transition_json(fixture, action, payload)
        submission_history_id = submission["history_id"]
        assert isinstance(submission_history_id, int)
        database = fixture.work / "state.sqlite3"

        def add_unrelated_damaged_receipts(template_history_id: int) -> None:
            connection = sqlite3.connect(database)
            try:
                last = connection.execute(
                    "SELECT MAX(history_id), MAX(project_revision) FROM transition_history"
                ).fetchone()
                assert last is not None
                for index in range(1, 201):
                    connection.execute(
                        """INSERT INTO transition_history (
                            history_id, project_revision, action_id, action_kind, subject_id,
                            artifact_ref_id, artifact_kind, authorization_kind, actor_task_id, actor_host_id,
                            input_schema, input_json, outcome_schema, outcome_json, committed_at
                        ) SELECT ?, ?, action_id, action_kind, 'unrelated-attempt', artifact_ref_id, artifact_kind,
                                 authorization_kind, actor_task_id, actor_host_id, input_schema, '{}', outcome_schema,
                                 '{}', committed_at FROM transition_history WHERE history_id = ?""",
                        (last[0] + index, last[1] + index, template_history_id),
                    )
                connection.execute("UPDATE project_meta SET revision = ? WHERE singleton = 1", (last[1] + 200,))
                connection.commit()
            finally:
                connection.close()

        add_unrelated_damaged_receipts(submission_history_id)
        payload.write_text(json.dumps(self._pf("Repair the test-only candidate.", "historical")), encoding="utf-8")
        returned = self.transition_json(
            fixture, self.project_action(fixture, "return-for-correction:work-a-1"), payload
        )
        history_id = returned["history_id"]
        assert isinstance(history_id, int)
        arguments: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
            "selection": {"kind": "historical", "return_history_id": history_id},
        }
        baseline = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
        self.assertEqual("ready", baseline["status"], baseline)
        selected = self.json_object(baseline["context"])
        receipt = self.json_object(selected["return_receipt"])
        self.assertEqual(history_id, receipt["history_id"])
        self.assertEqual(returned["committed_revision"], receipt["project_revision"])
        self.assertEqual("Repair the test-only candidate.", selected["correction_reason"])
        self.assertEqual(candidate, self.json_object(selected["starting_snapshot_metadata"])["candidate"])
        reference = self.json_object(selected["starting_candidate"])
        self.assertEqual(
            reference["content_sha256"],
            hashlib.sha256(read_artifact_bytes(fixture.work, str(reference["selector"]))).hexdigest(),
        )
        add_unrelated_damaged_receipts(history_id)
        before_database = database.read_bytes()
        before_artifacts = {
            path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()
        }
        with (
            patch(
                "pinboard.adapters.sqlite.state.read_state", side_effect=AssertionError("full validation is unrelated")
            ),
            patch(
                "pinboard.adapters.sqlite.state.read_project_export_state",
                side_effect=AssertionError("export is unrelated"),
            ),
        ):
            grown = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
        self.assertEqual(baseline, grown)
        self.assertEqual(before_database, database.read_bytes())
        self.assertEqual(
            before_artifacts,
            {path: path.read_bytes() for path in (fixture.work / "artifacts").rglob("*") if path.is_file()},
        )

    def test_final_source_read_failure_distinguishes_new_publication_from_unchanged_reuse(self) -> None:
        read = SQLiteEvidenceSnapshot.read
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                fixture = self.correction_fixture()
                history_id, exact = self.submit_and_return(fixture, "returned", committed=True)
                current = self.current_candidate_choice(fixture, history_id, exact)
                if reuse:
                    self.assertEqual("ready", self.dispatch_native(fixture, current)["status"])
                brief_reads = 0

                def fail_selected_brief(snapshot: SQLiteEvidenceSnapshot, reference: ArtifactIdentity) -> bytes:
                    nonlocal brief_reads
                    if reference.kind == work_models.ArtifactKind.BRIEF:
                        brief_reads += 1
                        if brief_reads == 2:
                            raise StorageError(StorageErrorCode.IO_ERROR, "Selected brief cannot be reread.")
                    return read(snapshot, reference)

                before = inspect_state(fixture.store)
                with patch.object(SQLiteEvidenceSnapshot, "read", new=fail_selected_brief):
                    result = fixture.call_advertised_tool(
                        server.DISPATCH_TOOL,
                        {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": current},
                    )
                self.assertEqual("DISPATCH_REVIEW_READ_FAILED", result["code"], result)
                self.assertEqual("rejected" if reuse else "failed-after-publication", result["status"])
                self.assertEqual("unchanged" if reuse else "committed", result["effect"])
                self.assertEqual("correct-input" if reuse else "do-not-retry", result["retry"])
                after = inspect_state(fixture.store)
                self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
                self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
                if reuse:
                    self.assertEqual(before, after)

    def test_historical_read_survives_pause_and_new_protected_review_without_correction_authority(self) -> None:
        for state in ("paused", "review"):
            with self.subTest(state=state):
                fixture = self.correction_fixture()
                history_id, _choice = self.submit_and_return(fixture, "returned", committed=False)
                arguments: JsonObject = {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "selection": {"kind": "historical", "return_history_id": history_id},
                }
                original = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
                match state:
                    case "paused":
                        paused = self.transition_result(
                            fixture,
                            self.project_action(fixture, "pause:work-a-1"),
                            {"reason": "Wait for the maintainer.", "unblocker": HOLD_UNBLOCKER},
                        )
                        self.assertEqual("committed", paused["status"], paused)
                    case "review":
                        (fixture.project / "tracked.txt").write_text("new protected review candidate\n")
                        lease = self.native_attempt_acquire(fixture, "new-review-worker")
                        action = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
                        submitted = self.transition_result(
                            fixture, action, {"candidate": root.read_working_tree_candidate(fixture.project).identity}
                        )
                        self.assertEqual("committed", submitted["status"], submitted)
                before = inspect_state(fixture.store)
                historical = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
                self.assertEqual(original, historical)
                if state == "review":
                    protected = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
                    assert protected is not None
                    protected_bytes = read_artifact_bytes(fixture.work, protected.reference.selector)
                    replace_artifact_payload(
                        fixture.work, protected.reference.selector, b"unrelated newer protected snapshot damage\n"
                    )
                    with patch.object(
                        SQLiteWorkStore,
                        "read_review_job_context",
                        side_effect=AssertionError("current review context is unrelated"),
                    ):
                        selected = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, arguments)
                    self.assertEqual(original, selected)
                    verification = self.json_object(self.json_object(selected["context"])["starting_candidate_read"])
                    recovered = fixture.call_advertised_tool(
                        str(verification["tool"]), self.json_object(verification["arguments"])
                    )
                    self.assertEqual("ok", recovered["status"], recovered)
                    replace_artifact_payload(fixture.work, protected.reference.selector, protected_bytes)
                selection: JsonObject = {"kind": "current-candidate", "return_history_id": history_id}
                forbidden = fixture.call_advertised_tool(
                    server.RETURN_CONTEXT_TOOL, arguments | {"selection": selection}
                )
                self.assertEqual("DISPATCH_ATTEMPT_NOT_ACTIVE", forbidden["code"], forbidden)
                self.assertEqual(before, inspect_state(fixture.store))

    def test_current_candidate_read_rejects_noncanonical_omitted_names_before_result_or_publication(self) -> None:
        fixture = self.correction_fixture()
        history_id, _choice = self.submit_and_return(fixture, "returned", committed=True)
        (fixture.project / "scratch*.txt").write_text("omitted bytes\n")
        before = inspect_state(fixture.store)
        result = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("DISPATCH_CHECKOUT_MISMATCH", result["code"], result)
        self.assertFalse(result["state_changed"])
        self.assertEqual(before, inspect_state(fixture.store))

    def test_advertised_correction_binding_mismatch_diagnostics(self) -> None:
        self.fixed_native_time()
        fixture = self.correction_fixture()
        history_id, full_choice = self.submit_and_return(fixture, "binding-diagnostic", committed=True)
        reuse_choice = self.reuse_choice(fixture, full_choice)
        candidate_choice = self.current_candidate_choice(fixture, history_id, full_choice)

        correction_ctx = fixture.call_advertised_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertEqual("ready", correction_ctx["status"], correction_ctx)
        return_ctx = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", return_ctx["status"], return_ctx)
        return_review_ctx = self.json_object(self.json_object(return_ctx["context"])["review_context"])
        expected_brief_sha = str(correction_ctx["effective_brief_sha256"])
        expected_checkpoint_sha = str(correction_ctx["checkpoint_sha256"])
        self.assertEqual(expected_brief_sha, return_review_ctx["effective_brief_sha256"])
        self.assertEqual(expected_checkpoint_sha, return_review_ctx["checkpoint_sha256"])

        stale_full = deepcopy(full_choice)
        self.json_object(self.json_object(stale_full["brief_review"])["contract_review"])["checkpoint_sha256"] = (
            "f" * 64
        )
        stale_candidate = deepcopy(candidate_choice)
        self.json_object(
            self.json_object(self.json_object(stale_candidate["brief_review"])["source_review"])["contract_review"]
        )["checkpoint_sha256"] = "f" * 64
        stale_reuse = deepcopy(reuse_choice)
        self.json_object(stale_reuse["brief_review"])["accepted_brief_sha256"] = "f" * 64

        before = inspect_state(fixture.store)
        for label, invalid, field_name, expected_val in (
            ("correction", stale_full, "checkpoint_sha256", expected_checkpoint_sha),
            ("candidate-correction", stale_candidate, "checkpoint_sha256", expected_checkpoint_sha),
            ("reuse-correction", stale_reuse, "accepted_brief_sha256", expected_brief_sha),
        ):
            with self.subTest(kind=label):
                rejected = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": invalid},
                )
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"], rejected)
                self.assertEqual("correct-input", rejected["retry"], rejected)
                self.assertFalse(rejected["state_changed"], rejected)
                self.assertEqual(
                    [{"field": field_name, "expected": expected_val, "observed": "f" * 64}],
                    rejected["mismatches"],
                )
                observed = rejected["observed"]
                assert isinstance(observed, list)
                observed_by_field = {fact["field"]: fact["value"] for fact in observed if isinstance(fact, dict)}
                self.assertEqual("pinboard_correction_context", observed_by_field["binding_source_tool"])
                self.assertEqual("pinboard_return_context", observed_by_field["alternate_binding_source_tool"])
                self.assertEqual("current-candidate", observed_by_field["alternate_binding_source_selection"])
                self.assertEqual("candidate-correction", observed_by_field["next_dispatch_kind"])
                self.assertIn("pinboard_correction_context", str(rejected["message"]))
                self.assertIn("pinboard_return_context", str(rejected["message"]))
                self.assertEqual(before, inspect_state(fixture.store))

        dispatched_reuse = fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": reuse_choice},
        )
        self.assertEqual("ready", dispatched_reuse["status"], dispatched_reuse)

    def test_advertised_correction_binding_sources_agree_on_own_candidate_drift(self) -> None:
        fixture = self.correction_fixture()
        (fixture.project / "architecture.md").write_text(
            "# Architecture\n\n## Contract\n\nTyped JSON stays canonical after the candidate's edit.\n",
            encoding="utf-8",
        )
        history_id, _ = self.submit_and_return(fixture, "own-drift-binding", committed=True)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        correction_ctx = fixture.call_advertised_tool(
            server.CORRECTION_CONTEXT_TOOL, roots | {"attempt_id": "work-a-1", "correction_history_id": history_id}
        )
        return_ctx = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            roots
            | {
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual(("ready", "ready"), (correction_ctx["status"], return_ctx["status"]))
        return_review_ctx = self.json_object(self.json_object(return_ctx["context"])["review_context"])
        accepted_sha256 = hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest()
        for field in ("effective_brief_sha256", "checkpoint_sha256", "reviewed_authority_set_sha256", "reuse_eligible"):
            with self.subTest(field=field):
                self.assertEqual(correction_ctx[field], return_review_ctx[field])
        self.assertEqual(accepted_sha256, correction_ctx["effective_brief_sha256"])

    def test_advertised_local_correction_binding_mismatch_diagnostic(self) -> None:
        self.fixed_native_time()
        local_fixture = self.checkpoint_fixture(local=True)
        local_snapshot_ctx = local_fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert local_snapshot_ctx is not None
        local_reason = "Submit a clean local commit."
        local_history_id = self.return_for_correction(local_fixture, local_reason, "local-binding")
        (local_fixture.project / "return-local-binding.json").unlink()
        local_fixture = self.pause_and_resume(local_fixture, 2)
        local_ctx = local_fixture.call_advertised_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(local_fixture.project),
                "work_root": str(local_fixture.work),
                "attempt_id": "work-a-1",
                "correction_history_id": local_history_id,
            },
        )
        self.assertEqual("ready", local_ctx["status"], local_ctx)
        local_expected_sha = str(local_ctx["effective_brief_sha256"])
        local_action = self.project_action(local_fixture, "dispatch:work-a-1")
        local_review: JsonObject = {
            "schema": "pinboard-local-correction-source-review/v1",
            "accepted_brief_sha256": local_expected_sha,
            "reviewer_task_id": "independent-local-reviewer",
            "starting_candidate": local_ctx["starting_candidate"],
            "correction_input": {"reason": local_reason},
            "assessment": "Local candidate assessment is complete.",
        }
        local_environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(local_fixture.project),
            branch=local_fixture.brief.branch,
            starting_revision=local_fixture.brief.base_revision,
        )
        local_choice: JsonObject = {
            "kind": "local-correction",
            "receipt": {
                "action_id": local_action["action_id"],
                "subject_revision": local_action["subject_revision"],
            },
            "checkpoint_id": local_fixture.brief.checkpoint.checkpoint_id,
            "environment": msgspec.to_builtins(local_environment, enc_hook=test_dispatch.dispatch_environment_enc_hook),
            "prompt": None,
            "review_id": "local-binding-review",
            "correction_history_id": local_history_id,
            "brief_review": local_review,
        }
        stale_local = deepcopy(local_choice)
        self.json_object(stale_local["brief_review"])["accepted_brief_sha256"] = "f" * 64
        local_before = inspect_state(local_fixture.store)
        local_rejected = local_fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {
                "project_root": str(local_fixture.project),
                "work_root": str(local_fixture.work),
                "dispatch": stale_local,
            },
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", local_rejected["code"], local_rejected)
        self.assertEqual(
            [{"field": "accepted_brief_sha256", "expected": local_expected_sha, "observed": "f" * 64}],
            local_rejected["mismatches"],
        )
        local_observed = local_rejected["observed"]
        assert isinstance(local_observed, list)
        local_observed_map = {fact["field"]: fact["value"] for fact in local_observed if isinstance(fact, dict)}
        self.assertEqual("pinboard_correction_context", local_observed_map["binding_source_tool"])
        self.assertEqual("pinboard_return_context", local_observed_map["alternate_binding_source_tool"])
        self.assertEqual("local-correction", local_observed_map["next_dispatch_kind"])
        self.assertIn("dispatch.kind 'local-correction'", str(local_rejected["message"]))
        self.assertEqual(local_before, inspect_state(local_fixture.store))
        local_ready = local_fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {
                "project_root": str(local_fixture.project),
                "work_root": str(local_fixture.work),
                "dispatch": local_choice,
            },
        )
        self.assertEqual("ready", local_ready["status"], local_ready)

    def test_advertised_replacement_readiness_binding_mismatch_diagnostic(self) -> None:
        self.fixed_native_time()
        replacement_fixture = self.correction_fixture()
        old_history, _old_choice = self.submit_and_return(replacement_fixture, "replacement-diag", committed=True)
        candidate = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=replacement_fixture.project, check=True, capture_output=True, text=True
        ).stdout.strip()
        checkpoint = replacement_fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        replacement_brief = msgspec.structs.replace(
            replacement_fixture.brief,
            artifact_revision=replacement_fixture.brief.artifact_revision + 1,
            checkpoint=msgspec.structs.replace(
                checkpoint,
                title="Replacement checkpoint for binding diagnostic",
            ),
        )
        published = replacement_fixture.call_advertised_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(replacement_fixture.project),
                "work_root": str(replacement_fixture.work),
                "brief": msgspec.to_builtins(replacement_brief),
            },
        )
        self.assertEqual("committed", published["status"], published)
        brief_ref = self.json_object(published["reference"])
        rebound = self.transition_result(
            replacement_fixture,
            self.project_action(replacement_fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement_brief.branch,
                "base_revision": replacement_brief.base_revision,
                "brief_artifact_ref_id": brief_ref["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        replacement_fixture = dataclasses.replace(replacement_fixture, brief=replacement_brief)
        replacement_status = replacement_fixture.call_advertised_tool(
            server.BRIEF_REVIEW_TOOL,
            {
                "request": {
                    "operation": "status",
                    "project_root": str(replacement_fixture.project),
                    "work_root": str(replacement_fixture.work),
                    "brief_artifact_ref_id": brief_ref["artifact_ref_id"],
                }
            },
        )
        returned_context = SQLiteWorkStore(replacement_fixture.work / "state.sqlite3").read_review_job_context(
            AttemptId("work-a-1"), None, HistoryId(old_history), None, None
        )
        assert returned_context is not None and returned_context.returned_candidate_snapshot is not None
        replacement_choice = self.correction_choice(
            replacement_fixture,
            "replacement-readiness-diag",
            returned_context.returned_candidate_snapshot.reference,
            old_history,
            "Repair the test-only candidate.",
        )
        replacement_choice["kind"] = "replacement-readiness"
        replacement_choice["current_candidate"] = candidate
        del replacement_choice["environment"]
        del replacement_choice["prompt"]
        stale_replacement = deepcopy(replacement_choice)
        self.json_object(self.json_object(stale_replacement["brief_review"])["contract_review"])[
            "checkpoint_sha256"
        ] = "f" * 64
        replacement_rejected = replacement_fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {
                "project_root": str(replacement_fixture.project),
                "work_root": str(replacement_fixture.work),
                "dispatch": stale_replacement,
            },
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", replacement_rejected["code"], replacement_rejected)
        self.assertEqual(
            [
                {
                    "field": "checkpoint_sha256",
                    "expected": replacement_status["checkpoint_sha256"],
                    "observed": "f" * 64,
                }
            ],
            replacement_rejected["mismatches"],
        )
        replacement_observed = replacement_rejected["observed"]
        assert isinstance(replacement_observed, list)
        replacement_observed_map = {
            fact["field"]: fact["value"] for fact in replacement_observed if isinstance(fact, dict)
        }
        self.assertEqual("pinboard_brief_review", replacement_observed_map["binding_source_tool"])
        self.assertEqual("status", replacement_observed_map["binding_source_operation"])
        replacement_ready = replacement_fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {
                "project_root": str(replacement_fixture.project),
                "work_root": str(replacement_fixture.work),
                "dispatch": replacement_choice,
            },
        )
        self.assertEqual("replacement-ready", replacement_ready["status"], replacement_ready)

    def test_advertised_return_reason_line_break_diagnostic_and_controls(self) -> None:
        self.fixed_native_time()
        escaped_text = r"First line\nSecond line"
        actual_text = "First line\nSecond line"
        for label, canonical_reason, supplied_reason in (
            ("canonical-escaped-supplied-actual", escaped_text, actual_text),
            ("canonical-actual-supplied-escaped", actual_text, escaped_text),
        ):
            with self.subTest(direction=label):
                fixture = self.correction_fixture()
                history_id, choice = self.submit_and_return(fixture, label, committed=True, reason=canonical_reason)
                before = inspect_state(fixture.store)
                mismatched = deepcopy(choice)
                self.json_object(self.json_object(mismatched["brief_review"])["correction_input"])["reason"] = (
                    supplied_reason
                )
                rejected = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": mismatched},
                )
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"], rejected)
                self.assertEqual("correct-input", rejected["retry"], rejected)
                self.assertFalse(rejected["state_changed"], rejected)
                self.assertEqual(
                    [{"field": "correction_reason", "expected": canonical_reason, "observed": supplied_reason}],
                    rejected["mismatches"],
                )
                observed = rejected["observed"]
                assert isinstance(observed, list)
                observed_by_field = {fact["field"]: fact["value"] for fact in observed if isinstance(fact, dict)}
                self.assertEqual("escaped-versus-actual-line-breaks", observed_by_field["correction_reason_difference"])
                self.assertEqual("pinboard_return_context", observed_by_field["canonical_reason_source_tool"])
                self.assertEqual("historical", observed_by_field["canonical_reason_source_selection"])
                self.assertIn("escape sequences versus actual line breaks", str(rejected["message"]))
                self.assertIn("selection.kind 'historical'", str(rejected["message"]))
                self.assertIn("pinboard_return_context", str(rejected["message"]))
                self.assertEqual(before, inspect_state(fixture.store))

                unrelated = deepcopy(choice)
                self.json_object(self.json_object(unrelated["brief_review"])["correction_input"])["reason"] = (
                    "Completely unrelated reason."
                )
                unrelated_rejected = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": unrelated},
                )
                self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", unrelated_rejected["code"], unrelated_rejected)
                self.assertEqual(
                    [
                        {
                            "field": "correction_reason",
                            "expected": canonical_reason,
                            "observed": "Completely unrelated reason.",
                        }
                    ],
                    unrelated_rejected["mismatches"],
                )
                unrelated_observed = unrelated_rejected["observed"]
                assert isinstance(unrelated_observed, list)
                unrelated_fields = {fact["field"] for fact in unrelated_observed if isinstance(fact, dict)}
                self.assertNotIn("correction_reason_difference", unrelated_fields)
                self.assertNotIn("canonical_reason_source_tool", unrelated_fields)
                self.assertNotIn("escape sequences versus actual line breaks", str(unrelated_rejected["message"]))
                self.assertEqual(before, inspect_state(fixture.store))

                context = fixture.call_advertised_tool(
                    server.CORRECTION_CONTEXT_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "correction_history_id": history_id,
                    },
                )
                self.assertEqual(canonical_reason, context["correction_reason"])
                dispatched = fixture.call_advertised_tool(
                    server.DISPATCH_TOOL,
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                )
                self.assertEqual("ready", dispatched["status"], dispatched)

    def test_rebound_standard_local_checkpoint_dispatches_via_ordinary_and_reviews(self) -> None:  # noqa: PLR0915 - one full rebound local recovery journey
        self.fixed_native_time()
        fixture = self.checkpoint_fixture(local=True)
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        old_base = fixture.brief.base_revision
        original_context = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert original_context is not None
        original_candidate = candidate_snapshots.decode_candidate_snapshot(
            read_artifact_bytes(fixture.work, original_context.reference.selector)
        ).candidate
        reason = "Finish the remaining local edit on the rebased base."
        history_id = self.return_for_correction(fixture, reason, "rebound-local")

        # Move to a new base commit and rebind the same attempt to a replacement local brief.
        subprocess.run(
            ["git", "switch", "-c", "new-local-base", old_base], cwd=fixture.project, check=True, capture_output=True
        )
        (fixture.project / "base_update.txt").write_text("new accepted base\n", encoding="utf-8")
        new_base = self.commit_all(fixture.project, "new local base")
        subprocess.run(["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True)
        subprocess.run(["git", "reset", "--hard", new_base], cwd=fixture.project, check=True, capture_output=True)
        (fixture.project / "tracked.txt").write_text("rebased local work\n", encoding="utf-8")
        self.commit_all(fixture.project, "rebased local candidate")

        replacement = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            base_revision=new_base,
        )
        published = fixture.call_advertised_tool(
            server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(replacement)}
        )
        self.assertEqual("committed", published["status"], published)
        brief_reference = self.json_object(published["reference"])
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement.branch,
                "base_revision": new_base,
                "brief_artifact_ref_id": brief_reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = dataclasses.replace(fixture, brief=replacement, store=SQLiteWorkStore(fixture.work / "state.sqlite3"))

        # The earlier return is preserved as history and marked rebound_since_return.
        item_status = fixture.call_advertised_tool(
            server.ITEM_STATUS_TOOL,
            {"request": {**roots, "operation": "item", "item_id": "work-a"}},
        )
        verdict = self.json_object(item_status["review_verdict"])
        self.assertEqual("returned-for-correction", verdict["kind"])
        self.assertEqual(history_id, verdict["history_id"])
        self.assertTrue(verdict["rebound_since_return"])

        historical = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                **roots,
                "attempt_id": "work-a-1",
                "selection": {"kind": "historical", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", historical["status"], historical)
        recovered = self.json_object(historical["context"])
        self.assertEqual(original_candidate, self.json_object(recovered["starting_snapshot_metadata"])["candidate"])
        self.assertEqual(history_id, self.json_object(recovered["return_receipt"])["history_id"])

        current_rejected = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                **roots,
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", current_rejected["code"], current_rejected)

        # Historical local-correction dispatch is rejected after rebind.
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=replacement.branch,
            starting_revision=new_base,
        )
        local_review = work_brief_models.LocalCorrectionSourceReview(
            "pinboard-local-correction-source-review/v1",
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(replacement)).hexdigest(),
            "independent-local-reviewer",
            work_brief_models.PortableArtifactIdentity(
                "candidate",
                "evidence",
                original_context.reference.key,
                original_context.reference.revision,
                original_context.reference.selector,
                original_context.reference.content_sha256,
                original_context.reference.size_bytes,
            ),
            action_models.ReasonInputPayload(reason),
            "Historical return cannot authorize current correction after rebind.",
        )
        local_correction_choice = self.json_object(
            msgspec.to_builtins(
                {
                    "kind": "local-correction",
                    "receipt": {
                        "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                        "subject_revision": action["subject_revision"],
                    },
                    "checkpoint_id": replacement.checkpoint.checkpoint_id,
                    "environment": environment,
                    "prompt": None,
                    "brief_review": local_review,
                    "review_id": "stale-local-correction",
                    "correction_history_id": history_id,
                },
                enc_hook=test_dispatch.dispatch_environment_enc_hook,
            )
        )
        rejected_local = fixture.call_advertised_tool(
            server.DISPATCH_TOOL, {**roots, "dispatch": local_correction_choice}
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected_local["code"], rejected_local)

        # Replacement readiness is limited to cross-boundary checkpoints and rejects a rebound local checkpoint.
        rebased_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=fixture.project, check=True, capture_output=True, text=True
        ).stdout.strip()
        cross_boundary_contract_review = work_brief_models.WorkBriefReview(
            "pinboard-work-brief-review/v3",
            replacement.attempt_id,
            replacement.checkpoint.checkpoint_id,
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(replacement)).hexdigest(),
            "0" * 64,
            "0" * 64,
            "independent-local-reviewer",
            "complete",
            "ready",
            (
                work_brief_models.ReviewCoverageResult(
                    "architecture",
                    "architecture",
                    work_brief_models.NotApplicableCoverageOwner("Local checkpoint."),
                    "covered",
                    "Placeholder coverage.",
                ),
            ),
        )
        replacement_readiness_review = work_brief_models.CorrectionSourceReview(
            "pinboard-correction-source-review/v1",
            cross_boundary_contract_review,
            local_review.starting_candidate,
            action_models.ReasonInputPayload(reason),
            "Replacement readiness does not apply to local checkpoints.",
        )
        replacement_readiness_choice = self.json_object(
            msgspec.to_builtins(
                {
                    "kind": "replacement-readiness",
                    "receipt": {
                        "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                        "subject_revision": action["subject_revision"],
                    },
                    "checkpoint_id": replacement.checkpoint.checkpoint_id,
                    "brief_review": correction_dispatch_review(replacement_readiness_review),
                    "current_candidate": rebased_head,
                    "review_id": "local-replacement-readiness",
                    "correction_history_id": history_id,
                }
            )
        )
        rejected_readiness = fixture.call_advertised_tool(
            server.DISPATCH_TOOL, {**roots, "dispatch": replacement_readiness_choice}
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected_readiness["code"], rejected_readiness)
        self.assertIn("cross-boundary checkpoint", str(rejected_readiness["message"]))

        # Ordinary dispatch succeeds on the rebound standard local checkpoint.
        ordinary_choice = self.json_object(
            msgspec.to_builtins(
                {
                    "kind": "ordinary",
                    "receipt": {
                        "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                        "subject_revision": action["subject_revision"],
                    },
                    "checkpoint_id": replacement.checkpoint.checkpoint_id,
                    "environment": environment,
                    "prompt": None,
                },
                enc_hook=test_dispatch.dispatch_environment_enc_hook,
            )
        )
        dispatched = fixture.call_advertised_tool(server.DISPATCH_TOOL, {**roots, "dispatch": ordinary_choice})
        self.assertEqual("ready", dispatched["status"], dispatched)
        prompt_ref = self.json_object(dispatched["prompt_reference"])
        prompt_bytes = read_artifact_bytes(fixture.work, str(prompt_ref["selector"]))
        self.assertIn(work_briefs.canonical_work_brief_bytes(replacement), prompt_bytes)

        # The dispatched worker performs the outstanding edit, updates result.md, submits, and releases.
        (fixture.project / "tracked.txt").write_text("rebased local work with outstanding edit\n", encoding="utf-8")
        revised_candidate = self.commit_all(fixture.project, "apply outstanding edit after rebind")
        attempt_root = fixture.work / "attempts" / "work-a-1"
        (attempt_root / "result.md").write_text("Revised result after rebound ordinary dispatch.\n", encoding="utf-8")
        lease = self.native_attempt_acquire(fixture, "rebound-local-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease),
            {"candidate": revised_candidate},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        released = fixture.call_advertised_tool(
            server.ATTEMPT_AUTHORITY_TOOL,
            {
                "request": {
                    "operation": "release",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "lease_id": lease["lease_id"],
                    "generation": lease["generation"],
                }
            },
        )
        self.assertEqual("committed", released["status"], released)

        # Commission a separate review referencing the historical return and record the ready verdict.
        review_job = fixture.call_advertised_tool(
            server.REVIEW_JOB_TOOL,
            {
                **roots,
                "review": {
                    "kind": "correction",
                    "attempt_id": "work-a-1",
                    "candidate_revision": revised_candidate,
                    "correction_history_id": history_id,
                    "runtime": "codex",
                    "background": False,
                },
            },
        )
        self.assertEqual("ready", review_job["status"], review_job)
        reviewer_prompt_ref = self.json_object(review_job["prompt_reference"])
        reviewer_prompt = read_artifact_bytes(fixture.work, str(reviewer_prompt_ref["selector"])).decode("utf-8")
        self.assertIn(f"Correction receipt: history {history_id}", reviewer_prompt)
        self.assertIn(new_base, reviewer_prompt)

        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        attempt = fixture.store.read_attempt_context(AttemptId("work-a-1"))
        assert snapshot is not None and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        recorded = fixture.call_advertised_tool(
            server.REVIEW_JOB_TOOL,
            {
                **roots,
                "review": {
                    "kind": "record-ready",
                    "attempt_id": "work-a-1",
                    "candidate_revision": revised_candidate,
                    "candidate_snapshot_sha256": snapshot.reference.content_sha256,
                    "accepted_brief_sha256": attempt.brief_reference.content_sha256,
                    "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
                    "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
                    "reviewer_prompt_sha256": reviewer_prompt_ref["sha256"],
                    "reviewer_task_id": "independent-rebound-local-reviewer",
                    "verdict": "ready",
                    "acceptance_evidence": "Revised commit on the rebound base satisfies the replacement local brief.",
                },
            },
        )
        self.assertEqual("recorded", recorded["status"], recorded)

        # The earlier return remains preserved as historical evidence after resubmission and review.
        historical_after = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                **roots,
                "attempt_id": "work-a-1",
                "selection": {"kind": "historical", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", historical_after["status"], historical_after)
        self.assertEqual(
            original_candidate,
            self.json_object(self.json_object(historical_after["context"])["starting_snapshot_metadata"])["candidate"],
        )
