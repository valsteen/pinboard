"""Exercise base-sync review scope through native actions, dispatch and v23 readback."""

import hashlib
from copy import deepcopy
from dataclasses import replace
from importlib import import_module
from typing import Protocol, runtime_checkable

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.dispatch_recovery import initial_review_scope
from pinboard.application import action_models, brief_review_lineage, query_models, work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId
from pinboard.mcp import contract_schemas, contracts, server
from tests import test_base_sync, test_dispatch
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import inspect_state
from tests.support import JsonObject
from tests.test_merge_delta_and_refresh_base import (
    _advance_target_and_merge,
    _project_transition,
    _publish_brief,
    _rebind_brief,
    _record_commissioned_ready,
    _run_refresh_base,
    _select_project_action,
    _submit_candidate,
)
from tests.test_small_item_route import small_work_a_brief
from tests.work_brief_support import correction_dispatch_review, needs_correction_review, ready_review

STABLE_SOURCE = b"An unchanged authority.\n"
SECOND_CHANGE = "# Architecture\n\n## Contract\n\nThe typed contract has a second change.\n"
SECOND_SECTION = b"## Contract\n\nThe typed contract has a second change.\n"


def _mixed_brief(brief: work_brief_models.WorkBrief) -> work_brief_models.WorkBrief:
    assert isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    (first,) = brief.checkpoint.coverage
    return replace_struct(
        brief,
        checkpoint=replace_struct(
            brief.checkpoint,
            reviewed_authorities=(
                *brief.checkpoint.reviewed_authorities,
                work_brief_models.ReviewedAuthority(
                    "stable-source", "stable.txt", hashlib.sha256(STABLE_SOURCE).hexdigest(), ("contract",)
                ),
            ),
            coverage=(first, replace_struct(first, authority_id="stable-source")),
        ),
    )


