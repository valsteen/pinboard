"""Tests for sqlite-v19 explicit brief-review and derivation lineage and shortcut-transition invariants (A1-A6, B1-B3)."""

import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import msgspec
from msgspec.structs import replace as struct_replace

from pinboard.adapters import review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    action_models,
    artifact_identity,
    checkpoint_packages,
    landing_decisions,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifacts import ArtifactPublication, NewArtifact
from pinboard.application.work_briefs import (
    canonical_correction_source_review_bytes,
    canonical_work_brief_bytes,
)
from pinboard.domain import work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId
from tests import test_dispatch
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport, seed_brief_review_binding
from tests.sqlite_support import advance_v19_to_current, downgrade_to_v18
from tests.support import JsonObject, JsonValue
from tests.test_merge_delta_and_refresh_base import (
    _advance_target_and_merge,
    _as_dict,
    _as_int,
    _as_str,
    _project_transition,
    _record_commissioned_ready,
    _run_refresh_base,
    _select_project_action,
    _submit_candidate,
)
from tests.work_brief_support import correction_dispatch_review, ready_review


def _attempt_legal_action_kinds(fixture: CheckpointFixture) -> set[str]:
    inspected = fixture.call_advertised_tool(
        "pinboard_attempt_inspect",
        {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": fixture.brief.attempt_id,
            "reconciliation": None,
        },
    )
    assert inspected["status"] == "ok", inspected
    continuation = _as_dict(inspected["continuation"])
    legal = continuation["legal_actions"]
    assert isinstance(legal, list)
    return {str(_as_dict(row)["action_kind"]) for row in legal}


def _discover_project_action_kinds(fixture: CheckpointFixture) -> set[str]:
    response = fixture.call_advertised_tool(
        "pinboard_actions",
        {
            "request": {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "role": "project",
                "action_id": None,
            }
        },
    )
    assert response["status"] == "ok", response
    actions = response["actions"]
    assert isinstance(actions, list)
    return {
        str(_as_dict(_as_dict(row)["action_id"])["kind"])
        for row in actions
        if str(_as_dict(_as_dict(row)["action_id"])["subject"]) == fixture.brief.attempt_id
    }


def _rebind_to_disposition(
    fixture: CheckpointFixture,
    disposition: work_brief_models.CheckpointDisposition,
) -> work_brief_models.WorkBrief:
    """Return to active, publish a brief with the chosen disposition and bind its ready review, rebind, and resubmit."""
    assert (
        _project_transition(
            fixture,
            "return-for-correction",
            fixture.brief.attempt_id,
            {"reason": "Switch checkpoint disposition for test."},
        )["status"]
        == "committed"
    )
    updated_cp = struct_replace(fixture.brief.checkpoint, disposition=disposition)
    updated_brief = struct_replace(
        fixture.brief,
        artifact_revision=fixture.brief.artifact_revision + 1,
        checkpoint=updated_cp,
    )
    roots = resolve_durable_roots(fixture.project, fixture.work)
    repo = ArtifactRepository(roots)
    brief_pub = repo.publish(
        NewArtifact(
            work_models.ArtifactKind.BRIEF,
            updated_brief.attempt_id,
            updated_brief.artifact_revision,
            ".json",
            canonical_work_brief_bytes(updated_brief),
        )
    )
    assert isinstance(brief_pub, ArtifactPublication)
    accepted_brief = fixture.store.accept_artifact_reference(
        roots.work_root,
        brief_pub.reference,
        datetime.now(UTC),
        ownership=artifact_identity.AttemptMembership(
            AttemptId(updated_brief.attempt_id), artifact_identity.AttemptRole.SOURCE
        ),
    )
    assert not isinstance(accepted_brief, DecisionFailure)
    if isinstance(updated_brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        review_pub = repo.publish(
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"{updated_brief.attempt_id}-brief-review-{work_briefs.ready_review_key_sha256(updated_brief)}",
                1,
                ".json",
                ready_review(updated_brief),
            )
        )
        assert isinstance(review_pub, ArtifactPublication)
        accepted_review = fixture.store.accept_artifact_reference(
            roots.work_root,
            review_pub.reference,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(
                AttemptId(updated_brief.attempt_id), artifact_identity.AttemptRole.SOURCE
            ),
        )
        assert not isinstance(accepted_review, DecisionFailure)
        seed_brief_review_binding(
            roots.database_path,
            work_models.BriefReviewBinding(
                accepted_brief.reference.artifact_ref_id,
                AttemptId(updated_brief.attempt_id),
                accepted_review.reference.artifact_ref_id,
                accepted_brief.reference.artifact_ref_id,
                work_models.BriefReviewBindingKind.DIRECT,
            ),
        )
    assert (
        _project_transition(
            fixture,
            "rebind-attempt",
            fixture.brief.attempt_id,
            {
                "branch": updated_brief.branch,
                "base_revision": updated_brief.base_revision,
                "brief_artifact_ref_id": int(accepted_brief.reference.artifact_ref_id),
            },
        )["status"]
        == "committed"
    )
    submitted = _submit_candidate(fixture, fixture.candidate_revision)
    assert submitted["status"] == "committed", submitted
    return updated_brief


def _make_correction_source_review(
    brief: work_brief_models.WorkBrief,
    snapshot_ref: stored_state.ArtifactReference,
    reason: str,
    reviewer_task_id: str = "correction-reviewer-1",
) -> work_brief_models.CorrectionSourceReview:
    review_obj = msgspec.json.decode(ready_review(brief), type=work_brief_models.WorkBriefReview)
    contract_review = struct_replace(review_obj, reviewer_task_id=reviewer_task_id)
    starting_candidate = work_brief_models.PortableArtifactIdentity(
        "candidate",
        "evidence",
        snapshot_ref.key,
        snapshot_ref.revision,
        snapshot_ref.selector,
        snapshot_ref.content_sha256,
        snapshot_ref.size_bytes,
    )
    return work_brief_models.CorrectionSourceReview(
        "pinboard-correction-source-review/v1",
        contract_review,
        starting_candidate,
        action_models.ReasonInputPayload(reason),
        "Verified correction scope against returned candidate.",
    )


