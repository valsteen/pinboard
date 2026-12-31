"""Follow focused dispatch guidance through the advertised MCP tools and live Git."""

import hashlib
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard.adapters import dispatch_operations, dispatch_recovery
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files import root
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.application import action_models, query_models, work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId, HistoryId
from pinboard.mcp import server
from tests import test_dispatch
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject, JsonValue
from tests.work_brief_support import correction_dispatch_review, ready_review


@dataclass(frozen=True, slots=True)
class WorkingTreeCase:
    label: str
    declared: bool
    extra_path: Literal["before", "after", "none"]
    tracked_edit: bool
    expected_leaf: Literal["local-correction", "candidate-correction"]


class DispatchRouteCorrespondenceTest(CheckpointPackageSupport):
    def roots(self, fixture: CheckpointFixture) -> JsonObject:
        return {"project_root": str(fixture.project), "work_root": str(fixture.work)}

    def discovered(self, fixture: CheckpointFixture) -> tuple[JsonObject, str | None]:
        action = self.project_action(fixture, f"dispatch:{fixture.brief.attempt_id}")
        return action, self.advertised_leaf(action["label"])

    @staticmethod
    def advertised_leaf(label: JsonValue) -> str | None:
        match = re.search(r"dispatch\.kind '([^']+)'", str(label))
        return None if match is None else match[1]

    def dispatch_request(self, fixture: CheckpointFixture, action: JsonObject, leaf: str) -> JsonObject:
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=fixture.brief.branch,
            starting_revision=fixture.brief.base_revision,
        )
        return {
            "kind": leaf,
            "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
            "environment": self.json_object(
                msgspec.to_builtins(environment, enc_hook=test_dispatch.dispatch_environment_enc_hook)
            ),
            "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
            "prompt": None,
        }

    def dispatch(self, fixture: CheckpointFixture, choice: JsonObject) -> JsonObject:
        return fixture.call_advertised_tool(server.DISPATCH_TOOL, self.roots(fixture) | {"dispatch": choice})

    def assert_rejects_unchanged(self, fixture: CheckpointFixture, choice: JsonObject, code: str) -> JsonObject:
        before = fixture.store.validated_snapshot()
        result = self.dispatch(fixture, choice)
        self.assertEqual(("rejected", code, "unchanged"), (result["status"], result["code"], result["effect"]), result)
        self.assertEqual(before, fixture.store.validated_snapshot())
        return result

    def return_context(self, fixture: CheckpointFixture, history_id: int, selection: str) -> JsonObject:
        return fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            self.roots(fixture)
            | {
                "attempt_id": fixture.brief.attempt_id,
                "selection": {"kind": selection, "return_history_id": history_id},
            },
        )

    def local_review(self, fixture: CheckpointFixture, history_id: int) -> JsonObject:
        response = self.return_context(fixture, history_id, "historical")
        self.assertEqual("ready", response["status"], response)
        evidence = self.json_object(response["context"])
        return {
            "schema": "pinboard-local-correction-source-review/v1",
            "accepted_brief_sha256": hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest(),
            "reviewer_task_id": "independent-reviewer",
            "starting_candidate": evidence["starting_candidate"],
            "correction_input": {"reason": evidence["correction_reason"]},
            "assessment": "The independently assessed repair preserves the local checkpoint's scope.",
        }

    def current_choice(
        self, fixture: CheckpointFixture, choice: JsonObject, review: JsonObject, history_id: int, leaf: str
    ) -> JsonObject:
        response = self.return_context(fixture, history_id, "current-candidate")
        self.assertEqual("ready", response["status"], response)
        return choice | {
            "kind": leaf,
            "review_id": "current-candidate-review",
            "brief_review": {
                "schema": "pinboard-current-correction-source-review/v1",
                "boundary": "local",
                "source_review": review,
                "current_candidate": self.json_object(response["context"])["current_candidate"],
            },
        }

    def test_initial_dispatch_advertises_the_leaf_for_accepted_review_readiness(self) -> None:
        for local, binding, expected in (
            (True, "missing", "ordinary"),
            (False, "ready", "ordinary"),
            (False, "missing", "reviewed"),
        ):
            with self.subTest(local=local, binding=binding):
                fixture = self.checkpoint_fixture(local=local, submitted=False, review_condition=binding)
                action, leaf = self.discovered(fixture)
                self.assertEqual(expected, leaf, action)
                assert leaf is not None
                choice = self.dispatch_request(fixture, action, leaf)
                if leaf == "reviewed":
                    self.assert_rejects_unchanged(
                        fixture, choice | {"kind": "ordinary"}, "DISPATCH_BRIEF_REVIEW_MISSING"
                    )
                    result = fixture.call_advertised_tool(
                        server.BRIEF_REVIEW_TOOL,
                        {
                            "request": self.roots(fixture)
                            | {
                                "operation": "status",
                                "brief_artifact_ref_id": fixture.store.validated_snapshot()
                                .artifact_references[0]
                                .artifact_ref_id,
                            }
                        },
                    )
                    self.assertEqual("no-needs-correction-evidence", result["status"], result)
                    choice |= {
                        "brief_review": msgspec.json.decode(ready_review(fixture.brief)),
                        "review_id": "initial-brief-review",
                    }
                self.assertEqual("ready", self.dispatch(fixture, choice)["status"])

    def test_working_tree_proof_distinguishes_declared_paths_and_unknown_provenance(self) -> None:
        for case in (
            WorkingTreeCase("tracked snapshot", False, "none", False, "local-correction"),
            WorkingTreeCase("tracked edit", False, "none", True, "candidate-correction"),
            WorkingTreeCase("v2 path present at submission", False, "before", False, "candidate-correction"),
            WorkingTreeCase("v2 path present after submission", False, "after", False, "candidate-correction"),
            WorkingTreeCase("v3 declared path", True, "none", False, "local-correction"),
            WorkingTreeCase("v3 declaration is a subset", True, "before", False, "candidate-correction"),
            WorkingTreeCase("v3 later extra path", True, "after", False, "candidate-correction"),
        ):
            with self.subTest(case=case.label):
                self.exercise_working_tree_case(case)

    def exercise_working_tree_case(self, case: WorkingTreeCase) -> None:
        fixture = self.checkpoint_fixture(local=True, submitted=False)
        declared = fixture.project / "declared.txt"
        extra = fixture.project / "unbound.txt"
        tracked = fixture.project / "tracked.txt"
        history_id = self.return_working_tree_case(fixture, declared if case.declared else None, extra, case.extra_path)
        if case.tracked_edit:
            tracked.write_text("changed candidate bytes\n")
        action, leaf = self.discovered(fixture)
        self.assertEqual(case.expected_leaf, leaf, action)
        review = self.local_review(fixture, history_id)
        exact = self.dispatch_request(fixture, action, "local-correction") | {
            "brief_review": review,
            "review_id": "exact-snapshot-review",
            "correction_history_id": history_id,
        }
        if case.extra_path != "none":
            self.assertIn("cannot establish when", str(action["label"]))
            self.assertEqual("ready", self.dispatch(fixture, exact)["status"])
        if case.tracked_edit:
            rejection = self.assert_rejects_unchanged(fixture, exact, "DISPATCH_BRIEF_REVIEW_STALE")
            self.assertEqual(leaf, self.advertised_leaf(rejection["message"]))
            exact_context = fixture.call_advertised_tool(
                server.CORRECTION_CONTEXT_TOOL,
                self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "correction_history_id": history_id},
            )
            self.assertEqual("rejected", exact_context["status"], exact_context)
            self.assertEqual(leaf, self.advertised_leaf(exact_context["message"]))
        if leaf == "candidate-correction":
            current = self.current_choice(fixture, exact, review, history_id, leaf)
            # Even a path without tracked bytes changes the complete assessed omitted-name tuple.
            (fixture.project / "later.txt").touch()
            stale = self.assert_rejects_unchanged(fixture, current, "DISPATCH_BRIEF_REVIEW_STALE")
            self.assertEqual(leaf, self.advertised_leaf(stale["message"]))
            self.assertEqual(
                ["omitted_untracked_paths"],
                [self.json_object(value)["field"] for value in self.json_array(stale["mismatches"])],
            )
            self.assertEqual(
                "ready", self.dispatch(fixture, self.current_choice(fixture, exact, review, history_id, leaf))["status"]
            )
        else:
            if case.declared:
                declared.unlink()
                self.assertEqual(leaf, self.discovered(fixture)[1])
            self.assertEqual("ready", self.dispatch(fixture, exact)["status"])

    def return_working_tree_case(
        self,
        fixture: CheckpointFixture,
        declared: Path | None,
        extra: Path,
        extra_path: Literal["before", "after", "none"],
    ) -> int:
        if declared is not None:
            declared.write_text("declared omission\n")
        if extra_path == "before":
            extra.write_text("outside snapshot coverage\n")
        observed = fixture.call_advertised_tool(
            server.CANDIDATE_OBSERVE_TOOL, self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id}
        )
        self.assertEqual("observed", observed["status"], observed)
        payload: JsonObject = {"candidate": observed["candidate"]}
        if declared is not None:
            payload |= {
                "schema": "pinboard-candidate-declaration/v1",
                "excluded_untracked_paths": [declared.name],
            }
        lease = self.native_attempt_acquire(fixture, "matrix-worker")
        submit = self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease)
        submitted = self.transition_result(fixture, submit, payload)
        self.assertEqual("committed", submitted["status"], submitted)
        history_id = self.returned_history(fixture)
        if extra_path == "after":
            extra.write_text("outside snapshot coverage\n")
        return history_id

    def test_unbindable_omissions_allow_exact_tracked_correction_and_require_rename_for_assessment(self) -> None:
        for presence in ("before", "after"):
            with self.subTest(presence=presence):
                fixture = self.checkpoint_fixture(local=True, submitted=False)
                extra = fixture.project / "arrangement [draft].txt"
                valid_path = fixture.project / "valid-omission.txt"
                valid_path.touch()
                history_id = self.return_working_tree_case(fixture, None, extra, presence)
                action, leaf = self.discovered(fixture)
                self.assertEqual("local-correction", leaf, action)
                assert leaf is not None
                self.assertIn("cannot establish when", str(action["label"]))
                self.assertIn(extra.name, str(action["label"]))
                self.assertNotIn(valid_path.name, str(action["label"]))
                review = self.local_review(fixture, history_id)
                exact = self.dispatch_request(fixture, action, leaf) | {
                    "brief_review": review,
                    "review_id": "exact-with-unbindable-omission",
                    "correction_history_id": history_id,
                }
                before = fixture.store.validated_snapshot()
                refusal = self.return_context(fixture, history_id, "current-candidate")
                self.assertEqual(
                    ("rejected", "DISPATCH_CHECKOUT_MISMATCH", "unchanged"),
                    (refusal["status"], refusal["code"], refusal["effect"]),
                )
                self.assertEqual(before, fixture.store.validated_snapshot())
                self.assertIn("rename the offending path components", str(refusal["message"]))
                self.assertIn(extra.name, str(refusal["message"]))
                self.assertIn(valid_path.name, str(refusal["observed"]))
                stale_exact = self.assert_rejects_unchanged(
                    fixture,
                    exact | {"brief_review": review | {"accepted_brief_sha256": "f" * 64}},
                    "DISPATCH_BRIEF_REVIEW_STALE",
                )
                facts = {
                    value["field"]: value["value"]
                    for value in (self.json_object(fact) for fact in self.json_array(stale_exact["observed"]))
                }
                self.assertEqual("pinboard_correction_context", facts["binding_source_tool"])
                self.assertNotIn("alternate_binding_source_tool", facts)
                self.assertEqual("ready", self.dispatch(fixture, exact)["status"])
                self.assertEqual("outside snapshot coverage\n", extra.read_text())
                (fixture.project / "tracked.txt").write_text("a tracked correction\n")
                prerequisite, unavailable = self.discovered(fixture)
                self.assertIsNone(unavailable, prerequisite)
                self.assertIn("rename the offending path components", str(prerequisite["label"]))
                drift = self.assert_rejects_unchanged(fixture, exact, "DISPATCH_BRIEF_REVIEW_STALE")
                self.assertIn("restore the exact returned checkout", str(drift["message"]))
                self.assertEqual("local-correction", self.advertised_leaf(drift["message"]))
                renamed = extra.with_name("arrangement-draft.txt")
                extra.rename(renamed)
                next_action, next_leaf = self.discovered(fixture)
                self.assertEqual("candidate-correction", next_leaf, next_action)
                assert next_leaf is not None
                choice = self.dispatch_request(fixture, next_action, next_leaf) | {"correction_history_id": history_id}
                current = self.current_choice(fixture, choice, review, history_id, next_leaf)
                renamed.rename(extra)
                stale = self.assert_rejects_unchanged(fixture, current, "DISPATCH_CHECKOUT_MISMATCH")
                self.assertIn("rename the offending path components", str(stale["message"]))
                extra.rename(renamed)
                self.assertEqual("ready", self.dispatch(fixture, current)["status"])

    def test_stale_review_on_edited_candidate_uses_the_current_binding_source(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        history_id = self.returned_history(fixture)
        (fixture.project / "tracked.txt").write_text("independently assessed edit\n")
        action, leaf = self.discovered(fixture)
        self.assertEqual("candidate-correction", leaf, action)
        review = self.local_review(fixture, history_id)
        choice = self.dispatch_request(fixture, action, "candidate-correction") | {"correction_history_id": history_id}
        stale = self.current_choice(
            fixture, choice, review | {"accepted_brief_sha256": "f" * 64}, history_id, "candidate-correction"
        )
        refused = self.assert_rejects_unchanged(fixture, stale, "DISPATCH_BRIEF_REVIEW_STALE")
        facts = {
            value["field"]: value["value"]
            for value in (self.json_object(fact) for fact in self.json_array(refused["observed"]))
        }
        self.assertEqual("pinboard_return_context", facts["binding_source_tool"])
        self.assertEqual("current-candidate", facts["binding_source_selection"])
        self.assertNotIn("pinboard_correction_context", str(refused["message"]))
        self.assertEqual(leaf, self.advertised_leaf(refused["message"]))
        result = self.dispatch(
            fixture, self.current_choice(fixture, choice, review, history_id, "candidate-correction")
        )
        self.assertEqual("ready", result["status"], result)

    def test_detached_and_wrong_lineage_take_precedence_over_unbindable_paths(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}"),
            {"reason": "Review the original commit again."},
        )
        history_id = returned["history_id"]
        assert isinstance(history_id, int)
        review = self.local_review(fixture, history_id)
        unbindable = fixture.project / "arrangement [draft].txt"
        unbindable.write_text("untracked draft\n")
        for checkout, expected_fields in (
            (("switch", "--detach"), {"checkout_branch"}),
            (("switch", "-c", "different-branch", fixture.brief.base_revision), {"checkout_branch", "checkout_head"}),
        ):
            with self.subTest(checkout=checkout):
                subprocess.run(["git", *checkout], cwd=fixture.project, check=True, capture_output=True)
                action, leaf = self.discovered(fixture)
                self.assertIsNone(leaf, action)
                self.assertIn("expected returned branch and HEAD", str(action["label"]))
                self.assertNotIn("rename the offending path components", str(action["label"]))
                exact_choice = self.dispatch_request(fixture, action, "local-correction") | {
                    "brief_review": review,
                    "review_id": "mismatched-checkout-review",
                    "correction_history_id": history_id,
                }
                exact = self.assert_rejects_unchanged(fixture, exact_choice, "DISPATCH_BRIEF_REVIEW_STALE")
                for rejected in (
                    exact,
                    self.return_context(fixture, history_id, "current-candidate"),
                    fixture.call_advertised_tool(
                        server.CORRECTION_CONTEXT_TOOL,
                        self.roots(fixture)
                        | {"attempt_id": fixture.brief.attempt_id, "correction_history_id": history_id},
                    ),
                ):
                    self.assertEqual(("rejected", "unchanged"), (rejected["status"], rejected["effect"]), rejected)
                    self.assertEqual(
                        expected_fields,
                        {self.json_object(value)["field"] for value in self.json_array(rejected["mismatches"])},
                    )
                    self.assertIn("expected returned branch and HEAD", str(rejected["message"]))
                    self.assertNotIn("restore the exact returned checkout", str(rejected["message"]))
                    self.assertNotIn("rename the offending path components", str(rejected["message"]))
                self.assertEqual("ready", self.return_context(fixture, history_id, "historical")["status"])
                subprocess.run(
                    ["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True
                )
        action, leaf = self.discovered(fixture)
        self.assertIsNone(leaf, action)
        refusal = self.return_context(fixture, history_id, "current-candidate")
        self.assertEqual(
            ("rejected", "DISPATCH_CHECKOUT_MISMATCH", "unchanged"),
            (refusal["status"], refusal["code"], refusal["effect"]),
            refusal,
        )
        for guidance in (action["label"], refusal["message"]):
            self.assertIn("rename the offending path components", str(guidance))
            self.assertIn(unbindable.name, str(guidance))
        unbindable.rename(unbindable.with_name("arrangement-draft.txt"))
        action, leaf = self.discovered(fixture)
        self.assertEqual("candidate-correction", leaf, action)
        assert leaf is not None
        choice = self.dispatch_request(fixture, action, leaf) | {"correction_history_id": history_id}
        result = self.dispatch(fixture, self.current_choice(fixture, choice, review, history_id, leaf))
        self.assertEqual("ready", result["status"], result)

    def returned_history(self, fixture: CheckpointFixture) -> int:
        result = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}"),
            {"reason": "Reassess the exact checkout."},
        )
        self.assertEqual("committed", result["status"], result)
        history_id = result["history_id"]
        assert isinstance(history_id, int)
        return history_id

    def cross_boundary_review(
        self, brief: work_brief_models.WorkBrief, historical: JsonObject
    ) -> work_brief_models.CorrectionSourceReview:
        identity = msgspec.convert(
            historical["starting_candidate"], type=work_brief_models.PortableArtifactIdentity, strict=True
        )
        reason = historical["correction_reason"]
        assert isinstance(reason, str)
        return work_brief_models.CorrectionSourceReview(
            "pinboard-correction-source-review/v1",
            msgspec.json.decode(ready_review(brief), type=work_brief_models.WorkBriefReview),
            identity,
            action_models.ReasonInputPayload(reason),
            "The reviewed source pins and concrete correction match the selected checkout.",
        )

    def test_exact_cross_boundary_tracked_snapshot_advertises_full_correction_when_assessment_cannot_bind(self) -> None:
        fixture = self.checkpoint_fixture(submitted=False)
        extra = fixture.project / "arrangement [draft].txt"
        history_id = self.return_working_tree_case(fixture, None, extra, "before")
        action, leaf = self.discovered(fixture)
        self.assertEqual("correction", leaf, action)
        assert leaf is not None
        response = fixture.call_advertised_tool(
            server.CORRECTION_CONTEXT_TOOL,
            self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "correction_history_id": history_id},
        )
        self.assertEqual("ready", response["status"], response)
        review = self.cross_boundary_review(fixture.brief, response)
        choice = self.dispatch_request(fixture, action, leaf) | {
            "review_id": "unbound-full-source-review",
            "correction_history_id": history_id,
            "brief_review": correction_dispatch_review(review),
        }
        result = self.dispatch(fixture, choice)
        self.assertEqual("ready", result["status"], result)
        self.assertEqual("outside snapshot coverage\n", extra.read_text())

    def test_exact_cross_boundary_checkout_can_use_discovered_assessment_and_qualified_reuse(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        history_id = self.returned_history(fixture)
        action, leaf = self.discovered(fixture)
        self.assertEqual("candidate-correction", leaf, action)
        assert leaf is not None
        response = self.return_context(fixture, history_id, "current-candidate")
        self.assertEqual("ready", response["status"], response)
        current = self.json_object(response["context"])
        context = self.json_object(current["review_context"])
        self.assertTrue(context["reuse_eligible"], context)
        review = self.cross_boundary_review(fixture.brief, context)
        choice = self.dispatch_request(fixture, action, leaf) | {
            "review_id": "candidate-review",
            "correction_history_id": history_id,
            "brief_review": {
                "schema": "pinboard-dispatch-current-correction-source-review/v1",
                "boundary": "cross-boundary",
                "source_review": correction_dispatch_review(review),
                "current_candidate": current["current_candidate"],
            },
        }
        result = self.dispatch(fixture, choice)
        self.assertEqual("ready", result["status"], result)

        reused = choice | {
            "kind": "reuse-correction",
            "review_id": "reuse-review",
            "brief_review": {
                "schema": "pinboard-correction-source-review/v2",
                "accepted_brief_sha256": context["effective_brief_sha256"],
                "reviewer_task_id": "independent-reuse-reviewer",
                "starting_candidate": context["starting_candidate"],
                "correction_input": {"reason": context["correction_reason"]},
                "assessment": "The original source coverage applies to the exact returned checkout.",
            },
        }
        result = self.dispatch(fixture, reused)
        self.assertEqual("ready", result["status"], result)
        (fixture.project / "tracked.txt").write_text("track a correction after the return\n")
        rejection = self.assert_rejects_unchanged(fixture, reused, "DISPATCH_BRIEF_REVIEW_STALE")
        self.assertEqual("candidate-correction", self.advertised_leaf(rejection["message"]))

    def rebind_return(self, fixture: CheckpointFixture, base_revision: str) -> CheckpointFixture:
        brief = msgspec.structs.replace(
            fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1, base_revision=base_revision
        )
        published = fixture.call_advertised_tool(
            server.BRIEF_PUBLISH_TOOL, self.roots(fixture) | {"brief": msgspec.to_builtins(brief)}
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

    def test_historical_local_return_advertises_ordinary_after_rebind(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        history_id = self.returned_history(fixture)
        fixture = self.rebind_return(fixture, fixture.candidate_revision)
        action, leaf = self.discovered(fixture)
        self.assertEqual("ordinary", leaf, action)
        stale = self.return_context(fixture, history_id, "current-candidate")
        self.assertEqual(("rejected", "unchanged"), (stale["status"], stale["effect"]), stale)
        self.assertEqual(leaf, self.advertised_leaf(stale["message"]))
        result = self.dispatch(fixture, self.dispatch_request(fixture, action, "ordinary"))
        self.assertEqual("ready", result["status"], result)

    def test_rebound_dirty_isolated_checkout_advertises_commit_preparation_before_replacement(self) -> None:
        fixture = self.checkpoint_fixture(
            candidate_form="current-head", checkout_selection=work_models.CheckoutSelection.ISOLATED
        )
        history_id = self.returned_history(fixture)
        fixture = self.rebind_return(fixture, fixture.candidate_revision)
        historical = self.return_context(fixture, history_id, "historical")
        self.assertEqual("ready", historical["status"], historical)
        review = self.cross_boundary_review(fixture.brief, self.json_object(historical["context"]))
        (fixture.project / "tracked.txt").write_text("uncommitted follow-up\n")

        action, leaf = self.discovered(fixture)
        self.assertIsNone(leaf, action)
        self.assertIn("Commit the tracked changes", str(action["label"]))
        choice: JsonObject = {
            "kind": "replacement-readiness",
            "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
            "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
            "brief_review": correction_dispatch_review(review),
            "review_id": "replacement-review",
            "correction_history_id": history_id,
            "current_candidate": fixture.candidate_revision,
        }
        refused = self.assert_rejects_unchanged(fixture, choice, "DISPATCH_BRIEF_REVIEW_STALE")
        self.assertIn("Commit the tracked changes", str(refused["message"]))
        self.assertIsNone(self.advertised_leaf(refused["message"]))

        committed = self.commit_all(fixture.project, "Commit independently assessed follow-up")
        primary = replace(fixture, project=fixture.work.parent)
        wrong_checkout, wrong_leaf = self.discovered(primary)
        self.assertIsNone(wrong_leaf, wrong_checkout)
        self.assertIn("Select the isolated worktree", str(wrong_checkout["label"]))
        refused = self.assert_rejects_unchanged(
            primary, choice | {"current_candidate": committed}, "DISPATCH_BRIEF_INVALID"
        )
        self.assertIn("Select the isolated worktree", str(refused["message"]))
        action, leaf = self.discovered(fixture)
        self.assertEqual("replacement-readiness", leaf, action)
        choice |= {
            "kind": leaf,
            "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
            "current_candidate": committed,
        }
        result = self.dispatch(fixture, choice)
        self.assertEqual("replacement-ready", result["status"], result)

    def test_older_commit_snapshot_can_use_current_assessment_without_exact_comparison(self) -> None:
        _, base = self._checkpoint_template()
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", accepted_base=base[:12])
        history_id = self.returned_history(fixture)
        action, leaf = self.discovered(fixture)
        self.assertEqual("candidate-correction", leaf, action)
        self.assertIn("no immutable comparison commit", str(action["label"]))
        review = self.local_review(fixture, history_id)
        exact = self.dispatch_request(fixture, action, "local-correction") | {
            "brief_review": review,
            "review_id": "unproven-exact-commit",
            "correction_history_id": history_id,
        }
        refused = self.assert_rejects_unchanged(fixture, exact, "DISPATCH_BRIEF_REVIEW_STALE")
        self.assertEqual(leaf, self.advertised_leaf(refused["message"]))
        self.assertEqual(
            ["snapshot_preimage"],
            [self.json_object(value)["field"] for value in self.json_array(refused["mismatches"])],
        )
        result = self.dispatch(fixture, self.current_choice(fixture, exact, review, history_id, "candidate-correction"))
        self.assertEqual("ready", result["status"], result)

    def test_snapshot_lineage_takes_precedence_over_checkout_drift(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        history_id = self.returned_history(fixture)
        attempt = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        # Supply a newer brief to the adapter with a real, independently verified prior snapshot.
        changed_brief = msgspec.structs.replace(fixture.brief, base_revision=fixture.candidate_revision)
        subprocess.run(
            ["git", "switch", "-c", "different-branch", fixture.brief.base_revision],
            cwd=fixture.project,
            check=True,
            capture_output=True,
        )
        blocked = dispatch_operations.observe_dispatch_route(
            fixture.store,
            ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work)),
            fixture.project,
            attempt,
            changed_brief,
            dispatch_recovery.CurrentReturn(HistoryId(history_id)),
        )
        assert isinstance(blocked, dispatch_recovery.DispatchPrerequisite)
        self.assertEqual(
            {"snapshot_base", "checkout_branch", "checkout_head"}, {value.field for value in blocked.mismatches}
        )
        self.assertIn("action_id.kind 'rebind-attempt'", blocked.guidance)
        self.assertIsNone(self.advertised_leaf(blocked.guidance))
        subprocess.run(["git", "switch", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True)
        fixture = self.rebind_return(fixture, changed_brief.base_revision)
        action, leaf = self.discovered(fixture)
        self.assertEqual("ordinary", leaf, action)
        result = self.dispatch(fixture, self.dispatch_request(fixture, action, "ordinary"))
        self.assertEqual("ready", result["status"], result)

    def test_portfolio_dispatch_action_does_not_observe_the_checkout(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        self.returned_history(fixture)
        with patch.object(
            root, "observe_candidate_checkout_identity", wraps=root.observe_candidate_checkout_identity
        ) as observe:
            portfolio = self.actions_result(fixture, {"role": "project"})
            self.assertEqual("ok", portfolio["status"], portfolio)
            observe.assert_not_called()
            self.assertEqual("local-correction", self.discovered(fixture)[1])
            observe.assert_called_once_with(fixture.project)

    def test_focused_dispatch_and_candidate_observations_batch_git_subprocesses(self) -> None:
        wt_fixture = self.checkpoint_fixture(local=True, candidate_form="working-tree")
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git_calls:
            observed = wt_fixture.call_advertised_tool(
                server.CANDIDATE_OBSERVE_TOOL, self.roots(wt_fixture) | {"attempt_id": wt_fixture.brief.attempt_id}
            )
        self.assertEqual("observed", observed["status"], observed)
        observe_commands = [call.args[0][1:3] for call in git_calls.call_args_list]
        self.assertEqual(
            [
                ["rev-parse", "--path-format=absolute"],
                ["--no-optional-locks", "rev-parse"],
                ["-c", "diff.autoRefreshIndex=false"],
                ["ls-files", "--others"],
            ],
            observe_commands,
        )
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as wt_mismatch_calls:
            branch, head, matched = root.observe_checkout_candidate_match(
                wt_fixture.project,
                expected_branch=wt_fixture.brief.branch,
                candidate=wt_fixture.candidate_revision,
                preimage_revision=wt_fixture.brief.base_revision,
                diff=b"tracked\n",
                excluded_untracked_paths=(),
            )
        self.assertEqual((wt_fixture.brief.branch, wt_fixture.brief.base_revision, False), (branch, head, matched))
        self.assertEqual(2, wt_mismatch_calls.call_count)

        history_id = self.returned_history(wt_fixture)
        returned_evidence = dispatch_operations.read_returned_evidence(
            wt_fixture.store,
            ArtifactRepository(resolve_durable_roots(wt_fixture.project, wt_fixture.work)),
            AttemptId(wt_fixture.brief.attempt_id),
            HistoryId(history_id),
        )
        assert not isinstance(returned_evidence, dispatch_operations.CorrectionReadFailure)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as wt_match_calls:
            branch, head, matched = root.observe_checkout_candidate_match(
                wt_fixture.project,
                expected_branch=wt_fixture.brief.branch,
                candidate=wt_fixture.candidate_revision,
                preimage_revision=wt_fixture.brief.base_revision,
                diff=returned_evidence.snapshot.diff,
                excluded_untracked_paths=(),
            )
        self.assertEqual((wt_fixture.brief.branch, wt_fixture.brief.base_revision, True), (branch, head, matched))
        self.assertEqual(3, wt_match_calls.call_count)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as returned_calls:
            returned_state = dispatch_recovery.observe_returned_checkout(
                wt_fixture.project, wt_fixture.brief, returned_evidence.snapshot
            )
        self.assertIsInstance(returned_state, dispatch_recovery.ExactReturnedCheckout)
        self.assertEqual(3, returned_calls.call_count)

        rebound_fixture = self.rebind_return(wt_fixture, wt_fixture.brief.base_revision)
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as dispatch_calls:
            _action, leaf = self.discovered(rebound_fixture)
        self.assertEqual("ordinary", leaf)
        self.assertEqual(3, dispatch_calls.call_count)

        subprocess.run(
            ["git", "switch", "-c", "wrong-branch"],
            cwd=rebound_fixture.project,
            check=True,
            capture_output=True,
        )
        with patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as mismatch_calls:
            rejected = rebound_fixture.call_advertised_tool(
                server.CANDIDATE_OBSERVE_TOOL,
                self.roots(rebound_fixture) | {"attempt_id": rebound_fixture.brief.attempt_id},
            )
        self.assertEqual("CANDIDATE_BRANCH_MISMATCH", rejected["code"], rejected)
        self.assertEqual(2, mismatch_calls.call_count)
