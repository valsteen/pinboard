"""Verify exact brief coverage and candidate-specific publication after review returns."""

from copy import deepcopy

import msgspec

from pinboard.adapters.files import root
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import stored_state
from pinboard.domain.identifiers import ArtifactRefId
from pinboard.mcp import server
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture
from tests.correction_source_review_support import CorrectionSourceReviewSupport
from tests.sqlite_support import inspect_state
from tests.support import JsonObject
from tests.test_merge_delta_and_refresh_base import _git
from tests.work_brief_support import ready_review, set_correction_contract_review


class ReturnReviewPublicationTest(CorrectionSourceReviewSupport):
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
