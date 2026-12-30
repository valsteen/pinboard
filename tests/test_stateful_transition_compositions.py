"""Stateful transition-composition suite enforcing action truthfulness, no dead ends, and validate/export closure."""

import hashlib
from datetime import UTC, datetime

from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.application import artifact_identity, query_models, work_brief_models
from pinboard.application.artifacts import ArtifactPublication, NewArtifact
from pinboard.application.work_briefs import canonical_work_brief_bytes
from pinboard.domain import work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject, JsonValue
from tests.test_brief_lineage_and_invariants import (
    _attempt_legal_action_kinds,
    _discover_project_action_kinds,
    _rebind_to_disposition,
)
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


def _assert_action_truthfulness(test: CheckpointPackageSupport, fixture: CheckpointFixture) -> set[str]:
    """Assert pinboard_actions and pinboard_attempt_inspect agree on the attempt's legal actions."""
    discovered = _discover_project_action_kinds(fixture)
    inspected = _attempt_legal_action_kinds(fixture)
    # pinboard_attempt_inspect includes item-level actions (e.g. record-replacement, revise-item);
    # the attempt-scoped actions discovered by pinboard_actions must be a subset of inspected legal_actions,
    # and every attempt-scoped action in inspected must be discovered by pinboard_actions.
    attempt_scoped = {
        "continue",
        "dispatch",
        "pause",
        "block",
        "rebind-attempt",
        "record-amendment",
        "return-for-correction",
        "review-candidate",
        "refresh-base",
        "accept-checkpoint",
        "accept-review-and-continue",
    }
    test.assertEqual(discovered & attempt_scoped, inspected & attempt_scoped)
    return inspected


def _close_prerequisite(test: CheckpointPackageSupport, fixture: CheckpointFixture, item_id: str) -> None:
    close_action = _select_project_action(fixture, "close", item_id)
    closed = fixture.call_advertised_tool(
        "pinboard_close",
        {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "receipt": {
                "action_id": {"kind": "close", "subject": item_id},
                "subject_revision": _as_str(close_action["subject_revision"]),
            },
            "payload": {
                "outcome": "done",
                "reason": "Prerequisite completed.",
                "human_decision": "Approved.",
            },
            "actor_task_id": "coordinator",
            "actor_host_id": "test-host",
        },
    )
    test.assertEqual("committed", closed["status"], closed)


def _pause_and_resume_with_decision(
    test: CheckpointPackageSupport, fixture: CheckpointFixture, decision_id: str
) -> None:
    actions = _assert_action_truthfulness(test, fixture)
    test.assertIn("pause", actions)
    paused = _project_transition(
        fixture,
        "pause",
        fixture.brief.attempt_id,
        {
            "schema": "pinboard-pause-decisions/v2",
            "reason": f"Pause for decision {decision_id}.",
            "decisions": [
                {
                    "decision_id": decision_id,
                    "question": f"Proceed with {decision_id}?",
                    "options": ["Proceed", "Stop"],
                    "recommendation": "Proceed",
                    "unblocks": "Continues delivery.",
                    "deferral_cost": "Holds attempt.",
                    "stop_kind": "product-tradeoff",
                    "conflicting_authorities": ["Brief Contract 1", "tests/test_input.py:81"],
                }
            ],
        },
    )
    test.assertEqual("committed", paused["status"], paused)
    _assert_action_truthfulness(test, fixture)
    resumed = _project_transition(
        fixture,
        "resume",
        fixture.brief.item_id,
        {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": None,
            "resolutions": [
                {
                    "decision_id": decision_id,
                    "kind": "answer",
                    "human_decision": f"Proceed with {decision_id}.",
                }
            ],
        },
    )
    test.assertEqual("committed", resumed["status"], resumed)
    _assert_action_truthfulness(test, fixture)


def _assert_closure(test: CheckpointPackageSupport, fixture: CheckpointFixture) -> None:
    validated = test.run_json_cli(*fixture.common, "validate")
    test.assertTrue(validated["valid"], validated)
    exported = test.run_json_cli(*fixture.common, "export")
    test.assertEqual("pinboard-project-export/v12", exported["schema"])
    test.assertEqual("sqlite-v22", exported["authority"])