class BriefLineageAndInvariantsTest(CheckpointPackageSupport):
    def test_fresh_dispatch_reviews_the_current_brief_after_carried_coverage(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        initial = self.record_commissioned_review(fixture, fixture.candidate_revision, "before-refresh-reviewer")
        prior_review_id = _as_int(_as_dict(initial["candidate_review"])["artifact_ref_id"])
        base, candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated.txt",
            target_content="A new target file.\n",
        )
        refreshed = _run_refresh_base(
            fixture,
            new_base_revision=base,
            candidate=candidate,
            prior_candidate_review_ref_id=prior_review_id,
        )
        self.assertEqual("committed", refreshed["status"], refreshed)
        _, ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": candidate, "prior_candidate_review_ref_id": prior_review_id},
            reviewer_task_id="after-refresh-reviewer",
        )
        self.assertEqual("recorded", ready["status"], ready)
        active = _project_transition(
            fixture,
            "accept-review-and-continue",
            fixture.brief.attempt_id,
            {"candidate": candidate, "evidence": "Continue with the refreshed brief."},
        )
        self.assertEqual("committed", active["status"], active)
        attempt = fixture.store.validated_snapshot().lifecycle.attempts[0]
        carried = fixture.store.read_brief_review_binding(attempt.brief_artifact_ref_id)
        assert carried is not None
        self.assertEqual(work_models.BriefReviewBindingKind.CARRIED, carried.binding_kind)

        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        current_brief = struct_replace(
            fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1, base_revision=base
        )
        environment = struct_replace(test_dispatch.DispatchTest().environment(fixture.project), starting_revision=base)
        dispatched = fixture.call_advertised_tool(
            "pinboard_dispatch",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "dispatch": {
                    "kind": "reviewed",
                    "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                    "checkpoint_id": current_brief.checkpoint.checkpoint_id,
                    "environment": msgspec.to_builtins(
                        environment, enc_hook=test_dispatch.dispatch_environment_enc_hook
                    ),
                    "prompt": None,
                    "brief_review": msgspec.json.decode(ready_review(current_brief)),
                    "review_id": "direct-refreshed-review",
                },
            },
        )
        self.assertEqual("ready", dispatched["status"], dispatched)
        direct = SQLiteWorkStore(fixture.work / "state.sqlite3").read_brief_review_binding(
            attempt.brief_artifact_ref_id
        )
        assert direct is not None
        self.assertEqual(work_models.BriefReviewBindingKind.DIRECT, direct.binding_kind)
        self.assertEqual(attempt.brief_artifact_ref_id, direct.reviewed_brief_artifact_ref_id)
        self.assertNotEqual(carried.review_artifact_ref_id, direct.review_artifact_ref_id)

    def test_no_refresh_base_history_join_workaround_remains_in_src(self) -> None:
        src_root = Path(__file__).resolve().parent.parent / "src"
        matches = [
            path
            for path in src_root.rglob("*.py")
            if "REFRESH_BASE_HISTORY_JOIN_SQL" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual([], matches)

    def test_refresh_base_rejects_altered_pinned_authority_with_concrete_mismatch(self) -> None:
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
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        pinned_authority = checkpoint.reviewed_authorities[0]

        pinned_file = pinned_authority.selector.split("#", 1)[0]
        existing_text = (fixture.project / pinned_file).read_text(encoding="utf-8")
        new_base, new_candidate = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file=pinned_file,
            target_content=existing_text + "\naltered pinned authority on main\n",
        )
        before_state = fixture.store.validated_snapshot()
        rejected = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_candidate,
            prior_candidate_review_ref_id=prior_review_ref_id,
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
        self.assertFalse(rejected["state_changed"])
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertRegex(
            _as_str(rejected["message"]),
            r"without a correction return.*pinboard_brief_draft_export.*base_revision.*reviewed_authorities"
            r".*pinboard_brief_publish_file.*independent brief review.*rebind-attempt.*submit-review.*candidate review",
        )
        mismatches = rejected["mismatches"]
        assert isinstance(mismatches, list) and len(mismatches) == 1
        mismatch = _as_dict(mismatches[0])
        self.assertEqual(f"reviewed_authority:{pinned_authority.authority_id}", mismatch["field"])
        self.assertEqual(pinned_authority.reviewed_sha256, mismatch["expected"])
        self.assertNotEqual(pinned_authority.reviewed_sha256, mismatch["observed"])
        self.assertEqual(before_state, fixture.store.validated_snapshot())

    def test_refresh_base_carries_brief_review_provenance_without_forging_and_accepts_checkpoint(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        before_state = fixture.store.validated_snapshot()
        original_binding = before_state.lifecycle.brief_review_bindings[0]
        original_review_ref = fixture.store.read_artifact_reference_by_id(original_binding.review_artifact_ref_id)
        assert original_review_ref is not None
        original_review_bytes = (fixture.work / original_review_ref.selector).read_bytes()

        old_base = fixture.brief.base_revision
        old_candidate = fixture.candidate_revision
        _, initial_recorded = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": old_candidate},
            reviewer_task_id="reviewer-initial",
        )
        prior_review_ref_id = _as_int(_as_dict(initial_recorded["candidate_review"])["artifact_ref_id"])

        # First refresh-base
        new_base_1, new_cand_1 = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file="unrelated_1.txt",
            target_content="unrelated change 1\n",
        )
        refreshed_1 = _run_refresh_base(
            fixture,
            new_base_revision=new_base_1,
            candidate=new_cand_1,
            prior_candidate_review_ref_id=prior_review_ref_id,
        )
        self.assertEqual("committed", refreshed_1["status"], refreshed_1)

        _, ready_1 = _record_commissioned_ready(
            self,
            fixture,
            {
                "kind": "merge-delta",
                "candidate_revision": new_cand_1,
                "prior_candidate_review_ref_id": prior_review_ref_id,
            },
            reviewer_task_id="reviewer-delta-1",
        )
        review_ref_1 = _as_int(_as_dict(ready_1["candidate_review"])["artifact_ref_id"])

        # Chained second refresh-base
        new_base_2, new_cand_2 = _advance_target_and_merge(
            fixture,
            base_revision=new_base_1,
            target_file="unrelated_2.txt",
            target_content="unrelated change 2\n",
        )
        refreshed_2 = _run_refresh_base(
            fixture,
            new_base_revision=new_base_2,
            candidate=new_cand_2,
            prior_candidate_review_ref_id=review_ref_1,
        )
        self.assertEqual("committed", refreshed_2["status"], refreshed_2)

        _, ready_2 = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": new_cand_2, "prior_candidate_review_ref_id": review_ref_1},
            reviewer_task_id="reviewer-delta-2",
        )
        self.assertEqual("recorded", ready_2["status"], ready_2)

        after_refresh = fixture.store.validated_snapshot()
        self.assertEqual(2, len(after_refresh.lifecycle.brief_derivations))
        current_attempt = after_refresh.lifecycle.attempts[0]
        carried_binding = next(
            b
            for b in after_refresh.lifecycle.brief_review_bindings
            if b.brief_artifact_ref_id == current_attempt.brief_artifact_ref_id
        )
        self.assertEqual(work_models.BriefReviewBindingKind.CARRIED, carried_binding.binding_kind)
        self.assertEqual(original_binding.review_artifact_ref_id, carried_binding.review_artifact_ref_id)
        self.assertEqual(original_binding.brief_artifact_ref_id, carried_binding.reviewed_brief_artifact_ref_id)
        # Original review bytes untouched, no forged WorkBriefReview created.
        self.assertEqual(original_review_bytes, (fixture.work / original_review_ref.selector).read_bytes())
        review_artifacts = [ref for ref in after_refresh.artifact_references if "-brief-review-" in ref.key]
        self.assertEqual(1, len(review_artifacts))

        # Both actions and inspect advertise accept-checkpoint and it succeeds cleanly.
        self.assertIn("accept-checkpoint", _discover_project_action_kinds(fixture))
        self.assertIn("accept-checkpoint", _attempt_legal_action_kinds(fixture))
        accepted = _project_transition(
            fixture,
            "accept-checkpoint",
            fixture.brief.attempt_id,
            {
                "checkpoint": fixture.brief.checkpoint.checkpoint_id,
                "candidate": new_cand_2,
                "evidence": "Accepted checkpoint after chained refresh-base.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        validated = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validated["valid"], validated)
        exported = self.run_json_cli(*fixture.common, "export")
        self.assertEqual("pinboard-project-export/v12", exported["schema"])
        self.assertEqual("sqlite-v22", exported["authority"])
        self.assertEqual(2, len(self.json_array(exported["brief_derivations"])))
        self.assertEqual(3, len(self.json_array(exported["brief_review_bindings"])))

    def test_consumer_matrix_rejects_missing_and_stale_brief_review_bindings(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="missing")
        self.assertNotIn("accept-checkpoint", _discover_project_action_kinds(fixture))
        self.assertNotIn("accept-checkpoint", _attempt_legal_action_kinds(fixture))
        self.assertNotIn("refresh-base", _discover_project_action_kinds(fixture))
        self.assertNotIn("refresh-base", _attempt_legal_action_kinds(fixture))

        # Direct validate_checkpoint_package_closure rejects CARRIED binding missing derivation lineage.
        bound_fixture = self.checkpoint_fixture(candidate_form="current-head")
        _, initial_recorded = _record_commissioned_ready(
            self,
            bound_fixture,
            {"kind": "initial", "candidate_revision": bound_fixture.candidate_revision},
            reviewer_task_id="reviewer-initial",
        )
        prior_ref = _as_int(_as_dict(initial_recorded["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            bound_fixture,
            base_revision=bound_fixture.brief.base_revision,
            target_file="unrelated_matrix.txt",
            target_content="matrix\n",
        )
        self.assertEqual(
            "committed",
            _run_refresh_base(
                bound_fixture,
                new_base_revision=new_base,
                candidate=new_cand,
                prior_candidate_review_ref_id=prior_ref,
            )["status"],
        )
        _record_commissioned_ready(
            self,
            bound_fixture,
            {"kind": "merge-delta", "candidate_revision": new_cand, "prior_candidate_review_ref_id": prior_ref},
            reviewer_task_id="reviewer-delta",
        )
        self.assertEqual(
            "committed",
            _project_transition(
                bound_fixture,
                "accept-checkpoint",
                bound_fixture.brief.attempt_id,
                {
                    "checkpoint": bound_fixture.brief.checkpoint.checkpoint_id,
                    "candidate": new_cand,
                    "evidence": "Accepted for matrix check.",
                },
            )["status"],
        )
        state = bound_fixture.store.validated_snapshot()
        pkg_receipt = next(r for r in state.transition_receipts if r.outcome_schema == "checkpoint-acceptance/v2")
        assert pkg_receipt.artifact_ref_id is not None
        pkg_ref = next(r for r in state.artifact_references if r.artifact_ref_id == pkg_receipt.artifact_ref_id)
        data = {
            ref.artifact_ref_id: (bound_fixture.work / ref.selector).read_bytes() for ref in state.artifact_references
        }
        pkg = work_briefs.decode_canonical_checkpoint_review_package(data[pkg_ref.artifact_ref_id])
        assert isinstance(pkg, work_brief_models.CheckpointReviewPackageV3)
        # Valid lineage passes
        self.assertIsNone(
            checkpoint_packages.validate_checkpoint_package_closure(
                pkg,
                state.artifact_references,
                data,
                brief_derivations=state.lifecycle.brief_derivations,
                brief_review_bindings=state.lifecycle.brief_review_bindings,
            )
        )
        # Missing derivation lineage fails for CARRIED binding
        self.assertIsInstance(
            checkpoint_packages.validate_checkpoint_package_closure(
                pkg,
                state.artifact_references,
                data,
                brief_derivations=(),
                brief_review_bindings=state.lifecycle.brief_review_bindings,
            ),
            work_brief_models.ReviewEvidenceFailure,
        )

    def test_landing_decision_basis_preserves_pause_decision_batch_across_refresh_base(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        # Satisfy work-c prerequisite so work-a can be resumed cleanly after pause.
        close_action = _select_project_action(fixture, "close", "work-c")
        closed_c = fixture.call_advertised_tool(
            "pinboard_close",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "receipt": {
                    "action_id": {"kind": "close", "subject": "work-c"},
                    "subject_revision": _as_str(close_action["subject_revision"]),
                },
                "payload": {
                    "outcome": "done",
                    "reason": "Prerequisite finished.",
                    "human_decision": "Approved.",
                },
                "actor_task_id": "coordinator",
                "actor_host_id": "test-host",
            },
        )
        self.assertEqual("committed", closed_c["status"], closed_c)
        _rebind_to_disposition(fixture, work_brief_models.TerminalCheckpointDisposition())
        # Return to active -> pause with decision batch -> resume with resolution -> submit -> ready -> refresh-base -> complete
        self.assertEqual(
            "committed",
            _project_transition(
                fixture,
                "return-for-correction",
                fixture.brief.attempt_id,
                {
                    "reason": "Need human decision before finishing.",
                    "consolidation_decision": {
                        "kind": "patch-forward",
                        "reason": "Test composition return after disposition switch.",
                    },
                },
            )["status"],
        )
        paused = _project_transition(
            fixture,
            "pause",
            fixture.brief.attempt_id,
            {
                "schema": "pinboard-pause-decisions/v2",
                "reason": "Need human decision before landing.",
                "decisions": [
                    {
                        "decision_id": "d1",
                        "question": "Keep strict schema?",
                        "options": ["Yes", "No"],
                        "recommendation": "Yes",
                        "unblocks": "Unblocks completion",
                        "deferral_cost": "Blocks landing",
                        "stop_kind": "product-tradeoff",
                        "conflicting_authorities": ["Brief Contract 1", "tests/test_input.py:81"],
                    }
                ],
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        resumed = _project_transition(
            fixture,
            "resume",
            fixture.brief.item_id,
            {
                "schema": "pinboard-resolve-pause-decisions/v1",
                "brief_artifact_ref_id": None,
                "resolutions": [
                    {
                        "decision_id": "d1",
                        "kind": "answer",
                        "human_decision": "Keep strict schema.",
                    }
                ],
            },
        )
        self.assertEqual("committed", resumed["status"], resumed)

        self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": fixture.candidate_revision},
            reviewer_task_id="reviewer-1",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated_decision.txt",
            target_content="unrelated\n",
        )
        self.assertEqual(
            "committed",
            _run_refresh_base(
                fixture,
                new_base_revision=new_base,
                candidate=new_cand,
                prior_candidate_review_ref_id=prior_ref,
            )["status"],
        )
        _, delta_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": new_cand, "prior_candidate_review_ref_id": prior_ref},
            reviewer_task_id="reviewer-2",
        )
        self.assertEqual("recorded", delta_ready["status"], delta_ready)

        attempt_ctx = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        assert isinstance(attempt_ctx, query_models.NonterminalAttemptContextFacts)
        live_decisions = fixture.store.read_landing_decisions(attempt_ctx)
        assert live_decisions is not None
        self.assertEqual(1, len(live_decisions.resolutions))
        self.assertEqual("d1", live_decisions.resolutions[0].decisions[0].decision_id)

        # Complete and verify HistoricalLandingDecisions.at_completion matches read_landing_decisions!
        attempt_dir = fixture.work / "attempts" / fixture.brief.attempt_id
        completed = _project_transition(
            fixture,
            "complete",
            fixture.brief.attempt_id,
            {
                "schema": "pinboard-reviewed-completion/v3",
                "candidate": new_cand,
                "packages": [],
                "evidence": "Completed after refresh-base with preserved pause decision.",
                "human_decision": "Approved for landing.",
                "result_sha256": hashlib.sha256((attempt_dir / "result.md").read_bytes()).hexdigest(),
                "review_sha256": hashlib.sha256((attempt_dir / "review.md").read_bytes()).hexdigest(),
                "reviewer_task_id": "reviewer-2",
            },
        )
        self.assertEqual("committed", completed["status"], completed)
        state = fixture.store.validated_snapshot()
        hist = landing_decisions.index_historical_decisions(
            state.transition_receipts,
            state.lifecycle.amendments,
            state.lifecycle.brief_derivations,
            state.artifact_references,
        )
        comp_receipt = next(r for r in state.transition_receipts if r.outcome_schema == "completion-acceptance/v2")
        final_attempt = state.lifecycle.attempts[0]
        final_brief_ref = next(
            r for r in state.artifact_references if r.artifact_ref_id == final_attempt.brief_artifact_ref_id
        )
        historical_basis = hist.at_completion(
            final_attempt, final_brief_ref, comp_receipt, traverse_refresh_base_chain=True
        )
        self.assertEqual(live_decisions, historical_basis)
        historical_v3_basis = hist.at_completion(
            final_attempt, final_brief_ref, comp_receipt, traverse_refresh_base_chain=False
        )
        self.assertEqual((), historical_v3_basis.resolutions)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v12", self.run_json_cli(*fixture.common, "export")["schema"])

    def _assert_v18_corrupt_refusal_and_round_trip(
        self, fixture: CheckpointFixture, corr_file: Path, corr_bytes: bytes
    ) -> Path:
        db_path = fixture.work / "state.sqlite3"
        downgrade_to_v18(db_path)
        v18_bytes = db_path.read_bytes()

        corr_file.write_bytes(b"corrupted-bytes\n")
        self.assertIsInstance(schema_procedure.preview_schema(db_path), schema_procedure.SchemaProcedureFailure)
        self.assertEqual(v18_bytes, db_path.read_bytes())

        corr_file.write_bytes(corr_bytes)
        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        self.assertEqual("pinboard-schema-plan/v13", planned.plan.schema)
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(19, applied.resulting_version)
        self.assertEqual(v18_bytes, (fixture.work / "migration" / f"{planned.plan_id}.v18").read_bytes())

        rev_plan = schema_procedure.preview_schema(db_path, planned.plan_id)
        assert isinstance(rev_plan, schema_procedure.PlannedSchema), rev_plan
        self.assertIsInstance(schema_procedure.apply_schema(db_path, rev_plan.plan_id), schema_procedure.AppliedSchema)
        self.assertEqual(v18_bytes, db_path.read_bytes())

        self.assertIsInstance(schema_procedure.apply_schema(db_path, planned.plan_id), schema_procedure.AppliedSchema)
        advance_v19_to_current(db_path)
        return db_path

    def test_v18_to_v19_migration_unblocks_refreshed_correction_dispatched_attempt_and_refuses_corrupt_artifact(
        self,
    ) -> None:
        """Reproduces signal-source-navigation-from-live-research-1 on sqlite-v18, migrates to v19, and accepts checkpoint."""
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        old_base = fixture.brief.base_revision
        old_candidate = fixture.candidate_revision
        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": old_candidate},
            reviewer_task_id="reviewer-initial",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file="unrelated_sig.txt",
            target_content="unrelated\n",
        )
        self.assertEqual(
            "committed",
            _run_refresh_base(
                fixture,
                new_base_revision=new_base,
                candidate=new_cand,
                prior_candidate_review_ref_id=prior_ref,
            )["status"],
        )
        _, delta_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": new_cand, "prior_candidate_review_ref_id": prior_ref},
            reviewer_task_id="reviewer-delta",
        )
        self.assertEqual("recorded", delta_ready["status"], delta_ready)

        # Simulate v18 state where a CorrectionSourceReview existed under correction_subject for brief rev 2,
        # without a plain WorkBriefReview at ready_review_key_sha256(brief_rev_2).
        state = fixture.store.validated_snapshot()
        attempt = state.lifecycle.attempts[0]
        brief_ref = next(r for r in state.artifact_references if r.artifact_ref_id == attempt.brief_artifact_ref_id)
        brief_v2 = work_briefs.decode_canonical_work_brief((fixture.work / brief_ref.selector).read_bytes())
        assert isinstance(brief_v2, work_brief_models.WorkBrief)
        snap_ctx = fixture.store.read_candidate_snapshot_context(attempt.attempt_id)
        assert snap_ctx is not None
        corr_bytes = canonical_correction_source_review_bytes(
            _make_correction_source_review(brief_v2, snap_ctx.reference, "Fix issue.")
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        corr_pub = ArtifactRepository(roots).publish(
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"{attempt.attempt_id}-brief-review-{'a' * 64}",
                1,
                ".json",
                corr_bytes,
            )
        )
        assert isinstance(corr_pub, ArtifactPublication)
        accepted_corr = fixture.store.accept_artifact_reference(
            roots.work_root,
            corr_pub.reference,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(attempt.attempt_id, artifact_identity.AttemptRole.SOURCE),
        )
        assert not isinstance(accepted_corr, DecisionFailure)

        db_path = self._assert_v18_corrupt_refusal_and_round_trip(
            fixture, fixture.work / accepted_corr.reference.selector, corr_bytes
        )
        migrated_state = SQLiteWorkStore(db_path).validated_snapshot()
        self.assertEqual(1, len(migrated_state.lifecycle.brief_derivations))
        binding_v2 = next(
            b
            for b in migrated_state.lifecycle.brief_review_bindings
            if b.brief_artifact_ref_id == attempt.brief_artifact_ref_id
        )
        self.assertEqual(work_models.BriefReviewBindingKind.MIGRATED_CORRECTION, binding_v2.binding_kind)
        self.assertEqual(accepted_corr.reference.artifact_ref_id, binding_v2.review_artifact_ref_id)

        self.assertIn("accept-checkpoint", _discover_project_action_kinds(fixture))
        self.assertIn("accept-checkpoint", _attempt_legal_action_kinds(fixture))
        accepted = _project_transition(
            fixture,
            "accept-checkpoint",
            fixture.brief.attempt_id,
            {
                "checkpoint": fixture.brief.checkpoint.checkpoint_id,
                "candidate": new_cand,
                "evidence": "Unblocked migrated cross-boundary checkpoint cleanly.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v12", self.run_json_cli(*fixture.common, "export")["schema"])

    def test_continued_submission_uniform_across_all_three_dispositions_and_merge_delta_equivalence(self) -> None:
        # Option 1 (B1): accept-review-and-continue -> observe-landing-difference + complete across Terminal & FinalHumanSteps!
        for kind in ("terminal", "final-human-steps"):
            with self.subTest(disposition=kind):
                fixture = self.checkpoint_fixture(candidate_form="current-head")
                disposition: work_brief_models.CheckpointDisposition = (
                    work_brief_models.TerminalCheckpointDisposition()
                    if kind == "terminal"
                    else work_brief_models.FinalHumanStepsDisposition(
                        (work_brief_models.FinalHumanStep("step-1", "Verify final human step."),)
                    )
                )
                _rebind_to_disposition(fixture, disposition)
                _, ready = _record_commissioned_ready(
                    self,
                    fixture,
                    {"kind": "initial", "candidate_revision": fixture.candidate_revision},
                    reviewer_task_id="reviewer-1",
                )
                review_record = _as_dict(ready["candidate_review"])
                review_ref_id = _as_int(review_record["artifact_ref_id"])

                continued = _project_transition(
                    fixture,
                    "accept-review-and-continue",
                    fixture.brief.attempt_id,
                    {"candidate": fixture.candidate_revision, "evidence": "Reviewed; finish landing."},
                )
                self.assertEqual("committed", continued["status"], continued)

                # review_for_landing succeeds (powers observe-landing-difference)!
                landing = review_operations.review_for_landing(
                    fixture.store,
                    ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work)),
                    AttemptId(fixture.brief.attempt_id),
                    ArtifactRefId(review_ref_id),
                )
                self.assertIsInstance(landing, review_operations.LandingReviewContext, landing)

                # complete succeeds in ACTIVE state using continued_submission!
                definition = fixture.store.read_item_definition(WorkItemId(fixture.brief.item_id)).definition
                assert definition is not None and isinstance(definition.definition, work_models.WorkItemDefinition)
                obligations: list[JsonValue] = [
                    {
                        "kind": "reviewed",
                        "obligation_id": str(o.obligation_id),
                    }
                    for o in definition.definition.obligations
                ]
                attempt_ctx = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
                assert isinstance(attempt_ctx, query_models.NonterminalAttemptContextFacts)
                accounting: JsonObject | None = (
                    None
                    if kind == "terminal"
                    else {
                        "kind": "final-human-steps",
                        "brief_sha256": attempt_ctx.brief_reference.content_sha256,
                        "obligations": obligations,
                        "steps": [{"step_id": "step-1", "evidence": "Human step verified."}],
                    }
                )
                attempt_dir = fixture.work / "attempts" / fixture.brief.attempt_id
                completion_payload: JsonObject = {
                    "schema": "pinboard-reviewed-completion/v3",
                    "candidate": fixture.candidate_revision,
                    "packages": [],
                    "evidence": f"Completed {kind} via continued_submission.",
                    "human_decision": "Approved.",
                    "result_sha256": hashlib.sha256((attempt_dir / "result.md").read_bytes()).hexdigest(),
                    "review_sha256": hashlib.sha256((attempt_dir / "review.md").read_bytes()).hexdigest(),
                    "reviewer_task_id": "reviewer-1",
                }
                if accounting is not None:
                    completion_payload["accounting"] = accounting
                completed = _project_transition(
                    fixture,
                    "complete",
                    fixture.brief.attempt_id,
                    completion_payload,
                )
                self.assertEqual("committed", completed["status"], completed)
                self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

        # B2: _briefs_substantively_equivalent detects coverage and reviewed_authorities differences!
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        base_brief = fixture.brief
        cp = base_brief.checkpoint
        assert isinstance(cp, work_brief_models.CrossBoundaryCheckpoint)
        self.assertTrue(review_operations._briefs_substantively_equivalent(base_brief, base_brief))
        diff_coverage = struct_replace(
            base_brief,
            checkpoint=struct_replace(
                cp,
                coverage=(struct_replace(cp.coverage[0], distinction="Changed distinction"), *cp.coverage[1:]),
            ),
        )
        self.assertFalse(review_operations._briefs_substantively_equivalent(base_brief, diff_coverage))
        diff_auth = struct_replace(
            base_brief,
            checkpoint=struct_replace(
                cp,
                reviewed_authorities=(
                    struct_replace(cp.reviewed_authorities[0], reviewed_sha256="0" * 64),
                    *cp.reviewed_authorities[1:],
                ),
            ),
        )
        self.assertFalse(review_operations._briefs_substantively_equivalent(base_brief, diff_auth))

    def test_ordinary_dispatch_after_refresh_base_plus_amendment_and_reuse_correction_after_refresh_base(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        old_base = fixture.brief.base_revision
        old_cand = fixture.candidate_revision
        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": old_cand},
            reviewer_task_id="reviewer-initial",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=old_base,
            target_file="unrelated_disp.txt",
            target_content="unrelated\n",
        )
        self.assertEqual(
            "committed",
            _run_refresh_base(
                fixture,
                new_base_revision=new_base,
                candidate=new_cand,
                prior_candidate_review_ref_id=prior_ref,
            )["status"],
        )

        # A4: record-amendment returns attempt to ACTIVE on refreshed brief -> ordinary dispatch succeeds via carried binding!
        amended = _project_transition(
            fixture,
            "record-amendment",
            fixture.brief.attempt_id,
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "stale-documentation",
                "change": "Update doc note.",
                "reason": "Doc drifted.",
                "human_decision": "Approved doc fix.",
            },
        )
        self.assertEqual("committed", amended["status"], amended)
        dispatch_action = _select_project_action(fixture, "dispatch", fixture.brief.attempt_id)
        dispatched = fixture.call_advertised_tool(
            "pinboard_dispatch",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "dispatch": {
                    "kind": "ordinary",
                    "receipt": {
                        "action_id": {"kind": "dispatch", "subject": fixture.brief.attempt_id},
                        "subject_revision": _as_str(dispatch_action["subject_revision"]),
                    },
                    "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                    "environment": {
                        "schema": "pinboard-dispatch/v2",
                        "runtime": "codex",
                        "background": False,
                        "checkout": str(fixture.project),
                        "branch": fixture.brief.branch,
                        "starting_revision": new_base,
                        "host_id": "test-host",
                        "fresh_context": True,
                        "lease_ttl_seconds": 1800,
                        "permissions": ["repository-read", "repository-write"],
                    },
                    "prompt": None,
                },
            },
        )
        self.assertEqual("ready", dispatched["status"], dispatched)

        # A3: resubmit -> return-for-correction -> reuse-correction dispatch succeeds via carried binding!
        submitted = _submit_candidate(fixture, new_cand)
        self.assertEqual("committed", submitted["status"], submitted)
        returned = _project_transition(
            fixture,
            "return-for-correction",
            fixture.brief.attempt_id,
            {"reason": "Fix small edge case."},
        )
        self.assertEqual("committed", returned["status"], returned)
        corr_ctx = fixture.call_advertised_tool(
            "pinboard_correction_context",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "correction_history_id": _as_int(returned["history_id"]),
            },
        )
        self.assertEqual("ready", corr_ctx["status"], corr_ctx)
        self.assertTrue(corr_ctx["reuse_eligible"], corr_ctx)

    def test_complete_without_continued_submission_rejects_uniformly_across_all_dispositions(self) -> None:
        for kind in ("continue", "terminal", "final-human-steps"):
            with self.subTest(disposition=kind):
                fixture = self.checkpoint_fixture(candidate_form="current-head")
                if kind == "terminal":
                    _rebind_to_disposition(fixture, work_brief_models.TerminalCheckpointDisposition())
                elif kind == "final-human-steps":
                    _rebind_to_disposition(
                        fixture,
                        work_brief_models.FinalHumanStepsDisposition(
                            (work_brief_models.FinalHumanStep("step-1", "Verify final human step."),)
                        ),
                    )
                self.assertEqual(
                    "committed",
                    _project_transition(
                        fixture,
                        "return-for-correction",
                        fixture.brief.attempt_id,
                        {
                            "reason": "Return to active without continued_submission.",
                            "consolidation_decision": {
                                "kind": "patch-forward",
                                "reason": "Test return after disposition switch.",
                            },
                        },
                    )["status"],
                )
                attempt_dir = fixture.work / "attempts" / fixture.brief.attempt_id
                attempt_ctx = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
                assert isinstance(attempt_ctx, query_models.NonterminalAttemptContextFacts)
                definition = fixture.store.read_item_definition(WorkItemId(fixture.brief.item_id)).definition
                assert definition is not None and isinstance(definition.definition, work_models.WorkItemDefinition)
                obligations: list[JsonValue] = [
                    {"kind": "reviewed", "obligation_id": str(o.obligation_id)}
                    for o in definition.definition.obligations
                ]
                payload: JsonObject = {
                    "schema": "pinboard-reviewed-completion/v3",
                    "candidate": fixture.candidate_revision,
                    "packages": [],
                    "evidence": "Attempted completion without continued_submission.",
                    "human_decision": "Approved.",
                    "result_sha256": hashlib.sha256((attempt_dir / "result.md").read_bytes()).hexdigest(),
                    "review_sha256": hashlib.sha256((attempt_dir / "review.md").read_bytes()).hexdigest(),
                    "reviewer_task_id": "reviewer-1",
                }
                if kind == "final-human-steps":
                    payload["accounting"] = {
                        "kind": "final-human-steps",
                        "brief_sha256": attempt_ctx.brief_reference.content_sha256,
                        "obligations": obligations,
                        "steps": [{"step_id": "step-1", "evidence": "Verified."}],
                    }
                elif kind == "continue":
                    payload["accounting"] = {
                        "kind": "continue",
                        "brief_sha256": attempt_ctx.brief_reference.content_sha256,
                        "remaining_work": "Resume the separately accepted structural cleanup after this prerequisite.",
                        "required_step_ids": ["step-1"],
                        "steps": [{"kind": "done", "step_id": "step-1", "evidence": "Done."}],
                        "obligations": obligations,
                    }
                actions_resp = fixture.call_advertised_tool(
                    "pinboard_actions",
                    {
                        "request": {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "role": "project",
                            "action_id": {"kind": "complete", "subject": fixture.brief.attempt_id},
                        }
                    },
                )
                self.assertEqual("rejected", actions_resp["status"], actions_resp)
                self.assertEqual("ACTION_NOT_AVAILABLE", actions_resp["code"], actions_resp)
                pause_action = _select_project_action(fixture, "pause", fixture.brief.attempt_id)
                subject_revision = _as_str(pause_action["subject_revision"])
                rejected = fixture.call_advertised_tool(
                    "pinboard_transition",
                    {
                        "request": {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "role": "project",
                            "actor_task_id": "coordinator-task",
                            "actor_host_id": "test-host",
                            "receipt": {
                                "action_id": {"kind": "complete", "subject": fixture.brief.attempt_id},
                                "subject_revision": subject_revision,
                            },
                            "payload": payload,
                        }
                    },
                )
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual("CANDIDATE_REVIEW_REQUIRED", rejected["code"], rejected)

    def test_correction_dispatch_publishes_and_binds_plain_work_brief_review(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        snapshot_ctx = fixture.store.read_candidate_snapshot_context(AttemptId(fixture.brief.attempt_id))
        assert snapshot_ctx is not None
        returned = _project_transition(
            fixture,
            "return-for-correction",
            fixture.brief.attempt_id,
            {"reason": "Address review finding with fresh correction dispatch."},
        )
        self.assertEqual("committed", returned["status"], returned)
        return_history_id = _as_int(returned["history_id"])

        # Remove existing binding to simulate an attempt whose ready review is established by correction dispatch,
        # while keeping the prior plain WorkBriefReview artifact in place to verify collision-safe publication.
        with sqlite3.connect(fixture.work / "state.sqlite3") as connection:
            connection.execute("DELETE FROM brief_review_bindings")
            connection.commit()

        review_obj = _make_correction_source_review(
            fixture.brief,
            snapshot_ctx.reference,
            "Address review finding with fresh correction dispatch.",
        )
        dispatch_action = _select_project_action(fixture, "dispatch", fixture.brief.attempt_id)
        dispatched = fixture.call_advertised_tool(
            "pinboard_dispatch",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "dispatch": {
                    "kind": "correction",
                    "receipt": {
                        "action_id": {"kind": "dispatch", "subject": fixture.brief.attempt_id},
                        "subject_revision": _as_str(dispatch_action["subject_revision"]),
                    },
                    "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                    "correction_history_id": return_history_id,
                    "brief_review": correction_dispatch_review(review_obj),
                    "review_id": "corr-review-1",
                    "environment": {
                        "schema": "pinboard-dispatch/v2",
                        "runtime": "codex",
                        "background": False,
                        "checkout": str(fixture.project),
                        "branch": fixture.brief.branch,
                        "starting_revision": fixture.brief.base_revision,
                        "host_id": "test-host",
                        "fresh_context": True,
                        "lease_ttl_seconds": 1800,
                        "permissions": ["repository-read", "repository-write"],
                    },
                    "prompt": None,
                },
            },
        )
        self.assertEqual("ready", dispatched["status"], dispatched)
        ctx = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
        assert isinstance(ctx, query_models.NonterminalAttemptContextFacts)
        self.assertIsNotNone(ctx.brief_review_binding)
        assert ctx.brief_review_binding is not None
        self.assertEqual(work_models.BriefReviewBindingKind.DIRECT, ctx.brief_review_binding.binding_kind)
        self.assertEqual(ctx.brief_artifact_ref_id, ctx.brief_review_binding.reviewed_brief_artifact_ref_id)
        # Bound artifact decodes as plain WorkBriefReview!
        state = fixture.store.validated_snapshot()
        ref_by_id = {ref.artifact_ref_id: ref for ref in state.artifact_references}
        bound_ref = ref_by_id[ctx.brief_review_binding.review_artifact_ref_id]
        decoded = work_briefs.decode_work_brief_review((fixture.work / bound_ref.selector).read_bytes())
        self.assertIsInstance(decoded, work_brief_models.WorkBriefReview)

    def test_v18_to_v19_migration_carries_migrated_correction_across_refresh_base(self) -> None:
        """v18 brief_v1 with only CorrectionSourceReview -> refresh-base -> brief_v2 -> migrate -> accept -> validate -> export."""
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        initial_state = fixture.store.validated_snapshot()
        attempt_id = AttemptId(fixture.brief.attempt_id)
        brief_v1_ref_id = initial_state.lifecycle.attempts[0].brief_artifact_ref_id
        plain_review_ref_id = initial_state.lifecycle.brief_review_bindings[0].review_artifact_ref_id
        snap_ctx = fixture.store.read_candidate_snapshot_context(attempt_id)
        assert snap_ctx is not None

        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": fixture.candidate_revision},
            reviewer_task_id="reviewer-initial",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated_migrated_carry.txt",
            target_content="unrelated\n",
        )
        self.assertEqual(
            "committed",
            _run_refresh_base(
                fixture,
                new_base_revision=new_base,
                candidate=new_cand,
                prior_candidate_review_ref_id=prior_ref,
            )["status"],
        )
        _, delta_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "merge-delta", "candidate_revision": new_cand, "prior_candidate_review_ref_id": prior_ref},
            reviewer_task_id="reviewer-delta",
        )
        self.assertEqual("recorded", delta_ready["status"], delta_ready)

        # Publish CorrectionSourceReview for brief_v1 only, then downgrade to v18 and remove plain WorkBriefReview.
        corr_bytes = canonical_correction_source_review_bytes(
            _make_correction_source_review(fixture.brief, snap_ctx.reference, "Fix issue on brief v1.")
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        corr_pub = ArtifactRepository(roots).publish(
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"{attempt_id}-brief-review-{'b' * 64}",
                1,
                ".json",
                corr_bytes,
            )
        )
        assert isinstance(corr_pub, ArtifactPublication)
        accepted_corr = fixture.store.accept_artifact_reference(
            roots.work_root,
            corr_pub.reference,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
        )
        assert not isinstance(accepted_corr, DecisionFailure)

        refreshed_state = fixture.store.validated_snapshot()
        brief_v2_ref_id = refreshed_state.lifecycle.attempts[0].brief_artifact_ref_id
        self.assertNotEqual(brief_v1_ref_id, brief_v2_ref_id)

        db_path = fixture.work / "state.sqlite3"
        downgrade_to_v18(db_path)
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("DELETE FROM artifact_ownership WHERE artifact_ref_id = ?", (int(plain_review_ref_id),))
            connection.execute("DELETE FROM artifact_refs WHERE artifact_ref_id = ?", (int(plain_review_ref_id),))

        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(19, applied.resulting_version)
        advance_v19_to_current(db_path)

        migrated_state = SQLiteWorkStore(db_path).validated_snapshot()
        bindings_by_brief = {b.brief_artifact_ref_id: b for b in migrated_state.lifecycle.brief_review_bindings}
        self.assertEqual(
            work_models.BriefReviewBindingKind.MIGRATED_CORRECTION, bindings_by_brief[brief_v1_ref_id].binding_kind
        )
        self.assertEqual(brief_v1_ref_id, bindings_by_brief[brief_v1_ref_id].reviewed_brief_artifact_ref_id)
        self.assertEqual(
            work_models.BriefReviewBindingKind.MIGRATED_CORRECTION, bindings_by_brief[brief_v2_ref_id].binding_kind
        )
        self.assertEqual(brief_v1_ref_id, bindings_by_brief[brief_v2_ref_id].reviewed_brief_artifact_ref_id)
        self.assertEqual(
            accepted_corr.reference.artifact_ref_id, bindings_by_brief[brief_v2_ref_id].review_artifact_ref_id
        )

        self.assertIn("accept-checkpoint", _discover_project_action_kinds(fixture))
        self.assertIn("accept-checkpoint", _attempt_legal_action_kinds(fixture))
        accepted = _project_transition(
            fixture,
            "accept-checkpoint",
            fixture.brief.attempt_id,
            {
                "checkpoint": fixture.brief.checkpoint.checkpoint_id,
                "candidate": new_cand,
                "evidence": "Accepted checkpoint with carried migrated-correction binding.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v12", self.run_json_cli(*fixture.common, "export")["schema"])

    def test_migrated_correction_attempt_supports_refresh_base_validate_and_export(self) -> None:
        """Migrated MIGRATED_CORRECTION attempt runs refresh-base followed by validate and export."""
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        initial_state = fixture.store.validated_snapshot()
        attempt_id = AttemptId(fixture.brief.attempt_id)
        brief_v1_ref_id = initial_state.lifecycle.attempts[0].brief_artifact_ref_id
        plain_review_ref_id = initial_state.lifecycle.brief_review_bindings[0].review_artifact_ref_id
        snap_ctx = fixture.store.read_candidate_snapshot_context(attempt_id)
        assert snap_ctx is not None

        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": fixture.candidate_revision},
            reviewer_task_id="reviewer-initial",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])

        corr_bytes = canonical_correction_source_review_bytes(
            _make_correction_source_review(fixture.brief, snap_ctx.reference, "Fix issue before v19 refresh.")
        )
        roots = resolve_durable_roots(fixture.project, fixture.work)
        corr_pub = ArtifactRepository(roots).publish(
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                f"{attempt_id}-brief-review-{'c' * 64}",
                1,
                ".json",
                corr_bytes,
            )
        )
        assert isinstance(corr_pub, ArtifactPublication)
        accepted_corr = fixture.store.accept_artifact_reference(
            roots.work_root,
            corr_pub.reference,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
        )
        assert not isinstance(accepted_corr, DecisionFailure)

        db_path = fixture.work / "state.sqlite3"
        downgrade_to_v18(db_path)
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("DELETE FROM artifact_ownership WHERE artifact_ref_id = ?", (int(plain_review_ref_id),))
            connection.execute("DELETE FROM artifact_refs WHERE artifact_ref_id = ?", (int(plain_review_ref_id),))

        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied

        advance_v19_to_current(db_path)
        pre_refresh_state = SQLiteWorkStore(db_path).validated_snapshot()
        self.assertEqual(1, len(pre_refresh_state.lifecycle.brief_review_bindings))
        self.assertEqual(
            work_models.BriefReviewBindingKind.MIGRATED_CORRECTION,
            pre_refresh_state.lifecycle.brief_review_bindings[0].binding_kind,
        )

        # Now run refresh-base on the migrated MIGRATED_CORRECTION attempt.
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated_v19_refresh.txt",
            target_content="unrelated\n",
        )
        refreshed = _run_refresh_base(
            fixture,
            new_base_revision=new_base,
            candidate=new_cand,
            prior_candidate_review_ref_id=prior_ref,
        )
        self.assertEqual("committed", refreshed["status"], refreshed)

        post_refresh_state = SQLiteWorkStore(db_path).validated_snapshot()
        brief_v2_ref_id = post_refresh_state.lifecycle.attempts[0].brief_artifact_ref_id
        self.assertNotEqual(brief_v1_ref_id, brief_v2_ref_id)
        bindings_by_brief = {b.brief_artifact_ref_id: b for b in post_refresh_state.lifecycle.brief_review_bindings}
        self.assertEqual(
            work_models.BriefReviewBindingKind.MIGRATED_CORRECTION, bindings_by_brief[brief_v2_ref_id].binding_kind
        )
        self.assertEqual(brief_v1_ref_id, bindings_by_brief[brief_v2_ref_id].reviewed_brief_artifact_ref_id)
        self.assertEqual(
            accepted_corr.reference.artifact_ref_id, bindings_by_brief[brief_v2_ref_id].review_artifact_ref_id
        )

        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        self.assertEqual("pinboard-project-export/v12", self.run_json_cli(*fixture.common, "export")["schema"])