class DeltaBriefReviewTest(CheckpointPackageSupport):
    @staticmethod
    def roots(fixture: CheckpointFixture) -> JsonObject:
        return {"project_root": str(fixture.project), "work_root": str(fixture.work)}

    def status(self, fixture: CheckpointFixture) -> JsonObject:
        attempt = test_base_sync._attempt(fixture)
        return fixture.call_advertised_tool(
            server.BRIEF_REVIEW_TOOL,
            {
                "request": self.roots(fixture)
                | {"operation": "status", "brief_artifact_ref_id": int(attempt.brief_artifact_ref_id)}
            },
        )

    def scope(self, fixture: CheckpointFixture, expected_kind: str) -> JsonObject:
        result = self.status(fixture)
        self.assertEqual("pinboard-mcp-brief-review-result/v3", result["schema"], result)
        scope = self.json_object(result["review_scope"])
        self.assertEqual(expected_kind, scope["kind"], result)
        self.assertNotIn("dispatch_kind", scope)
        return scope

    def dispatch(self, fixture: CheckpointFixture, leaf: JsonObject) -> JsonObject:
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        environment = replace_struct(
            test_dispatch.DispatchTest().environment(fixture.project),
            starting_revision=fixture.brief.base_revision,
            branch=fixture.brief.branch,
        )
        return fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            self.roots(fixture)
            | {
                "dispatch": {
                    "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                    "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                    "environment": msgspec.to_builtins(
                        environment, enc_hook=test_dispatch.dispatch_environment_enc_hook
                    ),
                    "prompt": None,
                }
                | leaf
            },
        )

    def assert_route(self, fixture: CheckpointFixture, kind: str) -> None:
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        self.assertIn(f"dispatch.kind '{kind}'", str(action["label"]), action)
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "reconciliation": None},
        )
        self.assertIn(f"dispatch.kind '{kind}'", msgspec.json.encode(inspected).decode(), inspected)

    def advanced(
        self, fixture: CheckpointFixture, content: str, section: bytes, revision: int
    ) -> tuple[CheckpointFixture, str]:
        new_base, candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="architecture.md",
            target_content=content,
        )
        brief = test_base_sync._new_base_brief(fixture.brief, new_base, revision)
        checkpoint = brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        changed, *other = checkpoint.reviewed_authorities
        brief = replace_struct(
            brief,
            checkpoint=replace_struct(
                checkpoint,
                reviewed_authorities=(
                    replace_struct(changed, reviewed_sha256=hashlib.sha256(section).hexdigest()),
                    *other,
                ),
            ),
        )
        rebound = _rebind_brief(fixture, brief)
        self.assertEqual("committed", rebound["status"], rebound)
        return replace(fixture, brief=brief, store=test_base_sync._reopened(fixture)), candidate

    def fixture_with_pending_delta(self) -> tuple[CheckpointFixture, str]:
        fixture = self.checkpoint_fixture(
            candidate_form="current-head",
            checkout_selection=work_models.CheckoutSelection.ISOLATED,
            configure_brief=_mixed_brief,
            base_files=(("stable.txt", STABLE_SOURCE.decode()),),
        )
        _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        return self.advanced(fixture, test_base_sync.DRIFTED_AUTHORITY, test_base_sync.DRIFTED_SECTION, 2)

    def delta(self, fixture: CheckpointFixture, reviewer: str) -> work_brief_models.WorkBriefDeltaReview:
        status = self.status(fixture)
        scope = self.json_object(status["review_scope"])
        self.assertEqual("delta", scope["kind"], status)
        self.assertIn("brief_review_path and raw brief_review_sha256", str(scope["input_guidance"]))
        self.assertEqual(["stable-source"], scope["carried_authority_ids"])
        changed = tuple(
            self.json_object(value)["authority_id"] for value in self.json_array(scope["changed_authorities"])
        )
        self.assertEqual(("architecture",), changed)
        complete = msgspec.json.decode(
            ready_review(fixture.brief, reviewer=reviewer), type=work_brief_models.WorkBriefReview
        )
        return msgspec.convert(
            {
                "schema": scope["review_schema"],
                "attempt_id": complete.attempt_id,
                "checkpoint_id": complete.checkpoint_id,
                "accepted_brief_sha256": status["accepted_brief_sha256"],
                "checkpoint_sha256": status["checkpoint_sha256"],
                "reviewed_authority_set_sha256": status["reviewed_authority_set_sha256"],
                "prior_brief": scope["prior_brief"],
                "prior_review": scope["prior_review"],
                "carried_authority_ids": scope["carried_authority_ids"],
                "reviewer_task_id": reviewer,
                "status": "complete",
                "verdict": "ready",
                "coverage": msgspec.to_builtins(
                    tuple(value for value in complete.coverage if value.authority_id in changed)
                ),
            },
            type=work_brief_models.WorkBriefDeltaReview,
        )

    def dispatch_delta(self, fixture: CheckpointFixture, review: work_brief_models.WorkBriefDeltaReview) -> JsonObject:
        return self.dispatch_delta_bytes(fixture, work_briefs.canonical_work_brief_review_bytes(review))

    def dispatch_delta_bytes(self, fixture: CheckpointFixture, raw: bytes) -> JsonObject:
        return self.dispatch(fixture, self.review_file_choice(fixture, raw, "delta-brief-review"))

    @staticmethod
    def review_file_choice(fixture: CheckpointFixture, raw: bytes, review_id: str) -> JsonObject:
        path = fixture.work / "selected-brief-review.json"
        path.write_bytes(raw)
        return {
            "kind": "reviewed-file",
            "brief_review_path": str(path),
            "brief_review_sha256": hashlib.sha256(raw).hexdigest(),
            "review_id": review_id,
        }

    def verify_board(self, fixture: CheckpointFixture) -> JsonObject:
        reopened = test_base_sync._reopened(fixture)
        self.assertEqual(fixture.brief.base_revision, test_base_sync._attempt(fixture).base_revision)
        self.assertEqual(23, inspect_state(reopened).lifecycle.project.schema_version)
        code, output, error = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(0, code, f"{output}\n{error}")
        exported = self.run_json_cli(*fixture.common, "export")
        self.assertEqual("pinboard-project-export/v13", exported["schema"])
        return exported

    def return_context(self, fixture: CheckpointFixture, history_id: int, selection: str) -> JsonObject:
        response = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            self.roots(fixture)
            | {
                "attempt_id": fixture.brief.attempt_id,
                "selection": {"kind": selection, "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", response["status"], response)
        return self.json_object(response["context"])

    def correction_review(self, fixture: CheckpointFixture, context: JsonObject) -> JsonObject:
        reason = context["correction_reason"]
        assert isinstance(reason, str)
        return correction_dispatch_review(
            work_brief_models.CorrectionSourceReview(
                "pinboard-correction-source-review/v1",
                msgspec.json.decode(ready_review(fixture.brief), type=work_brief_models.WorkBriefReview),
                msgspec.convert(context["starting_candidate"], type=work_brief_models.PortableArtifactIdentity),
                action_models.ReasonInputPayload(reason),
                "Independently checked the returned and current candidates against the reviewed authority pins.",
            )
        )

    def return_candidate(self, fixture: CheckpointFixture, candidate: str) -> int:
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        returned = _project_transition(
            fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": "Independently reassess the repair."}
        )
        self.assertEqual("committed", returned["status"], returned)
        history_id = returned["history_id"]
        assert isinstance(history_id, int)
        return history_id

    def test_return_status_keeps_review_evidence_while_actions_select_both_return_routes(self) -> None:
        fixture, candidate = self.fixture_with_pending_delta()
        delta = self.delta(fixture, "delta-reviewer")
        reviewed = self.review_file_choice(
            fixture, work_briefs.canonical_work_brief_review_bytes(delta), "delta-review"
        )
        initial = self.dispatch(fixture, reviewed)
        self.assertEqual("ready", initial["status"], initial)
        retry = self.dispatch(fixture, reviewed)
        self.assertEqual("ready", retry["status"], retry)
        self.assertEqual("unchanged", retry["effect"], retry)
        bound = self.scope(fixture, "bound")
        history_id = self.return_candidate(fixture, candidate)
        self.assertEqual(bound, self.scope(fixture, "bound"))
        current_action = self.action_label(fixture, "candidate-correction")
        self.assertIn("current-candidate", current_action)
        self.assert_return_refuses_initial_dispatch(fixture, (reviewed,), "candidate-correction")
        current = self.return_context(fixture, history_id, "current-candidate")
        current_review = self.correction_review(fixture, self.json_object(current["review_context"]))
        launched = self.dispatch(
            fixture,
            {
                "kind": "candidate-correction",
                "review_id": "current-candidate-review",
                "correction_history_id": history_id,
                "brief_review": {
                    "schema": "pinboard-dispatch-current-correction-source-review/v1",
                    "boundary": "cross-boundary",
                    "source_review": current_review,
                    "current_candidate": current["current_candidate"],
                },
            },
        )
        self.assertEqual("ready", launched["status"], launched)

        replacement = replace_struct(
            fixture.brief, artifact_revision=3, scope=(*fixture.brief.scope, "Refine the brief.")
        )
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=replacement)
        self.assertEqual("pinboard-work-brief-review/v3", self.scope(fixture, "full")["review_schema"])
        self.assertIn("historical", self.action_label(fixture, "replacement-readiness"))
        self.assert_return_refuses_initial_dispatch(fixture, (reviewed,), "replacement-readiness")
        historical = self.return_context(fixture, history_id, "historical")
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        observed = fixture.call_advertised_tool(
            "pinboard_candidate_observe", self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id}
        )
        submission = self.json_object(observed["submission"])
        self.assertEqual("submit-head-commit", submission["next_step"], observed)
        self.assertEqual(candidate, submission["head_revision"], observed)
        ready = fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            self.roots(fixture)
            | {
                "dispatch": {
                    "kind": "replacement-readiness",
                    "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                    "checkpoint_id": replacement.checkpoint.checkpoint_id,
                    "brief_review": self.correction_review(fixture, historical),
                    "review_id": "replacement-review",
                    "correction_history_id": history_id,
                    "current_candidate": submission["head_revision"],
                },
            },
        )
        self.assertEqual("replacement-ready", ready["status"], ready)
        self.verify_board(fixture)

    def test_bound_reviews_cannot_launch_after_current_or_same_brief_historical_returns(self) -> None:
        for schema in ("v3", "v4"):
            with self.subTest(schema=schema):
                reviewed: JsonObject
                if schema == "v3":
                    fixture = self.checkpoint_fixture(
                        submitted=False,
                        candidate_form="current-head",
                        checkout_selection=work_models.CheckoutSelection.ISOLATED,
                        review_condition="missing",
                    )
                    candidate = fixture.candidate_revision
                    raw = ready_review(fixture.brief, reviewer="full-reviewer")
                    reviewed = {
                        "kind": "reviewed",
                        "brief_review": msgspec.json.decode(raw),
                        "review_id": "initial-review",
                    }
                    supplied = (reviewed, self.review_file_choice(fixture, raw, "initial-review"))
                else:
                    fixture, candidate = self.fixture_with_pending_delta()
                    delta = self.delta(fixture, "delta-reviewer")
                    raw = work_briefs.canonical_work_brief_review_bytes(delta)
                    reviewed = self.review_file_choice(fixture, raw, "initial-review")
                    supplied = (reviewed,)

                initial = self.dispatch(fixture, reviewed)
                self.assertEqual("ready", initial["status"], initial)
                ordinary: JsonObject = {"kind": "ordinary"}
                for retry_choice in (*supplied, ordinary):
                    retry = self.dispatch(fixture, retry_choice)
                    self.assertEqual(("ready", "unchanged"), (retry["status"], retry["effect"]), retry)
                bound = self.scope(fixture, "bound")
                self.assertEqual(f"pinboard-work-brief-review/{schema}", bound["review_schema"])

                history_id = self.return_candidate(fixture, candidate)
                self.action_label(fixture, "candidate-correction")
                self.assert_return_refuses_initial_dispatch(fixture, supplied, "candidate-correction")
                context = self.return_context(fixture, history_id, "current-candidate")
                review = self.json_object(context["review_context"])
                self.assertTrue(review["reuse_eligible"], review)
                correction = self.dispatch(
                    fixture,
                    {
                        "kind": "reuse-correction",
                        "review_id": "qualified-reuse",
                        "correction_history_id": history_id,
                        "brief_review": {
                            "schema": "pinboard-correction-source-review/v2",
                            "accepted_brief_sha256": review["effective_brief_sha256"],
                            "reviewer_task_id": "independent-correction-reviewer",
                            "starting_candidate": review["starting_candidate"],
                            "correction_input": {"reason": review["correction_reason"]},
                            "assessment": "The original source coverage applies to the exact returned checkout.",
                        },
                    },
                )
                self.assertEqual("ready", correction["status"], correction)

                brief_ref_id = test_base_sync._attempt(fixture).brief_artifact_ref_id
                rebound = _project_transition(
                    fixture,
                    "rebind-attempt",
                    fixture.brief.attempt_id,
                    {
                        "branch": fixture.brief.branch,
                        "base_revision": fixture.brief.base_revision,
                        "brief_artifact_ref_id": int(brief_ref_id),
                    },
                )
                self.assertEqual("committed", rebound["status"], rebound)
                self.assertEqual(brief_ref_id, test_base_sync._attempt(fixture).brief_artifact_ref_id)
                self.assertEqual(bound, self.scope(fixture, "bound"))
                self.action_label(fixture, "replacement-readiness")
                self.assert_return_refuses_initial_dispatch(fixture, supplied, "replacement-readiness")
                self.assert_replacement_reuses_incumbent(fixture, history_id, candidate, brief_ref_id)

    def assert_replacement_reuses_incumbent(
        self, fixture: CheckpointFixture, history_id: int, candidate: str, brief_ref_id: ArtifactRefId
    ) -> None:
        incumbent = fixture.store.read_brief_review_binding(brief_ref_id)
        assert incumbent is not None
        before = inspect_state(fixture.store)
        historical = self.return_context(fixture, history_id, "historical")
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        request: JsonObject = self.roots(fixture) | {
            "dispatch": {
                "kind": "replacement-readiness",
                "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "brief_review": self.correction_review(fixture, historical),
                "review_id": "same-brief-replacement-review",
                "correction_history_id": history_id,
                "current_candidate": candidate,
            }
        }
        ready = fixture.call_advertised_tool(server.DISPATCH_TOOL, request)
        self.assertEqual(("replacement-ready", "committed"), (ready["status"], ready["effect"]), ready)
        reference = self.json_object(ready["ready_review_reference"])
        reopened = test_base_sync._reopened(fixture)
        review = reopened.read_artifact_reference_by_id(incumbent.review_artifact_ref_id)
        assert review is not None
        self.assertEqual(review.selector, reference["selector"])
        self.assertEqual(incumbent, reopened.read_brief_review_binding(brief_ref_id))
        self.assertEqual(len(before.artifact_references) + 1, len(inspect_state(reopened).artifact_references))
        retry = fixture.call_advertised_tool(server.DISPATCH_TOOL, request)
        self.assertEqual(("replacement-ready", "unchanged"), (retry["status"], retry["effect"]), retry)
        self.assertEqual(ready["proof_reference"], retry["proof_reference"])
        self.verify_board(fixture)

    def assert_return_refuses_initial_dispatch(
        self, fixture: CheckpointFixture, supplied: tuple[JsonObject, ...], leaf: str
    ) -> None:
        before = inspect_state(fixture.store)
        inputs = fixture.work / "views" / "artifact-inputs"
        # A cold projection makes premature materialization observable even for a bound brief.
        brief_sha256 = hashlib.sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest()
        (inputs / f"{brief_sha256}.json").unlink(missing_ok=True)
        before_inputs = {path.name: path.read_bytes() for path in inputs.iterdir()}
        ordinary: JsonObject = {"kind": "ordinary"}
        for choice in (ordinary, *supplied):
            with self.subTest(dispatch_kind=choice["kind"], route=leaf):
                replay = self.dispatch(fixture, choice)
                self.assertEqual("rejected", replay["status"], replay)
                self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", replay["code"], replay)
                self.assertEqual("unchanged", replay["effect"], replay)
                self.assertEqual([], replay["changed_surfaces"], replay)
                self.assertNotIn("native_launch", replay)
                self.assertIn(f"dispatch.kind '{leaf}'", str(replay["message"]), replay)
                self.assertEqual(before, inspect_state(fixture.store))
                self.assertEqual(before_inputs, {path.name: path.read_bytes() for path in inputs.iterdir()})

    def action_label(self, fixture: CheckpointFixture, leaf: str) -> str:
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        label = str(action["label"])
        self.assertIn(f"dispatch.kind '{leaf}'", label, action)
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "reconciliation": None},
        )
        self.assertIn("pinboard_actions", msgspec.json.encode(inspected).decode(), inspected)
        return label

    def test_ready_delta_dispatch_waits_for_exact_scope_then_reuses_the_binding(self) -> None:
        fixture, _ = self.fixture_with_pending_delta()
        self.assert_route(fixture, "reviewed-file")
        attempt = test_base_sync._attempt(fixture)
        snapshot = inspect_state(fixture.store)
        receipt = snapshot.transition_receipts[-1]
        self.assertEqual("pinboard-rebind-attempt/v1", receipt.input_schema)
        witness = next(ref for ref in snapshot.artifact_references if ref.artifact_ref_id == receipt.artifact_ref_id)
        self.assertEqual(brief_review_lineage.evidence_key(attempt.brief_artifact_ref_id), witness.key)
        self.assertIsNone(attempt.candidate_revision)
        self.verify_board(fixture)

        review = self.delta(fixture, "first-delta-reviewer")
        full_missing = self.dispatch(fixture, {"kind": "ordinary"})
        self.assertEqual("DISPATCH_BRIEF_REVIEW_MISSING", full_missing["code"], full_missing)
        self.assertIn("reviewed-file", str(full_missing["message"]))
        self._reject_invalid_scope(fixture, review)

        result = self.dispatch_delta(fixture, review)
        self.assertEqual("ready", result["status"], result)
        bound = self.scope(fixture, "bound")
        self.assertEqual("pinboard-work-brief-review/v4", bound["review_schema"])
        self.assert_route(fixture, "ordinary")
        ordinary = self.dispatch(fixture, {"kind": "ordinary"})
        self.assertEqual("ready", ordinary["status"], ordinary)
        self.assertEqual(bound, self.scope(fixture, "bound"))
        self.verify_board(fixture)

    def _reject_invalid_scope(self, fixture: CheckpointFixture, review: work_brief_models.WorkBriefDeltaReview) -> None:
        snapshots = inspect_state(fixture.store)
        for changed in (
            replace_struct(review, prior_review=replace_struct(review.prior_review, sha256="0" * 64)),
            replace_struct(review, prior_brief=review.prior_review),
            replace_struct(review, attempt_id="work-b-1"),
            replace_struct(review, reviewer_task_id=fixture.brief.owner_task_id),
            replace_struct(review, carried_authority_ids=("architecture",)),
            replace_struct(review, coverage=(replace_struct(review.coverage[0], authority_id="stable-source"),)),
        ):
            with self.subTest(review=changed):
                rejected = self.dispatch_delta(fixture, changed)
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual("unchanged", rejected["effect"], rejected)
                self.assertEqual(snapshots, inspect_state(fixture.store))
        malformed = self.json_object(msgspec.json.decode(msgspec.json.encode(review)))
        malformed["coverage"] = [*self.json_array(malformed["coverage"]), *self.json_array(malformed["coverage"])]
        rejected = self.dispatch_delta_bytes(fixture, msgspec.json.encode(malformed))
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual(snapshots, inspect_state(fixture.store))
        stale = self.dispatch_delta(fixture, replace_struct(review, accepted_brief_sha256="0" * 64))
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", stale["code"], stale)
        self.assertIn("dispatch.kind 'reviewed-file'", str(stale["message"]))
        self.assertEqual(snapshots, inspect_state(fixture.store))

    def test_negative_review_and_same_base_correction_keep_the_original_predecessor(self) -> None:
        fixture, _ = self.fixture_with_pending_delta()
        initial = self.scope(fixture, "delta")
        _, _, move_count = self.observed_pending_lineage(fixture)
        for revision in (3, 4):
            attempt = test_base_sync._attempt(fixture)
            published = fixture.call_advertised_tool(
                server.BRIEF_REVIEW_TOOL,
                {
                    "request": self.roots(fixture)
                    | {
                        "operation": "publish",
                        "brief_artifact_ref_id": int(attempt.brief_artifact_ref_id),
                        "review": msgspec.json.decode(needs_correction_review(fixture.brief)),
                    }
                },
            )
            self.assertEqual("committed", published["status"], published)
            self.assertEqual("needs-correction", self.status(fixture)["status"])
            self.assertEqual(initial, self.scope(fixture, "delta"))
            revised = replace_struct(
                fixture.brief, artifact_revision=revision, scope=(*fixture.brief.scope, f"Clarify revision {revision}.")
            )
            rebound = _rebind_brief(fixture, revised)
            self.assertEqual("committed", rebound["status"], rebound)
            fixture = replace(fixture, brief=revised)
            self.assertEqual("no-needs-correction-evidence", self.status(fixture)["status"])
            self.assertEqual(initial, self.scope(fixture, "delta"))
            _, _, corrected_count = self.observed_pending_lineage(fixture)
            self.assertEqual(move_count, corrected_count)
        self.assert_route(fixture, "reviewed-file")
        self.verify_board(fixture)
        result = self.dispatch_delta(fixture, self.delta(fixture, "corrected-brief-reviewer"))
        self.assertEqual("ready", result["status"], result)
        self.verify_board(fixture)

    def test_successive_deltas_chain_and_refresh_carries_the_latest_review(self) -> None:
        fixture, candidate = self.fixture_with_pending_delta()
        first_pending, first_keys, first_count = self.observed_pending_lineage(fixture)
        initial = self.dispatch_delta(fixture, self.delta(fixture, "first-delta-reviewer"))
        self.assertEqual("ready", initial["status"], initial)
        first = self.scope(fixture, "bound")
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": candidate})
        fixture, candidate = self.advanced(fixture, SECOND_CHANGE, SECOND_SECTION, 3)
        # A published sibling has the same attempt, base, and authority pins as the current brief.
        sibling = replace_struct(fixture.brief, artifact_revision=9, scope=(*fixture.brief.scope, "Unused sibling."))
        sibling_id = ArtifactRefId(_publish_brief(fixture, sibling))
        unrelated = replace_struct(
            small_work_a_brief(sibling.accepted_scope.digest),
            attempt_id="work-c-1",
            item_id="work-c",
            base_revision=sibling.base_revision,
        )
        unrelated_id = ArtifactRefId(test_base_sync.BaseSyncTest()._store_brief(fixture, unrelated))
        second_pending, second_keys, second_count = self.observed_pending_lineage(fixture)
        first_review = self.json_object(first["review_reference"])["artifact_ref_id"]
        assert isinstance(first_review, int)
        self.assertEqual(first_count, second_count)
        self.assertEqual(
            first_keys | {second_pending, ArtifactRefId(first_review)} | self.witness_keys(fixture, second_pending),
            second_keys,
        )
        self.assertIn(first_pending, second_keys)
        self.assertTrue({sibling_id, unrelated_id}.isdisjoint(second_keys), second_keys)
        second = self.delta(fixture, "second-delta-reviewer")
        self.assertEqual(
            self.json_object(first["review_reference"])["artifact_ref_id"], second.prior_review.artifact_ref_id
        )
        self.assertEqual("ready", self.dispatch_delta(fixture, second)["status"])
        second_bound = self.scope(fixture, "bound")
        self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
        _, recorded = _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": candidate})
        prior = self.json_object(recorded["candidate_review"])["artifact_ref_id"]
        assert isinstance(prior, int)
        new_base, merged = _advance_target_and_merge(
            fixture, base_revision=fixture.brief.base_revision, target_file="disjoint.txt", target_content="target\n"
        )
        refreshed = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=merged, prior_candidate_review_ref_id=prior
        )
        self.assertEqual("committed", refreshed["status"], refreshed)
        fixture = replace(fixture, brief=replace_struct(fixture.brief, base_revision=new_base))
        self.assertEqual(second_bound, self.scope(fixture, "bound"))
        _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": merged, "prior_candidate_review_ref_id": prior},
            reviewer_task_id="refresh-candidate-reviewer",
        )
        accepted = _project_transition(
            fixture,
            "accept-checkpoint",
            fixture.brief.attempt_id,
            {
                "checkpoint": fixture.brief.checkpoint.checkpoint_id,
                "candidate": merged,
                "evidence": "The checkpoint preserves the verified carried v4 review.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        self.verify_board(fixture)

    def observed_pending_lineage(
        self, fixture: CheckpointFixture
    ) -> tuple[ArtifactRefId, frozenset[ArtifactRefId], int]:
        attempt_id = AttemptId(fixture.brief.attempt_id)
        with test_base_sync._reopened(fixture).evidence_snapshot() as snapshot:
            attempt = snapshot.read_attempt_context(attempt_id)
            assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            statements: list[str] = []
            snapshot.connection.set_trace_callback(statements.append)
            self.assertIsInstance(
                initial_review_scope(snapshot, attempt, fixture.brief), brief_review_lineage.DeltaReviewScope
            )
            snapshot.connection.set_trace_callback(None)
            selected = tuple(query for query in statements if query.lstrip().startswith(("SELECT", "WITH")))
            for query in selected:
                plan = tuple(row["detail"] for row in snapshot.connection.execute("EXPLAIN QUERY PLAN " + query))
                self.assertTrue(any(step.startswith("SEARCH ") for step in plan), plan)
                for step in plan:
                    if step.startswith("SCAN "):
                        self.assertNotIn(
                            step.split()[1],
                            {"a", "b", "child", "d", "own", "parent", "rb", "receipt", "review", "w"},
                            plan,
                        )
            loaded = snapshot.read_review_lineage(attempt_id, attempt.brief_artifact_ref_id, bound=None)
            return attempt.brief_artifact_ref_id, frozenset(loaded.references), len(selected)

    def witness_keys(self, fixture: CheckpointFixture, subject: ArtifactRefId) -> set[ArtifactRefId]:
        reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE, brief_review_lineage.evidence_key(subject), 1
        )
        assert reference is not None
        return {reference.artifact_ref_id}

    def test_changed_contract_uses_full_review_after_base_sync(self) -> None:
        fixture = self.checkpoint_fixture(
            candidate_form="current-head",
            configure_brief=_mixed_brief,
            base_files=(("stable.txt", STABLE_SOURCE.decode()),),
        )
        _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        new_base, _ = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="architecture.md",
            target_content=test_base_sync.DRIFTED_AUTHORITY,
        )
        brief = test_base_sync._new_base_brief(fixture.brief, new_base, 2)
        assert isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        (contract,) = brief.checkpoint.contracts
        brief = replace_struct(
            brief,
            checkpoint=replace_struct(
                brief.checkpoint,
                contracts=(replace_struct(contract, invariant="A revised invariant."),),
            ),
        )
        rebound = _rebind_brief(fixture, brief)
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=brief)
        self.assertEqual("pinboard-work-brief-review/v3", self.scope(fixture, "full")["review_schema"])
        self.assert_route(fixture, "reviewed")
        reviewed = self.dispatch(
            fixture,
            {
                "kind": "reviewed",
                "brief_review": msgspec.json.decode(ready_review(brief)),
                "review_id": "full-review",
            },
        )
        self.assertEqual("ready", reviewed["status"], reviewed)
        self.verify_board(fixture)

    def test_plain_pause_and_resume_preserve_pending_and_bound_review_scope(self) -> None:
        fixture, _ = self.fixture_with_pending_delta()
        action = _select_project_action(fixture, "close", "work-c")
        prerequisite = fixture.call_advertised_tool(
            "pinboard_close",
            self.roots(fixture)
            | {
                "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                "payload": {"outcome": "done", "reason": "Prerequisite finished.", "human_decision": "Approved."},
                "actor_task_id": "coordinator",
                "actor_host_id": "test-host",
            },
        )
        self.assertEqual("committed", prerequisite["status"], prerequisite)
        pending = self.scope(fixture, "delta")
        self._pause_resume(fixture, pending)
        self.assert_route(fixture, "reviewed-file")
        review = self.dispatch_delta(fixture, self.delta(fixture, "pause-delta-reviewer"))
        self.assertEqual("ready", review["status"], review)
        bound = self.scope(fixture, "bound")
        self._pause_resume(fixture, bound)
        self.assert_route(fixture, "ordinary")
        self.assertEqual("ready", self.dispatch(fixture, {"kind": "ordinary"})["status"])
        self.verify_board(fixture)

    def _pause_resume(self, fixture: CheckpointFixture, scope: JsonObject) -> None:
        paused = _project_transition(
            fixture,
            "pause",
            fixture.brief.attempt_id,
            {
                "reason": "Wait for the environment.",
                "unblocker": {"kind": "outside-condition", "condition": "The environment is ready."},
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        paused_snapshot = test_base_sync._attempt(fixture)
        self.assertEqual(work_models.AttemptState.PAUSED, paused_snapshot.state)
        self.assertEqual(scope, self.json_object(self.status(fixture)["review_scope"]))
        resumed = _project_transition(fixture, "resume", fixture.brief.item_id, {})
        self.assertEqual("committed", resumed["status"], resumed)
        self.assertEqual(paused_snapshot.brief_artifact_ref_id, test_base_sync._attempt(fixture).brief_artifact_ref_id)
        self.assertEqual(scope, self.json_object(self.status(fixture)["review_scope"]))

    def _revise_scope(self, fixture: CheckpointFixture, route: str) -> work_brief_models.AcceptedScope:
        current = fixture.call_advertised_tool(
            server.ITEM_DEFINITION_TOOL,
            {"request": self.roots(fixture) | {"operation": "current", "item_id": fixture.brief.item_id}},
        )
        definition = self.json_object(current["definition"])
        facts = self.json_object(definition["route_facts"])
        revised = _project_transition(
            fixture,
            "revise-item",
            fixture.brief.item_id,
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current["definition_revision"],
                "expected_digest": current["definition_digest"],
                "source_task": "coordinator",
                "reason": "Record the accepted route.",
                "definition": definition
                | {
                    "title": f"Use the {route} checkpoint route.",
                    "route_facts": facts | {"size_class": "small" if route == "inline" else "standard"},
                },
            },
        )
        self.assertEqual("committed", revised["status"], revised)
        accepted = fixture.call_advertised_tool(
            server.ITEM_DEFINITION_TOOL,
            {"request": self.roots(fixture) | {"operation": "current", "item_id": fixture.brief.item_id}},
        )
        revision, digest = accepted["definition_revision"], accepted["definition_digest"]
        assert isinstance(revision, int) and isinstance(digest, str)
        return work_brief_models.AcceptedScope(revision, digest)

    def _with_definition(
        self, brief: work_brief_models.WorkBrief, scope: work_brief_models.AcceptedScope, revision: int
    ) -> work_brief_models.WorkBrief:
        basis = work_brief_models.AcceptedScopeAuthorization(brief.item_id, scope.revision)
        checkpoint = brief.checkpoint
        verification = tuple(replace_struct(value, authorization_basis=basis) for value in checkpoint.verification)
        if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
            checkpoint = replace_struct(
                checkpoint,
                contracts=tuple(replace_struct(value, authorization_basis=basis) for value in checkpoint.contracts),
            )
        return replace_struct(
            brief,
            artifact_revision=revision,
            accepted_scope=scope,
            checkpoint=replace_struct(checkpoint, verification=verification),
        )

    def test_definition_change_fences_pending_delta_and_new_binding_requires_full_review(self) -> None:
        fixture, _ = self.fixture_with_pending_delta()
        scope = self._revise_scope(fixture, "reviewed")
        status = self.scope(fixture, "full")
        self.assertEqual("pinboard-work-brief-review/v3", status["review_schema"])
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            self.roots(fixture) | {"attempt_id": fixture.brief.attempt_id, "reconciliation": None},
        )
        continuation = self.json_object(inspected["continuation"])
        operation = self.json_object(continuation["next_operation"])
        self.assertEqual("rebind-attempt", self.json_object(operation["action"])["action_kind"])
        replacement = self._with_definition(fixture.brief, scope, 3)
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=replacement)
        self.assertEqual(status, self.scope(fixture, "full"))
        self.assert_route(fixture, "reviewed")
        reviewed = self.dispatch(
            fixture,
            {
                "kind": "reviewed",
                "brief_review": msgspec.json.decode(ready_review(replacement)),
                "review_id": "new-definition",
            },
        )
        self.assertEqual("ready", reviewed["status"], reviewed)
        self.verify_board(fixture)

    def test_revise_and_rebind_round_trip_between_inline_or_local_and_reviewed_cross_boundary(self) -> None:
        for route in ("inline", "local"):
            with self.subTest(route=route):
                fixture = self.checkpoint_fixture(candidate_form="current-head", submitted=False)
                original = fixture.brief
                scope = self._revise_scope(fixture, route)
                if route == "inline":
                    self._exercise_inline_replacement(fixture, scope)
                else:
                    local = self._with_definition(
                        replace_struct(self.local_brief(fixture.project), base_revision=original.base_revision),
                        scope,
                        2,
                    )
                    self.assertEqual("committed", _rebind_brief(fixture, local)["status"])
                    local_fixture = replace(fixture, brief=local)
                    self.assert_route(local_fixture, "ordinary")
                    self.assertEqual("ready", self.dispatch(local_fixture, {"kind": "ordinary"})["status"])
                    self.verify_board(local_fixture)
                cross = self._with_definition(original, self._revise_scope(fixture, "reviewed"), 3)
                self.assertEqual("committed", _rebind_brief(fixture, cross)["status"])
                reviewed_fixture = replace(fixture, brief=cross)
                self.assertEqual("pinboard-work-brief-review/v3", self.scope(reviewed_fixture, "full")["review_schema"])
                self.assert_route(reviewed_fixture, "reviewed")
                launch = self.dispatch(
                    reviewed_fixture,
                    {
                        "kind": "reviewed",
                        "brief_review": msgspec.json.decode(ready_review(cross)),
                        "review_id": "new-route",
                    },
                )
                self.assertEqual("ready", launch["status"], launch)
                self.verify_board(reviewed_fixture)

    def _exercise_inline_replacement(self, fixture: CheckpointFixture, scope: work_brief_models.AcceptedScope) -> None:
        inline = replace_struct(
            small_work_a_brief(scope.digest),
            artifact_revision=2,
            base_revision=fixture.brief.base_revision,
            accepted_scope=scope,
            exclusions=(),
        )
        self.assertEqual("committed", _rebind_brief(fixture, inline)["status"])
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            self.roots(fixture) | {"attempt_id": inline.attempt_id, "reconciliation": None},
        )
        operation = self.json_object(self.json_object(inspected["continuation"])["next_operation"])
        self.assertEqual("continue", self.json_object(operation["action"])["action_kind"])
        self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
        self.verify_board(fixture)

    def test_missing_rebind_receipt_evidence_refuses_an_already_bound_delta(self) -> None:
        fixture, _ = self.fixture_with_pending_delta()
        reviewed = self.dispatch_delta(fixture, self.delta(fixture, "verified-lineage-reviewer"))
        self.assertEqual("ready", reviewed["status"], reviewed)
        with fixture.store.evidence_snapshot() as snapshot:
            attempt = snapshot.read_attempt_context(AttemptId(fixture.brief.attempt_id))
            assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            binding = attempt.brief_review_binding
            reference = snapshot.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
            assert binding is not None and reference is not None
            with fixture.store.write() as transaction:
                transaction.connection.execute(
                    "UPDATE transition_history SET artifact_ref_id = NULL, artifact_kind = NULL "
                    "WHERE action_kind = 'rebind-attempt'"
                )
            self.assertIsInstance(
                brief_review_lineage.read_bound_review(snapshot, reference, fixture.brief, binding),
                brief_review_lineage.VerifiedBoundReview,
            )
        status = self.status(fixture)
        self.assertEqual(("rejected", "do-not-retry"), (status["status"], status["retry"]), status)
        refused = self.dispatch(fixture, {"kind": "ordinary"})
        self.assertEqual(("rejected", "unchanged"), (refused["status"], refused["effect"]), refused)
        for command in ("validate", "export"):
            code, output, error = self.run_cli(*fixture.common, command, "--json")
            self.assertNotEqual(0, code, f"{output}\n{error}")
            self.assertIn("verified base-sync predecessor", output + error)

    def test_delta_status_advertises_validating_v4_payload_schema_and_matches_result_schema(self) -> None:
        @runtime_checkable
        class _Validator(Protocol):
            def validate(self, instance: JsonObject) -> None: ...
            def is_valid(self, instance: JsonObject) -> bool: ...

        def make_validator(schema: JsonObject) -> _Validator:
            validator = import_module("jsonschema").Draft202012Validator(schema)
            assert isinstance(validator, _Validator)
            return validator

        fixture, _ = self.fixture_with_pending_delta()
        status = self.status(fixture)
        scope = self.json_object(status["review_scope"])
        self.assertEqual("delta", scope["kind"], status)
        self.assertIn("review_scope.payload_schema", str(scope["input_guidance"]))
        self.assertIn("brief_review_path and raw brief_review_sha256", str(scope["input_guidance"]))
        payload_schema = self.json_object(scope["payload_schema"])
        self.assertEqual(contract_schemas.delta_review_payload_schema(), payload_schema)

        result_schema = contract_schemas.typed_result_schema(contracts.BriefReviewResult)
        contract_schemas.project_regex_patterns(result_schema)
        result_validator = make_validator(result_schema)
        result_validator.validate(status)

        tampered = deepcopy(status)
        tampered_scope = self.json_object(tampered["review_scope"])
        tampered_scope["payload_schema"] = payload_schema | {"title": "TamperedDeltaReview"}
        self.assertFalse(result_validator.is_valid(tampered))

        payload_validator = make_validator(payload_schema)
        real_delta = self.delta(fixture, "delta-reviewer")
        real_payload = self.json_object(msgspec.json.decode(work_briefs.canonical_work_brief_review_bytes(real_delta)))
        payload_validator.validate(real_payload)

        missing_prior = {key: value for key, value in real_payload.items() if key != "prior_brief"}
        for name, invalid in (
            ("missing-prior-brief", missing_prior),
            ("unknown-field", real_payload | {"unexpected": True}),
            ("invalid-attempt-id", real_payload | {"attempt_id": "INVALID_UPPER"}),
            ("trailing-newline-reviewer", real_payload | {"reviewer_task_id": "delta-reviewer\n"}),
            ("invalid-sha256", real_payload | {"accepted_brief_sha256": "not-a-sha"}),
        ):
            with self.subTest(case=name):
                self.assertFalse(payload_validator.is_valid(invalid))