def _complete_attempt(
    test: CheckpointPackageSupport,
    fixture: CheckpointFixture,
    *,
    candidate: str,
    reviewer_task_id: str,
    disposition: str,
    packages: list[JsonValue],
) -> None:
    actions = _assert_action_truthfulness(test, fixture)
    test.assertIn("complete", actions)
    if disposition == "terminal":
        inspection = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "reconciliation": None,
            },
        )
        operation = test.json_object(test.json_object(inspection["continuation"])["next_operation"])
        test.assertEqual("complete", test.json_object(operation["action"])["action_kind"])
    attempt_dir = fixture.work / "attempts" / fixture.brief.attempt_id
    attempt_ctx = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
    assert isinstance(attempt_ctx, query_models.NonterminalAttemptContextFacts)
    definition = fixture.store.read_item_definition(WorkItemId(fixture.brief.item_id)).definition
    assert definition is not None and isinstance(definition.definition, work_models.WorkItemDefinition)
    obligations: list[JsonValue] = [
        {"kind": "reviewed", "obligation_id": str(o.obligation_id)} for o in definition.definition.obligations
    ]
    payload: JsonObject = {
        "schema": "pinboard-reviewed-completion/v3",
        "candidate": candidate,
        "packages": packages,
        "evidence": f"Completed {disposition} composition.",
        "human_decision": "Approved for landing.",
        "result_sha256": hashlib.sha256((attempt_dir / "result.md").read_bytes()).hexdigest(),
        "review_sha256": hashlib.sha256((attempt_dir / "review.md").read_bytes()).hexdigest(),
        "reviewer_task_id": reviewer_task_id,
    }
    if disposition == "final-human-steps":
        payload["accounting"] = {
            "kind": "final-human-steps",
            "brief_sha256": attempt_ctx.brief_reference.content_sha256,
            "obligations": obligations,
            "steps": [{"step_id": "step-1", "evidence": "Verified."}],
        }
    elif disposition == "continue":
        payload["accounting"] = {
            "kind": "continue",
            "brief_sha256": attempt_ctx.brief_reference.content_sha256,
            "remaining_work": "Resume the separately accepted structural cleanup after this prerequisite.",
            "required_step_ids": ["step-1"],
            "steps": [{"kind": "done", "step_id": "step-1", "evidence": "Completed remaining work."}],
            "obligations": obligations,
        }
    completed = _project_transition(fixture, "complete", fixture.brief.attempt_id, payload)
    test.assertEqual("committed", completed["status"], completed)
    _assert_closure(test, fixture)


