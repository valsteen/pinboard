"""A ready-reviewed candidate syncs onto a moved base through rebind without becoming a correction return."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime

import msgspec
from msgspec.structs import replace as struct_replace

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import artifact_identity, stored_state, work_brief_models
from pinboard.application.artifacts import NewArtifact
from pinboard.application.work_briefs import canonical_work_brief_bytes
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests import test_dispatch
from tests.artifact_support import write_revision
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.support import JsonObject
from tests.test_merge_delta_and_refresh_base import (
    _advance_target_and_merge,
    _create_orphan_commit,
    _git,
    _project_transition,
    _publish_brief,
    _rebind_brief,
    _record_commissioned_ready,
    _run_refresh_base,
    _submit_candidate,
)
from tests.test_small_item_route import small_work_a_brief
from tests.work_brief_support import ready_review

DRIFTED_AUTHORITY = "# Architecture\n\n## Contract\n\nTyped JSON is canonical at the new base.\n"
DRIFTED_SECTION = b"## Contract\n\nTyped JSON is canonical at the new base.\n"


def _reopened(fixture: CheckpointFixture) -> SQLiteWorkStore:
    return SQLiteWorkStore(fixture.work / "state.sqlite3")


def _attempt(fixture: CheckpointFixture) -> stored_state.StoredAttempt:
    return next(
        value
        for value in _reopened(fixture).validated_snapshot().lifecycle.attempts
        if value.attempt_id == AttemptId(fixture.brief.attempt_id)
    )


def _new_base_brief(brief: work_brief_models.WorkBrief, base: str, revision: int) -> work_brief_models.WorkBrief:
    """Keep the agreed work while the design-note freshness and any reviewed authority follow the new base."""

    checkpoint = brief.checkpoint
    if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        authority = checkpoint.reviewed_authorities[0]
        checkpoint = struct_replace(
            checkpoint,
            reviewed_authorities=(
                struct_replace(authority, reviewed_sha256=hashlib.sha256(DRIFTED_SECTION).hexdigest()),
                *checkpoint.reviewed_authorities[1:],
            ),
        )
    return struct_replace(
        brief,
        artifact_revision=revision,
        base_revision=base,
        scope=(*brief.scope, f"The design note was fresh at {base}."),
        checkpoint=checkpoint,
    )


class BaseSyncTest(CheckpointPackageSupport):
    def _store_brief(self, fixture: CheckpointFixture, brief: work_brief_models.AcceptedBrief) -> int:
        """Accept brief bytes that publication would already refuse, so the rebind owner decides."""

        roots = resolve_durable_roots(fixture.project, fixture.work)
        written = write_revision(
            roots,
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                brief.attempt_id,
                brief.artifact_revision,
                ".json",
                canonical_work_brief_bytes(brief),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            roots.work_root,
            written,
            datetime.now(UTC),
            ownership=artifact_identity.AttemptMembership(
                AttemptId(brief.attempt_id), artifact_identity.AttemptRole.SOURCE
            ),
        )
        assert not isinstance(accepted, DecisionFailure)
        return int(accepted.reference.artifact_ref_id)

    def _assert_refused(self, fixture: CheckpointFixture, replacement: work_brief_models.AcceptedBrief) -> JsonObject:
        reference = self._store_brief(fixture, replacement)
        before = _reopened(fixture).validated_snapshot()
        rejected = _project_transition(
            fixture,
            "rebind-attempt",
            fixture.brief.attempt_id,
            {
                "branch": replacement.branch,
                "base_revision": replacement.base_revision,
                "brief_artifact_ref_id": reference,
            },
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual("unchanged", rejected["effect"], rejected)
        self.assertEqual(before, _reopened(fixture).validated_snapshot())
        return rejected

    def _record_ready(self, fixture: CheckpointFixture, candidate: str) -> int:
        _, recorded = _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": candidate})
        reference = self.json_object(recorded["candidate_review"])["artifact_ref_id"]
        assert isinstance(reference, int)
        return reference

    def test_ready_candidate_syncs_past_authority_drift_without_a_correction_return(self) -> None:
        fixture = self.checkpoint_fixture(
            candidate_form="current-head", checkout_selection=work_models.CheckoutSelection.ISOLATED
        )
        attempt_id = AttemptId(fixture.brief.attempt_id)
        self.return_for_correction(fixture, "One real finding.", "defect")
        candidate = self.submit_review(fixture, "Corrected", "correction-worker")
        prior_review = self._record_ready(fixture, candidate)
        new_base, merged = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="architecture.md",
            target_content=DRIFTED_AUTHORITY,
        )
        refused = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=merged, prior_candidate_review_ref_id=prior_review
        )
        self.assertEqual("rejected", refused["status"], refused)
        self.assertNotIn("return-for-correction", str(refused["message"]))
        self.assertIn("rebind-attempt from review", str(refused["message"]))
        generation = _reopened(fixture).validated_snapshot().authority.attempt_counters[0].generation_high_water

        replacement = _new_base_brief(fixture.brief, new_base, 2)
        rebound = _rebind_brief(fixture, replacement)

        self.assertEqual("committed", rebound["status"], rebound)
        self.assertEqual(
            {
                "kind": "base-advance",
                "source": "rebind-attempt",
                "previous_base_revision": fixture.brief.base_revision,
                "accepted_base_revision": new_base,
            },
            rebound["base_advance"],
        )
        reloaded = _reopened(fixture)
        snapshot = reloaded.validated_snapshot()
        attempt = _attempt(fixture)
        self.assertEqual(
            (work_models.AttemptState.ACTIVE, None, None, new_base),
            (attempt.state, attempt.candidate_revision, attempt.candidate_recorded_at, attempt.base_revision),
        )
        item = next(value for value in snapshot.lifecycle.work_items if value.item_id == WorkItemId("work-a"))
        self.assertEqual(stored_state.StoredWorkItemState.ACTIVE, item.state)
        self.assertEqual(generation + 1, snapshot.authority.attempt_counters[0].generation_high_water)
        receipt = snapshot.transition_receipts[-1]
        self.assertEqual("pinboard-rebind-attempt/v1", receipt.input_schema)
        self.assertEqual(candidate, msgspec.json.decode(bytes(receipt.outcome_payload))["candidate"])
        self.assertEqual(1, reloaded.read_correction_return_count(attempt_id))

        fixture = self._dispatch_reviewed(fixture, replacement)
        self.assertEqual("committed", _submit_candidate(fixture, merged)["status"])
        self.assertEqual("review", _attempt(fixture).state.value)
        job, recorded = _record_commissioned_ready(self, fixture, {"kind": "initial", "candidate_revision": merged})
        self.assertEqual("initial", self.json_object(job["review_round"])["kind"])
        self.assertEqual("ready-reviewed", self.json_object(recorded["merge_readiness"])["kind"])
        self.assertEqual(1, _reopened(fixture).read_correction_return_count(attempt_id))

    def test_refused_return_of_a_ready_candidate_names_the_base_sync_alternative(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        owner: JsonObject = {"kind": "consolidate", "target_owner": "src/parser.py", "seam": "Parse input."}
        first = self.return_for_correction(fixture, "First finding.", "first", consolidation_decision=owner)
        candidate = self.submit_review(fixture, "Corrected", "first-correction")
        self._record_ready(fixture, candidate)
        before = _reopened(fixture).validated_snapshot()
        refused = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}"),
            {"reason": "The target moved.", "consolidation_decision": owner},
        )
        self.assertEqual("rejected", refused["status"], refused)
        self.assertIn("rebind-attempt from review", str(refused["message"]))
        observed = [
            (fact["field"], fact["value"]) for fact in map(self.json_object, self.json_array(refused["observed"]))
        ]
        self.assertEqual(
            [
                ("return_kind", "defect-return"),
                ("checkpoint_return_number", 2),
                ("repeated_consolidation_owner", "src/parser.py"),
                ("candidate_ready_reviewed", True),
                ("escalation_trigger", "same-consolidation-owner"),
                ("round_number", 1),
                ("round_history_id", first),
                ("round_reason_headline", "First finding."),
                ("round_consolidation", "consolidate"),
                ("round_consolidation_owner", "src/parser.py"),
            ],
            observed,
        )
        self.assertEqual(before, _reopened(fixture).validated_snapshot())

    def _dispatch_reviewed(
        self, fixture: CheckpointFixture, replacement: work_brief_models.WorkBrief
    ) -> CheckpointFixture:
        """Launch under a fresh brief review: the earlier review does not carry across a base sync."""

        def dispatch(leaf: JsonObject) -> JsonObject:
            action = self.native_actions(fixture, "dispatch", replacement.attempt_id)
            environment = struct_replace(
                test_dispatch.DispatchTest().environment(fixture.project),
                starting_revision=replacement.base_revision,
                branch=replacement.branch,
            )
            return fixture.call_advertised_tool(
                mcp_server.DISPATCH_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "dispatch": {
                        "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                        "checkpoint_id": replacement.checkpoint.checkpoint_id,
                        "environment": msgspec.to_builtins(
                            environment, enc_hook=test_dispatch.dispatch_environment_enc_hook
                        ),
                        "prompt": None,
                        **leaf,
                    },
                },
            )

        unreviewed = dispatch({"kind": "ordinary"})
        self.assertEqual("rejected", unreviewed["status"], unreviewed)
        reviewed = dispatch(
            {
                "kind": "reviewed",
                "brief_review": msgspec.json.decode(ready_review(replacement)),
                "review_id": "new-base-review",
            }
        )
        self.assertEqual("ready", reviewed["status"], reviewed)
        return fixture

    def test_changed_agreed_work_or_unproven_facts_leave_the_review_unchanged(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        new_base, _ = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="architecture.md",
            target_content=DRIFTED_AUTHORITY,
        )
        unreviewed = self._assert_refused(fixture, _new_base_brief(fixture.brief, new_base, 2))
        self.assertIn("No current ready candidate review", str(unreviewed["message"]))
        self._record_ready(fixture, fixture.candidate_revision)

        def changed(revision: int) -> work_brief_models.WorkBrief:
            return _new_base_brief(fixture.brief, new_base, revision)

        def local(revision: int) -> work_brief_models.WorkBrief:
            return struct_replace(self.local_brief(fixture.project), artifact_revision=revision, base_revision=new_base)

        disposition = fixture.brief.checkpoint.disposition
        assert isinstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        remaining = disposition.remaining_work
        criterion = work_brief_models.AcceptanceCriterion(2, "A new requirement.")
        cases: tuple[tuple[str, Callable[[int], work_brief_models.CurrentBrief]], ...] = (
            (
                "checkpoint.acceptance_criteria",
                lambda revision: struct_replace(
                    changed(revision),
                    checkpoint=struct_replace(
                        changed(revision).checkpoint,
                        acceptance_criteria=(*fixture.brief.checkpoint.acceptance_criteria, criterion),
                    ),
                ),
            ),
            (
                "checkpoint.checkpoint_id",
                lambda revision: struct_replace(
                    changed(revision), checkpoint=struct_replace(changed(revision).checkpoint, checkpoint_id="next")
                ),
            ),
            (
                "checkpoint.disposition",
                lambda revision: struct_replace(
                    changed(revision),
                    checkpoint=struct_replace(
                        changed(revision).checkpoint, disposition=work_brief_models.TerminalCheckpointDisposition()
                    ),
                ),
            ),
            (
                "brief kind",
                lambda revision: struct_replace(
                    small_work_a_brief(fixture.brief.accepted_scope.digest),
                    artifact_revision=revision,
                    base_revision=new_base,
                ),
            ),
            ("outcome", lambda revision: struct_replace(changed(revision), outcome="A different outcome.")),
            (
                "checkpoint.outcome_description",
                lambda revision: struct_replace(
                    changed(revision),
                    checkpoint=struct_replace(changed(revision).checkpoint, outcome_description="A different result."),
                ),
            ),
            (
                "checkpoint.deferrals",
                lambda revision: struct_replace(
                    changed(revision), checkpoint=struct_replace(changed(revision).checkpoint, deferrals=())
                ),
            ),
            (
                "exclusions",
                lambda revision: struct_replace(
                    changed(revision),
                    exclusions=(work_brief_models.CheckpointPhasing(work_brief_models.RemainingWork(remaining)),),
                ),
            ),
            (
                "accepted_scope",
                lambda revision: struct_replace(
                    changed(revision), accepted_scope=work_brief_models.AcceptedScope(1, "b" * 64)
                ),
            ),
            (
                "obligation_correspondence",
                lambda revision: struct_replace(
                    changed(revision),
                    obligation_correspondence=(
                        struct_replace(fixture.brief.obligation_correspondence[0], obligation_id="other-obligation"),
                        *fixture.brief.obligation_correspondence[1:],
                    ),
                ),
            ),
            ("checkpoint.boundary", local),
        )
        for revision, (field, build) in enumerate(cases, start=3):
            with self.subTest(field=field):
                refused = self._assert_refused(fixture, build(revision))
                self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
                changes = {fact["value"] for fact in map(self.json_object, self.json_array(refused["observed"]))}
                self.assertIn(field, changes)
        unmoved = struct_replace(fixture.brief, artifact_revision=20)
        self.assertIn("no base move to sync", str(self._assert_refused(fixture, unmoved)["message"]))
        # The ready record binds review.md as it was reviewed; later findings withdraw the proof.
        (fixture.work / "attempts" / fixture.brief.attempt_id / "review.md").write_text(
            "A later finding.\n", encoding="utf-8"
        )
        stale = self._assert_refused(fixture, changed(21))
        self.assertIn("No current ready candidate review", str(stale["message"]))

    def _assert_refresh_refused(
        self, fixture: CheckpointFixture, new_base: str, candidate: str, cause: str, *, names_base_sync: bool
    ) -> None:
        prior_review = self._record_ready(fixture, fixture.candidate_revision)
        before = _reopened(fixture).validated_snapshot()
        refused = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior_review
        )
        self.assertEqual("rejected", refused["status"], refused)
        message = str(refused["message"])
        self.assertIn(cause, message)
        self.assertNotIn("return-for-correction", message)
        self.assertEqual(names_base_sync, "rebind-attempt from review" in message, message)
        self.assertEqual(before, _reopened(fixture).validated_snapshot())

    def test_refresh_refusals_name_base_sync_only_when_it_is_the_recovery(self) -> None:
        with self.subTest("divergent target"):
            fixture = self.checkpoint_fixture(candidate_form="current-head")
            divergent = _create_orphan_commit(fixture.project, "rewritten-target", "target.txt")
            self._assert_refresh_refused(
                fixture, divergent, fixture.candidate_revision, "does not descend from", names_base_sync=True
            )
        with self.subTest("unfetched target"):
            fixture = self.checkpoint_fixture(candidate_form="current-head")
            self._assert_refresh_refused(
                fixture, "1" * 40, fixture.candidate_revision, "Fetch the target", names_base_sync=False
            )
        with self.subTest("missing current base object"):
            fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", accepted_base="1" * 40)
            self._assert_refresh_refused(
                fixture,
                fixture.candidate_revision,
                fixture.candidate_revision,
                f"current base commit '{'1' * 40}' is missing",
                names_base_sync=True,
            )
        for form, names_base_sync in (("working-tree", True), ("current-head", False)):
            with self.subTest("uncommitted changes", form=form):
                fixture = self.checkpoint_fixture(local=True, candidate_form=form)
                head = _git(fixture.project, "rev-parse", "HEAD")
                new_base = _git(
                    fixture.project, "commit-tree", "HEAD^{tree}", "-p", fixture.brief.base_revision, "-m", "Target"
                )
                (fixture.project / "tracked.txt").write_text("uncommitted\n", encoding="utf-8")
                self._assert_refresh_refused(
                    fixture, new_base, head, "requires a clean working tree", names_base_sync=names_base_sync
                )
        with self.subTest("invalid brief review"):
            fixture = self.checkpoint_fixture(candidate_form="current-head", review_condition="malformed")
            new_base, merged = _advance_target_and_merge(
                fixture, base_revision=fixture.brief.base_revision, target_file="target.txt", target_content="target\n"
            )
            self._assert_refresh_refused(
                fixture, new_base, merged, "The prior ready brief review is invalid", names_base_sync=True
            )
        with self.subTest("next brief revision taken"):
            fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
            new_base, merged = _advance_target_and_merge(
                fixture, base_revision=fixture.brief.base_revision, target_file="target.txt", target_content="target\n"
            )
            _publish_brief(fixture, _new_base_brief(fixture.brief, new_base, 2))
            self._assert_refresh_refused(
                fixture, new_base, merged, "already exists with different bytes", names_base_sync=True
            )

    def test_unresolved_new_base_and_unknown_reviewed_base_have_separate_recoveries(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        self._record_ready(fixture, fixture.candidate_revision)
        unfetched = str(self._assert_refused(fixture, _new_base_brief(fixture.brief, "1" * 40, 2))["message"])
        self.assertIn(f"replacement base '{'1' * 40}' does not name a local commit", unfetched)
        self.assertNotIn("return-for-correction", unfetched)

        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", accepted_base="unbound-base")
        self._record_ready(fixture, fixture.candidate_revision)
        unknown = str(
            self._assert_refused(fixture, _new_base_brief(fixture.brief, fixture.candidate_revision, 2))["message"]
        )
        self.assertIn("accepted history does not establish it. Use return-for-correction", unknown)

    def test_ledger_facts_that_block_a_base_sync_are_named(self) -> None:
        blocked: tuple[tuple[str, Callable[[CheckpointFixture], JsonObject]], ...] = (
            (
                "does not name the exact current accepted definition",
                lambda fixture: self._revise(fixture, {"hypothesis": "A revised hypothesis."}),
            ),
            (
                "unresolved planned replacement by 'work-b'",
                lambda fixture: self.transition_result(
                    fixture,
                    self.project_action(fixture, "record-replacement:work-a"),
                    {
                        "schema": "pinboard-planned-replacement/v1",
                        "expected_relation_revision": 0,
                        "replacement_item": "work-b",
                        "replacement_cost": "One owner.",
                        "status": "current",
                        "recorded_by": "review-owner",
                    },
                ),
            ),
        )
        for cause, change in blocked:
            with self.subTest(cause=cause):
                fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
                self._record_ready(fixture, fixture.candidate_revision)
                action = self.project_action(fixture, f"rebind-attempt:{fixture.brief.attempt_id}")
                recorded = change(fixture)
                self.assertEqual("committed", recorded["status"], recorded)
                before = _reopened(fixture).validated_snapshot()
                refused = self.transition_result(
                    fixture,
                    action,
                    {"branch": fixture.brief.branch, "base_revision": "new-base", "brief_artifact_ref_id": 1},
                )
                self.assertEqual("rejected", refused["status"], refused)
                self.assertIn(cause, str(refused["message"]))
                self.assertEqual(before, _reopened(fixture).validated_snapshot())

    def test_stale_subject_revision_refuses_a_base_sync(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head")
        self._record_ready(fixture, fixture.candidate_revision)
        action = self.project_action(fixture, f"rebind-attempt:{fixture.brief.attempt_id}")
        self.return_for_correction(fixture, "A finding first.", "stale")
        self.submit_review(fixture, "Corrected", "stale-worker")
        before = _reopened(fixture).validated_snapshot()
        refused = self.transition_result(
            fixture,
            action,
            {"branch": fixture.brief.branch, "base_revision": "new-base", "brief_artifact_ref_id": 1},
        )
        self.assertEqual("rejected", refused["status"], refused)
        self.assertIn("changed after this action was selected", str(refused["message"]))
        self.assertEqual(before, _reopened(fixture).validated_snapshot())

    def _revise(self, fixture: CheckpointFixture, changes: JsonObject) -> JsonObject:
        current = fixture.call_advertised_tool(
            mcp_server.ITEM_DEFINITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "current",
                    "item_id": "work-a",
                }
            },
        )
        return self.transition_result(
            fixture,
            self.project_action(fixture, "revise-item:work-a"),
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current["definition_revision"],
                "expected_digest": current["definition_digest"],
                "source_task": "human",
                "reason": "Keep the accepted work current.",
                "definition": {**self.json_object(current["definition"]), **changes},
            },
        )

    def test_small_candidate_syncs_with_reworded_statements_but_the_same_obligations(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        definition = fixture.store.validated_snapshot().lifecycle.definition_revisions[0].definition
        assert isinstance(definition, work_models.WorkItemDefinition) and definition.route_facts is not None
        route = self.json_object(msgspec.to_builtins(definition.route_facts))
        revised = self._revise(
            fixture, {"checkpoints": [], "route_facts": {**route, "size_class": "small", "declares_checkpoints": False}}
        )
        self.assertEqual("committed", revised["status"], revised)
        current = next(
            value
            for value in reversed(_reopened(fixture).validated_snapshot().lifecycle.definition_revisions)
            if value.item_id == WorkItemId("work-a")
        )
        small = struct_replace(
            small_work_a_brief(current.digest),
            artifact_revision=2,
            branch=fixture.brief.branch,
            base_revision=fixture.brief.base_revision,
            accepted_scope=work_brief_models.AcceptedScope(current.revision, current.digest),
            checkout_selection=fixture.brief.checkout_selection,
            exclusions=(),
        )
        self.assertEqual("committed", _rebind_brief(fixture, small)["status"])
        self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
        self._record_ready(fixture, fixture.candidate_revision)
        new_base, _ = _advance_target_and_merge(
            fixture, base_revision=small.base_revision, target_file="target.txt", target_content="target\n"
        )
        (entry, *rest) = small.scope
        reworded = struct_replace(
            small,
            artifact_revision=3,
            base_revision=new_base,
            scope=(struct_replace(entry, statement=f"Discharge it at {new_base}."), *rest),
            check="Run the new-base check.",
        )
        other_scope = (work_brief_models.SmallScopeEntry("Other work.", ("other-obligation",)),)
        for field, changed in (
            ("exclusions", struct_replace(reworded, artifact_revision=4, exclusions=("A new exclusion.",))),
            (
                "accepted_scope",
                struct_replace(
                    reworded, artifact_revision=5, accepted_scope=work_brief_models.AcceptedScope(9, "b" * 64)
                ),
            ),
            ("scope.obligations", struct_replace(reworded, artifact_revision=6, scope=other_scope)),
        ):
            with self.subTest(field=field):
                self.assertIn(f"changes {field}.", str(self._assert_refused(fixture, changed)["message"]))
        self.assertEqual("committed", _rebind_brief(fixture, reworded)["status"])
        self.assertEqual(work_models.AttemptState.ACTIVE, _attempt(fixture).state)

    def test_local_candidate_syncs_onto_a_divergent_target(self) -> None:
        fixture = self.checkpoint_fixture(local=True, base_files=(("seed.txt", "seed\n"),))
        project = fixture.project
        self._record_ready(fixture, fixture.candidate_revision)
        _git(project, "stash")
        _git(project, "checkout", "--orphan", "rewritten-target")
        _git(project, "commit", "-m", "Rewritten target")
        divergent = _git(project, "rev-parse", "HEAD")
        _git(project, "checkout", fixture.brief.branch)
        _git(project, "stash", "pop")

        rebound = _rebind_brief(fixture, _new_base_brief(fixture.brief, divergent, 2))

        self.assertEqual("committed", rebound["status"], rebound)
        self.assertEqual(
            (work_models.AttemptState.ACTIVE, divergent), (_attempt(fixture).state, _attempt(fixture).base_revision)
        )
        self.assertEqual(0, _reopened(fixture).read_correction_return_count(AttemptId(fixture.brief.attempt_id)))
        inspected = _reopened(fixture).read_item_status(WorkItemId("work-a"))
        assert inspected is not None and inspected.attempts[0].review_event is not None
        self.assertEqual(decision_models.ActionKind.SUBMIT_REVIEW, inspected.attempts[0].review_event.action_kind)
        self.assertTrue(inspected.attempts[0].review_event.rebound_since)