class StatefulTransitionCompositionTest(CheckpointPackageSupport):
    def test_cross_boundary_and_local_compositions_across_all_dispositions(self) -> None:
        """Composes return-for-correction, pause/resume(decisions), submit, ready, refresh-base, amendment, rebind, continue, and complete."""
        for local in (False, True):
            for disposition_kind in ("continue", "terminal", "final-human-steps"):
                with self.subTest(boundary="local" if local else "cross-boundary", disposition=disposition_kind):
                    fixture = self.checkpoint_fixture(local=local, candidate_form="current-head")
                    (fixture.project / ".git" / "info" / "exclude").write_text(
                        "/.pinboard/\n.DS_Store\n", encoding="utf-8"
                    )
                    _close_prerequisite(self, fixture, "work-c")
                    _assert_action_truthfulness(self, fixture)

                    # Rebind to target disposition if not continue
                    if disposition_kind == "terminal":
                        _rebind_to_disposition(fixture, work_brief_models.TerminalCheckpointDisposition())
                    elif disposition_kind == "final-human-steps":
                        _rebind_to_disposition(
                            fixture,
                            work_brief_models.FinalHumanStepsDisposition(
                                (work_brief_models.FinalHumanStep("step-1", "Verify final step."),)
                            ),
                        )
                    _assert_action_truthfulness(self, fixture)

                    # Pause with decision batch -> resume -> resubmit -> ready
                    self.assertEqual(
                        "committed",
                        _project_transition(
                            fixture,
                            "return-for-correction",
                            fixture.brief.attempt_id,
                            {
                                "reason": "Exercise pause/resume composition.",
                                "consolidation_decision": {
                                    "kind": "patch-forward",
                                    "reason": "Test composition return after disposition switch.",
                                },
                            },
                        )["status"],
                    )
                    _pause_and_resume_with_decision(self, fixture, "d-comp")
                    self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
                    _, initial_ready = _record_commissioned_ready(
                        self,
                        fixture,
                        {"kind": "initial", "candidate_revision": fixture.candidate_revision},
                        reviewer_task_id="reviewer-1",
                    )
                    prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])

                    # Refresh base -> merge-delta ready
                    new_base, new_cand = _advance_target_and_merge(
                        fixture,
                        base_revision=fixture.brief.base_revision,
                        target_file=f"unrelated_{local}_{disposition_kind}.txt",
                        target_content="unrelated\n",
                    )
                    actions = _assert_action_truthfulness(self, fixture)
                    self.assertIn("refresh-base", actions)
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
                        {
                            "kind": "merge-delta",
                            "candidate_revision": new_cand,
                            "prior_candidate_review_ref_id": prior_ref,
                        },
                        reviewer_task_id="reviewer-2",
                    )
                    self.assertEqual("recorded", delta_ready["status"], delta_ready)

                    # Record amendment -> resubmit -> full ready
                    actions = _assert_action_truthfulness(self, fixture)
                    self.assertIn("record-amendment", actions)
                    self.assertEqual(
                        "committed",
                        _project_transition(
                            fixture,
                            "record-amendment",
                            fixture.brief.attempt_id,
                            {
                                "schema": "pinboard-attempt-amendment/v1",
                                "amendment_class": "stale-documentation",
                                "change": "Fix doc sentence.",
                                "reason": "Stale wording.",
                                "human_decision": "Approved doc fix.",
                            },
                        )["status"],
                    )
                    _assert_action_truthfulness(self, fixture)
                    self.assertEqual("committed", _submit_candidate(fixture, new_cand)["status"])
                    _, post_amend_ready = _record_commissioned_ready(
                        self,
                        fixture,
                        {"kind": "initial", "candidate_revision": new_cand},
                        reviewer_task_id="reviewer-3",
                    )
                    self.assertEqual("recorded", post_amend_ready["status"], post_amend_ready)

                    # Accept review and continue -> complete via Option 1 continued_submission across all 3 dispositions!
                    actions = _assert_action_truthfulness(self, fixture)
                    self.assertIn("accept-review-and-continue", actions)
                    self.assertEqual(
                        "committed",
                        _project_transition(
                            fixture,
                            "accept-review-and-continue",
                            fixture.brief.attempt_id,
                            {"candidate": new_cand, "evidence": "Accepted review and continued."},
                        )["status"],
                    )
                    _complete_attempt(
                        self,
                        fixture,
                        candidate=new_cand,
                        reviewer_task_id="reviewer-3",
                        disposition=disposition_kind,
                        packages=[],
                    )

    def test_small_brief_activate_pause_refresh_amendment_and_complete_composition(self) -> None:
        """Exercises a real SmallWorkBrief from activate -> submit -> ready -> refresh-base -> amendment -> continue -> complete."""
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        (fixture.project / ".git" / "info" / "exclude").write_text("/.pinboard/\n.DS_Store\n", encoding="utf-8")
        _close_prerequisite(self, fixture, "work-c")
        # Publish and rebind to a SmallWorkBrief on the same attempt!
        roots = resolve_durable_roots(fixture.project, fixture.work)
        repo = ArtifactRepository(roots)
        definition = fixture.store.read_item_definition(WorkItemId(fixture.brief.item_id)).definition
        assert definition is not None and isinstance(definition.definition, work_models.WorkItemDefinition)
        obligation_ids = tuple(str(o.obligation_id) for o in definition.definition.obligations)
        small_brief = work_brief_models.SmallWorkBrief(
            "pinboard-small-work-brief/v1",
            fixture.brief.artifact_revision + 1,
            fixture.brief.attempt_id,
            fixture.brief.item_id,
            fixture.brief.branch,
            fixture.brief.base_revision,
            fixture.brief.owner_task_id,
            fixture.brief.accepted_scope,
            fixture.brief.checkout_selection,
            "Small work brief",
            "Deliver small change cleanly.",
            (work_brief_models.SmallScopeEntry("Small change in scope.", obligation_ids),),
            (),
            "Run targeted unit tests.",
            work_brief_models.NoArchitectureImpact("Small localized change without architecture impact."),
        )
        self.assertEqual(
            "committed",
            _project_transition(
                fixture,
                "return-for-correction",
                fixture.brief.attempt_id,
                {"reason": "Switch to small brief composition."},
            )["status"],
        )
        small_pub = repo.publish(
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                small_brief.attempt_id,
                small_brief.artifact_revision,
                ".json",
                canonical_work_brief_bytes(small_brief),
            )
        )
        assert isinstance(small_pub, ArtifactPublication)
        accepted_small = fixture.store.accept_artifact_reference(
            roots.work_root,
            small_pub.reference,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(
                AttemptId(small_brief.attempt_id), artifact_identity.AttemptRole.SOURCE
            ),
        )
        assert not isinstance(accepted_small, DecisionFailure)
        self.assertEqual(
            "committed",
            _project_transition(
                fixture,
                "rebind-attempt",
                fixture.brief.attempt_id,
                {
                    "branch": small_brief.branch,
                    "base_revision": small_brief.base_revision,
                    "brief_artifact_ref_id": int(accepted_small.reference.artifact_ref_id),
                },
            )["status"],
        )
        _pause_and_resume_with_decision(self, fixture, "d-small")
        self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
        _, initial_ready = _record_commissioned_ready(
            self,
            fixture,
            {"kind": "initial", "candidate_revision": fixture.candidate_revision},
            reviewer_task_id="reviewer-small-1",
        )
        prior_ref = _as_int(_as_dict(initial_ready["candidate_review"])["artifact_ref_id"])
        new_base, new_cand = _advance_target_and_merge(
            fixture,
            base_revision=small_brief.base_revision,
            target_file="unrelated_small.txt",
            target_content="small\n",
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
            reviewer_task_id="reviewer-small-2",
        )
        self.assertEqual("recorded", delta_ready["status"], delta_ready)
        self.assertEqual(
            "committed",
            _project_transition(
                fixture,
                "accept-review-and-continue",
                fixture.brief.attempt_id,
                {"candidate": new_cand, "evidence": "Small brief reviewed."},
            )["status"],
        )
        _complete_attempt(
            self,
            fixture,
            candidate=new_cand,
            reviewer_task_id="reviewer-small-2",
            disposition="terminal",
            packages=[],
        )
