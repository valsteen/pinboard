import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import msgspec

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    definition_compatibility,
    query_models,
    released_receipt_compatibility,
    stored_state,
    unblockers,
    work_brief_models,
)
from pinboard.application.actions import discover_current_actions
from pinboard.application.queries import (
    project_item_status,
    project_live_portfolio,
    project_portfolio,
    select_board_records,
    select_item_definition,
    select_item_definition_history,
    select_parallel_preview,
    select_resumed_review_operation,
)
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import (
    ActionId,
    AttemptId,
    HistoryId,
    HistorySubjectId,
    LeaseId,
    TaskId,
    WorkItemId,
)
from tests.decision_support import BOARD, discover_actions
from tests.domain_support import expect_success, held_unblocker
from tests.support import (
    SQLITE_DIGEST,
    SQLITE_NOW,
    LedgerOnlyStatusArtifacts,
    complete_sqlite_state,
    initialize_store,
    test_definition,
    with_definition_dependencies,
)
from tests.test_small_item_route import small_work_a_brief
from tests.work_brief_support import example_work_brief


class SQLiteQueriesTest(unittest.TestCase):
    def _store(self, state: stored_state.StoredWorkState | None = None) -> SQLiteWorkStore:
        project = Path(tempfile.mkdtemp()).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, state or complete_sqlite_state())
        return store

    def test_overview_and_parallel_preview_read_only_sqlite_state(self) -> None:
        store = self._store()

        state = store.validated_snapshot()
        overview = project_portfolio(state, SQLITE_NOW)
        self.assertEqual(
            ("intake-work", "work-a", "work-c", "zz-proposal-a"),
            tuple(item.item_id for item in overview),
        )
        self.assertIsNone(overview[0].source)
        self.assertIsNone(overview[0].notes)
        proposal = overview[-1]
        self.assertEqual((4, False, ("work-c",)), (proposal.position, proposal.eligible, proposal.depends_on))
        self.assertEqual("work-c", proposal.dependency_reasons[0].item_id)
        self.assertIn("Follow-up to work-c", proposal.dependency_reasons[0].reason)
        self.assertIsNotNone(proposal.proposal_origin)
        assert proposal.proposal_origin is not None
        self.assertEqual("source-task", proposal.proposal_origin.source_task_id)

    def test_overview_exposes_duplicate_contradiction_and_clarification_for_review(self) -> None:
        for relation in (
            work_models.DuplicateProposalRelation(WorkItemId("work-c")),
            work_models.ContradictionProposalRelation(WorkItemId("work-c")),
            work_models.ClarificationProposalRelation(),
        ):
            state = complete_sqlite_state()
            proposal = state.proposals.proposals[0]
            changed = replace(proposal, relation=relation)
            dependencies = tuple(
                value for value in state.lifecycle.dependencies if value.item_id != WorkItemId("zz-proposal-a")
            )
            state = with_definition_dependencies(state, WorkItemId("zz-proposal-a"), ())
            store = self._store(
                replace(
                    state,
                    lifecycle=replace(state.lifecycle, dependencies=dependencies),
                    proposals=replace(state.proposals, proposals=(changed,)),
                )
            )

            with self.subTest(relation=relation.kind.value):
                item = project_portfolio(store.validated_snapshot(), SQLITE_NOW)[-1]
                self.assertEqual((), item.depends_on)
                self.assertTrue(item.eligible)
                self.assertIsNotNone(item.proposal_origin)
                assert item.proposal_origin is not None
                self.assertEqual(relation.kind, item.proposal_origin.relation_kind)
                self.assertEqual(None if relation.work_item_id is None else "work-c", item.proposal_origin.related_item)

    def test_focused_overview_preserves_historical_returned_proposal_origin(self) -> None:
        state = complete_sqlite_state()
        proposal = state.proposals.proposals[0]
        returned = replace(
            proposal,
            disposition=released_receipt_compatibility.HistoricalReturnedProposalDisposition(
                "Clarify the retained boundary.", SQLITE_NOW
            ),
        )
        store = self._store(replace(state, proposals=replace(state.proposals, proposals=(returned,))))

        full = project_portfolio(store.validated_snapshot(), SQLITE_NOW)
        focused = tuple(
            value.overview
            for value in store.read_generated_view_facts(
                tuple(WorkItemId(value.item_id) for value in full), (), (), SQLITE_NOW
            ).items
            if value.overview is not None
        )

        self.assertEqual(full, focused)
        self.assertIsNotNone(focused[-1].proposal_origin)
        assert focused[-1].proposal_origin is not None
        self.assertEqual("Clarify the retained boundary.", focused[-1].proposal_origin.disposition_reason)

    def test_overview_supplies_definition_context_and_explicit_replacement_warning_in_one_read(self) -> None:
        state = complete_sqlite_state()
        relation = stored_state.StoredPlannedReplacement(
            WorkItemId("work-c"),
            1,
            WorkItemId("work-a"),
            "Starting Work C now would duplicate the replacement implementation and review.",
            work_models.PlannedReplacementStatus.CURRENT,
            TaskId("coordinator"),
            SQLITE_NOW,
            12,
        )
        state = replace(state, replacements=stored_state.ReplacementRecords((relation,), ()))
        store = self._store(state)

        full = project_portfolio(store.validated_snapshot(), SQLITE_NOW)
        focused = tuple(
            value.overview
            for value in store.read_generated_view_facts(
                tuple(WorkItemId(value.item_id) for value in full), (), (), SQLITE_NOW
            ).items
            if value.overview is not None
        )

        self.assertEqual(full, focused)
        item = next(value for value in focused if value.item_id == "work-c")
        definition = next(
            value.definition for value in state.lifecycle.definition_revisions if value.item_id == WorkItemId("work-c")
        )
        self.assertEqual(
            (definition.title, definition.effect, definition.unlock), (item.label, item.effect, item.unlock)
        )
        self.assertIsNotNone(item.planned_replacement)
        assert item.planned_replacement is not None
        self.assertEqual("work-a", item.planned_replacement.replacement_item_id)
        self.assertFalse(item.planned_replacement.temporarily_retained)

    def test_focused_action_order_remains_identity_stable_while_overview_uses_queue_order(self) -> None:
        state = complete_sqlite_state()
        positions = {
            WorkItemId("intake-work"): 3,
            WorkItemId("work-a"): 2,
            WorkItemId("work-c"): 1,
            WorkItemId("zz-proposal-a"): 4,
        }
        reordered = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=tuple(
                    replace(item, queue_position=positions.get(item.item_id))
                    if item.queue_position is not None
                    else item
                    for item in state.lifecycle.work_items
                ),
            ),
        )
        store = self._store(reordered)

        complete_actions = expect_success(discover_actions(reordered, decision_models.Role.PROJECT, now=SQLITE_NOW))
        focused_actions = expect_success(
            discover_current_actions(store.read_current_action_snapshot(SQLITE_NOW), decision_models.Role.PROJECT)
        )
        complete_overview = project_portfolio(reordered, SQLITE_NOW)
        focused_overview = store.read_overview_page(0, 25)

        self.assertEqual(
            tuple(decision_models.action_id(value) for value in complete_actions),
            tuple(decision_models.action_id(value) for value in focused_actions),
        )
        self.assertEqual(
            tuple(value.item_id for value in complete_overview),
            tuple(value.item_id for value in focused_overview.items),
        )
        self.assertEqual(
            ("work-c", "work-a", "intake-work", "zz-proposal-a"),
            tuple(value.item_id for value in focused_overview.items),
        )

    def test_parallel_preview_reports_the_current_attempt_not_retained_terminal_history(self) -> None:
        state = complete_sqlite_state()
        active = state.lifecycle.attempts[0]
        historical = replace(active, attempt_id=type(active.attempt_id)("aaa-old"), state=work_models.AttemptState.DONE)
        store = self._store(replace(state, lifecycle=replace(state.lifecycle, attempts=(historical, active))))

        preview = select_parallel_preview(store, selected=("work-a",), now=SQLITE_NOW)
        self.assertIsInstance(preview, query_models.ParallelPreview)
        assert isinstance(preview, query_models.ParallelPreview)

        selected = preview.items[0]
        self.assertEqual("work-a-1", selected.attempt_id)

    def test_item_status_returns_exact_live_and_done_shapes_while_overview_stays_live_only(self) -> None:
        state = complete_sqlite_state()
        active = state.lifecycle.attempts[0]
        done_item = replace(
            state.lifecycle.work_items[2],
            state=stored_state.StoredWorkItemState.DONE,
            timing=work_models.Timing.SAFE_TO_DEFER,
            outcome_evidence="accepted completion",
            next_action=None,
            source=None,
            notes=None,
        )
        done_attempts = (
            replace(
                active,
                attempt_id=AttemptId("work-b-z"),
                item_id=done_item.item_id,
                state=work_models.AttemptState.DONE,
                accepted_scope_digest=test_definition(done_item.item_id)[1],
                candidate_revision="candidate-z",
                candidate_recorded_at=SQLITE_NOW,
            ),
        )
        store = self._store(
            replace(
                state,
                lifecycle=replace(
                    state.lifecycle,
                    work_items=(*state.lifecycle.work_items[:2], done_item, *state.lifecycle.work_items[3:]),
                    attempts=(*state.lifecycle.attempts, *done_attempts),
                ),
            )
        )

        live = project_item_status(store, LedgerOnlyStatusArtifacts(), WorkItemId("work-a"), SQLITE_NOW, BOARD)
        done = project_item_status(store, LedgerOnlyStatusArtifacts(), done_item.item_id, SQLITE_NOW, BOARD)

        self.assertEqual(
            query_models.ItemStatus(
                "pinboard-item-status/v7",
                "sqlite-v16",
                "12",
                "work-a",
                "Work work-a",
                stored_state.StoredWorkItemState.ACTIVE,
                work_models.Timing.MUST_NOW,
                None,
                "accepted requirement",
                2,
                query_models.IntakeContext("original-context", "continue", "Current work remains bounded."),
                (
                    query_models.ItemStatusAttempt(
                        "work-a-1",
                        work_models.AttemptState.ACTIVE,
                        active.branch,
                        None,
                        None,
                        decision_batch=None,
                        current_checkpoint=query_models.UnreadableCurrentCheckpoint(
                            "Ledger-only test attempt 'work-a-1' stores no brief bytes."
                        ),
                        amendments=(),
                    ),
                ),
                query_models.NoReviewVerdict(),
                query_models.unreviewed_merge_readiness(active.base_revision),
                None,
                None,
                BOARD,
                dependencies=(query_models.DependencyStatus("work-c", False, False),),
                dependency_reasons=(query_models.DependencyReason("work-c", "Recorded dependency.", None, False),),
                proposal_origin=None,
                planned_replacement=None,
                hold=None,
            ),
            live,
        )
        self.assertEqual(
            query_models.ItemStatus(
                "pinboard-item-status/v7",
                "sqlite-v16",
                "12",
                "work-b",
                "Work work-b",
                stored_state.StoredWorkItemState.DONE,
                work_models.Timing.SAFE_TO_DEFER,
                "accepted completion",
                None,
                None,
                query_models.IntakeContext("original-context", None, None),
                (),
                query_models.NoReviewVerdict(),
                None,
                None,
                None,
                BOARD,
                dependencies=(),
                dependency_reasons=(),
                proposal_origin=None,
                planned_replacement=None,
                hold=None,
            ),
            done,
        )
        self.assertNotIn(
            "work-b",
            tuple(item.item_id for item in project_portfolio(store.validated_snapshot(), SQLITE_NOW)),
        )

    def test_item_status_returns_terminal_siblings_with_non_null_attempt_arrays(self) -> None:
        state = complete_sqlite_state()
        for terminal in (
            stored_state.StoredWorkItemState.SUPERSEDED,
            stored_state.StoredWorkItemState.DROPPED,
        ):
            terminal_item = replace(
                state.lifecycle.work_items[2],
                state=terminal,
                outcome_evidence=f"{terminal.value} by decision",
                notes=None,
            )
            store = self._store(
                replace(
                    state,
                    lifecycle=replace(
                        state.lifecycle,
                        work_items=(*state.lifecycle.work_items[:2], terminal_item, *state.lifecycle.work_items[3:]),
                    ),
                )
            )

            with self.subTest(terminal=terminal.value):
                status = project_item_status(
                    store, LedgerOnlyStatusArtifacts(), terminal_item.item_id, SQLITE_NOW, BOARD
                )
                assert isinstance(status, query_models.ItemStatus)
                self.assertEqual(terminal.value, status.state.value)
                self.assertEqual((), status.attempts)
                self.assertIsNone(status.intake_context.notes)

    def test_item_status_accepts_every_legal_item_and_current_attempt_shape(self) -> None:
        class Reader:
            def __init__(self, facts: query_models.ItemStatusFacts) -> None:
                self.facts = facts

            def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None:
                if work_item_id != WorkItemId("selected"):
                    raise AssertionError(f"Unexpected item selection: {work_item_id}")
                return self.facts

        brief_reference = next(
            value
            for value in complete_sqlite_state().artifact_references
            if value.kind == work_models.ArtifactKind.BRIEF
        )
        legal_shapes = (
            (stored_state.StoredWorkItemState.INTAKE, None),
            (stored_state.StoredWorkItemState.READY, None),
            (stored_state.StoredWorkItemState.ACTIVE, work_models.AttemptState.ACTIVE),
            (stored_state.StoredWorkItemState.PAUSED, work_models.AttemptState.PAUSED),
            (stored_state.StoredWorkItemState.BLOCKED, None),
            (stored_state.StoredWorkItemState.BLOCKED, work_models.AttemptState.BLOCKED),
            (stored_state.StoredWorkItemState.REVIEW, work_models.AttemptState.REVIEW),
            (stored_state.StoredWorkItemState.DONE, None),
            (stored_state.StoredWorkItemState.SUPERSEDED, None),
            (stored_state.StoredWorkItemState.DROPPED, None),
        )
        for item_state, attempt_state in legal_shapes:
            attempts = (
                ()
                if attempt_state is None
                else (
                    query_models.ItemStatusAttemptFacts(
                        AttemptId("selected-1"),
                        WorkItemId("selected"),
                        attempt_state,
                        "codex/selected",
                        "base",
                        1,
                        "digest",
                        None,
                        brief_reference,
                        None,
                        None,
                        (),
                    ),
                )
            )
            facts = query_models.ItemStatusFacts(
                12,
                query_models.ItemStatusItemFacts(
                    WorkItemId("selected"),
                    item_state,
                    work_models.Timing.MUST_NOW,
                    None,
                    "continue",
                    "source",
                    None,
                    1,
                    4,
                ),
                "Selected work",
                attempts,
                None,
                None,
                dependencies=(),
                dependency_outcomes=(),
                batches_by_attempt={},
                proposals=(),
                replacement=None,
                replacement_disposition=None,
                unblocker=held_unblocker(work_models.WorkState(item_state.value))
                if item_state in {stored_state.StoredWorkItemState.PAUSED, stored_state.StoredWorkItemState.BLOCKED}
                else None,
            )

            with self.subTest(item_state=item_state.value, attempt_state=attempt_state):
                status = project_item_status(
                    Reader(facts), LedgerOnlyStatusArtifacts(), WorkItemId("selected"), SQLITE_NOW, BOARD
                )

            self.assertIsInstance(status, query_models.ItemStatus)
            assert isinstance(status, query_models.ItemStatus)
            expected_state = (
                stored_state.StoredWorkItemState.READY
                if item_state == stored_state.StoredWorkItemState.INTAKE
                else item_state
            )
            self.assertEqual(expected_state, status.state)
            self.assertEqual(0 if attempt_state is None else 1, len(status.attempts))

    def test_item_status_rejects_both_selected_item_attempt_mismatch_directions_with_complete_facts(self) -> None:
        class Reader:
            def __init__(self, facts: query_models.ItemStatusFacts) -> None:
                self.facts = facts

            def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None:
                if work_item_id != WorkItemId("selected"):
                    raise AssertionError(f"Unexpected item selection: {work_item_id}")
                return self.facts

        item = query_models.ItemStatusItemFacts(
            WorkItemId("selected"),
            stored_state.StoredWorkItemState.READY,
            work_models.Timing.CHEAPER_NOW,
            "evidence",
            "activate",
            "source",
            "notes",
            3,
            4,
        )
        attempt = query_models.ItemStatusAttemptFacts(
            AttemptId("selected-1"),
            WorkItemId("selected"),
            work_models.AttemptState.ACTIVE,
            "codex/selected",
            "base",
            1,
            "digest",
            "candidate-a",
            next(
                value
                for value in complete_sqlite_state().artifact_references
                if value.kind == work_models.ArtifactKind.BRIEF
            ),
            None,
            None,
            (),
        )
        for selected_item, attempts, expected, observed in (
            (item, (attempt,), "none", "active"),
            (
                replace(item, state=stored_state.StoredWorkItemState.ACTIVE),
                (),
                "active",
                "none",
            ),
        ):
            facts = query_models.ItemStatusFacts(
                12,
                selected_item,
                "Selected work",
                attempts,
                None,
                None,
                dependencies=(),
                dependency_outcomes=(),
                batches_by_attempt={},
                proposals=(),
                replacement=None,
                replacement_disposition=None,
                unblocker=None,
            )

            with self.subTest(item_state=selected_item.state.value, observed=observed):
                failure = project_item_status(
                    Reader(facts), LedgerOnlyStatusArtifacts(), WorkItemId("selected"), SQLITE_NOW, BOARD
                )

            self.assertIsInstance(failure, DecisionFailure)
            assert isinstance(failure, DecisionFailure)
            self.assertEqual("ITEM_STATUS_INCONSISTENT", failure.code.value)
            self.assertIsNotNone(failure.details)
            assert failure.details is not None
            self.assertEqual("do-not-retry", failure.details.retry.value)
            self.assertEqual("unchanged", failure.details.effect.value)
            self.assertEqual((), failure.details.changed_surfaces)
            observed_facts = {value.field: value.value for value in failure.details.observed}
            self.assertEqual("selected", observed_facts["item_id"])
            self.assertEqual(selected_item.state.value, observed_facts["item_state"])
            self.assertEqual(None if not attempts else "selected-1", observed_facts["attempt_id"])
            self.assertEqual(observed, observed_facts["attempt_state"])
            self.assertEqual(
                [("current_attempt_state", expected, observed)],
                [(value.field, value.expected, value.observed) for value in failure.details.mismatches],
            )

    def test_item_status_rejects_an_unknown_canonical_identity(self) -> None:
        store = self._store()

        missing = project_item_status(store, LedgerOnlyStatusArtifacts(), WorkItemId("missing-item"), SQLITE_NOW, BOARD)

        self.assertIsInstance(missing, DecisionFailure)
        assert isinstance(missing, DecisionFailure)
        self.assertEqual(DecisionFailureCode.ITEM_NOT_FOUND, missing.code)

    def test_item_definition_and_history_project_exact_store_reads(self) -> None:
        state = complete_sqlite_state()
        item = next(value for value in state.lifecycle.work_items if value.item_id == WorkItemId("work-c"))
        store = self._store(state)

        definition = expect_success(select_item_definition(store, item.item_id))
        history = expect_success(select_item_definition_history(store, item.item_id, limit=1, before_revision=None))

        self.assertEqual(state.lifecycle.project.revision, definition.project_revision)
        self.assertEqual(item.subject_revision, definition.item_subject_revision)
        self.assertEqual(1, definition.definition_revision)
        self.assertEqual(test_definition(item.item_id)[1], definition.definition_digest)
        self.assertEqual((1,), tuple(value.revision for value in history.revisions))
        self.assertIsNone(history.next_before_revision)

    def test_action_and_query_failure_matrix_is_stable_and_read_only(self) -> None:
        state = complete_sqlite_state()
        store = self._store(state)
        loaded = store.validated_snapshot()
        observer = expect_success(discover_actions(loaded, decision_models.Role.OBSERVER, now=SQLITE_NOW))
        project = expect_success(discover_actions(loaded, decision_models.Role.PROJECT, now=SQLITE_NOW))
        worker = expect_success(
            discover_actions(
                loaded,
                decision_models.Role.WORKER,
                lease_id=LeaseId("attempt-lease-a"),
                generation=3,
                now=SQLITE_NOW,
            )
        )

        self.assertEqual((decision_models.ActionKind.INSPECT,), tuple(action.kind for action in observer))
        self.assertTrue(any(action.kind == decision_models.ActionKind.DISPATCH for action in project))
        self.assertFalse(any(action.kind == decision_models.ActionKind.ACTIVATE for action in project))
        self.assertTrue(any(action.kind == decision_models.ActionKind.CONTINUE for action in worker))
        missing_worker = discover_actions(loaded, decision_models.Role.WORKER, now=SQLITE_NOW)
        self.assertIsInstance(missing_worker, DecisionFailure)
        assert isinstance(missing_worker, DecisionFailure)
        self.assertEqual(DecisionFailureCode.ATTEMPT_LEASE_REQUIRED, missing_worker.code)
        self.assertEqual(state, store.validated_snapshot())

        invalid_selection = select_parallel_preview(store, selected=("missing",), now=SQLITE_NOW)
        self.assertIsInstance(invalid_selection, query_models.ParallelSelectionInvalid)
        assert isinstance(invalid_selection, query_models.ParallelSelectionInvalid)
        self.assertEqual("Selected item identities must be current items.", invalid_selection.message)

    def test_attempt_continuation_round_trips_exact_states_and_rejects_cross_identity(self) -> None:
        forbidden = ("create-user-task", "wake-user-task", "return-ownership-to-parent")
        active = query_models.ActiveAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            "owner-task",
            False,
            False,
            query_models.ActionContinuation(
                query_models.ContinuationActionIdentity("attempt", decision_models.ActionKind.CONTINUE), "Continue."
            ),
            (
                query_models.ContinuationActionIdentity("attempt", decision_models.ActionKind.CONTINUE),
                query_models.ContinuationActionIdentity("item", decision_models.ActionKind.REVISE_ITEM),
            ),
            forbidden,
            decision_batch=None,
        )
        review = query_models.ReviewAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            "owner-task",
            False,
            False,
            query_models.ReviewContinuation("attempt-1", "candidate-1", "runtime-subagent"),
            (
                query_models.ContinuationActionIdentity("attempt", decision_models.ActionKind.ACCEPT_CHECKPOINT),
                query_models.ContinuationActionIdentity("attempt", decision_models.ActionKind.RETURN_FOR_CORRECTION),
            ),
            forbidden,
            decision_batch=None,
        )
        paused = query_models.PausedAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            "owner-task",
            False,
            False,
            query_models.ActionContinuation(
                query_models.ContinuationActionIdentity("item", decision_models.ActionKind.RESUME), "Resume."
            ),
            (query_models.ContinuationActionIdentity("item", decision_models.ActionKind.RESUME),),
            forbidden,
            None,
            None,
            unblockers.HumanDecisionPayload("Which option does the maintainer choose?"),
        )
        blocked = query_models.BlockedAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            "owner-task",
            False,
            False,
            query_models.DependencyContinuation(("dependency-1",)),
            (query_models.ContinuationActionIdentity("item", decision_models.ActionKind.RESUME),),
            forbidden,
            decision_batch=None,
            unblocker=unblockers.ItemsToFinishPayload(("dependency-1",)),
        )
        terminal = query_models.TerminalAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            None,
            True,
            False,
            None,
            (),
            forbidden,
        )

        for continuation in (active, review, paused, blocked, terminal):
            with self.subTest(state=continuation.state):
                self.assertEqual(
                    continuation,
                    msgspec.json.decode(msgspec.json.encode(continuation), type=query_models.AttemptContinuation),
                )

        invalid_active = msgspec.to_builtins(active)
        assert isinstance(invalid_active, dict)
        invalid_active["next_operation"] = {
            "kind": "action",
            "action": {"target": "attempt", "action_kind": "pause"},
            "condition": "Continue.",
        }
        invalid_legal = msgspec.to_builtins(active)
        assert isinstance(invalid_legal, dict)
        invalid_legal["legal_actions"] = [
            {"target": "attempt", "action_kind": "continue"},
            {"target": "item", "action_kind": "continue"},
        ]
        invalid_review = msgspec.to_builtins(review)
        assert isinstance(invalid_review, dict)
        review_operation = invalid_review["next_operation"]
        assert isinstance(review_operation, dict)
        review_operation["attempt_id"] = "attempt-2"
        invalid_forbidden = msgspec.to_builtins(active)
        assert isinstance(invalid_forbidden, dict)
        invalid_forbidden["forbidden_routes"] = list[str]()
        for invalid in (invalid_active, invalid_legal, invalid_review, invalid_forbidden):
            with self.assertRaises((msgspec.ValidationError, ValueError)):
                msgspec.convert(invalid, type=query_models.AttemptContinuation, strict=True)

    def test_lineage_correction_of_a_small_attempt_stays_inline(self) -> None:
        capability = decision_models.MutationActionCapability(AttemptId("attempt-1"), "Review action", "1")
        actions: tuple[decision_models.Action, ...] = (decision_models.ReturnForCorrectionAction(capability),)
        allowed = query_models.RuntimeEffectStatus.ALLOWED
        pending = query_models.AttemptReconciliation(
            "target-revision",
            query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
            query_models.RepositoryPhase.DISPOSITION,
            (
                query_models.RuntimeEffectObservation(query_models.RuntimeEffect.SOURCE_CHECKOUT, allowed),
                query_models.RuntimeEffectObservation(query_models.RuntimeEffect.SHARED_WORK_ROOT, allowed),
                query_models.RuntimeEffectObservation(query_models.RuntimeEffect.GIT_METADATA, allowed),
            ),
        )
        selected = {
            name: select_resumed_review_operation(
                pending,
                attempt_id="attempt-1",
                candidate_revision="candidate-1",
                candidate_lineage=query_models.CandidateLineage.DRIFTED,
                ready_review=True,
                actions=actions,
                brief=brief,
            )
            for name, brief in (("v4", example_work_brief()), ("small", small_work_a_brief(SQLITE_DIGEST)))
        }
        v4, small = selected["v4"], selected["small"]
        assert isinstance(v4, query_models.ActionContinuation)
        assert isinstance(small, query_models.ActionContinuation)
        correction = query_models.ContinuationActionIdentity(
            "attempt", decision_models.ActionKind.RETURN_FOR_CORRECTION
        )
        self.assertEqual((correction, correction), (v4.action, small.action))
        # The brief shape alone selects a distinct correction route for the same action.
        self.assertNotEqual(v4.condition, small.condition)

    def test_resume_reconciliation_exhausts_relations_phases_and_effect_statuses(self) -> None:
        brief = example_work_brief()
        capability = decision_models.MutationActionCapability(AttemptId("attempt-1"), "Review action", "1")
        actions: tuple[decision_models.Action, ...] = (
            decision_models.CompleteAction(capability),
            decision_models.ReturnForCorrectionAction(capability),
        )
        order = (
            query_models.RuntimeEffect.SOURCE_CHECKOUT,
            query_models.RuntimeEffect.SHARED_WORK_ROOT,
            query_models.RuntimeEffect.GIT_METADATA,
        )
        required = {
            query_models.RepositoryPhase.DISPOSITION: (True, True, True),
            query_models.RepositoryPhase.CLEANUP: (True, False, True),
            query_models.RepositoryPhase.TERMINAL: (False, True, False),
            query_models.RepositoryPhase.CORRECTION: (False, False, False),
            query_models.RepositoryPhase.REFRESH: (False, False, False),
        }

        def observations(
            phase: query_models.RepositoryPhase,
            override: tuple[int, query_models.RuntimeEffectStatus] | None = None,
        ) -> tuple[
            query_models.RuntimeEffectObservation,
            query_models.RuntimeEffectObservation,
            query_models.RuntimeEffectObservation,
        ]:
            statuses = [
                query_models.RuntimeEffectStatus.ALLOWED if needed else query_models.RuntimeEffectStatus.NOT_REQUIRED
                for needed in required[phase]
            ]
            if override is not None:
                statuses[override[0]] = override[1]
            return (
                query_models.RuntimeEffectObservation(order[0], statuses[0]),
                query_models.RuntimeEffectObservation(order[1], statuses[1]),
                query_models.RuntimeEffectObservation(order[2], statuses[2]),
            )

        legal = (
            (
                query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
                query_models.RepositoryPhase.DISPOSITION,
                query_models.RepositoryDispositionContinuation,
            ),
            (
                query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE,
                query_models.RepositoryPhase.DISPOSITION,
                query_models.RepositoryDispositionContinuation,
            ),
            (
                query_models.IntegrationRelation.CANDIDATE_INTEGRATED,
                query_models.RepositoryPhase.CLEANUP,
                query_models.RepositoryCleanupContinuation,
            ),
            (
                query_models.IntegrationRelation.CANDIDATE_INTEGRATED,
                query_models.RepositoryPhase.TERMINAL,
                query_models.ActionContinuation,
            ),
            (
                query_models.IntegrationRelation.CANDIDATE_RESIDUAL,
                query_models.RepositoryPhase.CORRECTION,
                query_models.ActionContinuation,
            ),
            (
                query_models.IntegrationRelation.DIVERGED,
                query_models.RepositoryPhase.CORRECTION,
                query_models.ActionContinuation,
            ),
            (
                query_models.IntegrationRelation.TARGET_STALE,
                query_models.RepositoryPhase.REFRESH,
                query_models.RefreshTargetContinuation,
            ),
        )
        legal_pairs = {(relation, phase) for relation, phase, _ in legal}
        for relation, phase, expected in legal:
            reconciliation = query_models.AttemptReconciliation("target-revision", relation, phase, observations(phase))
            selected = select_resumed_review_operation(
                reconciliation,
                attempt_id="attempt-1",
                candidate_revision="candidate-1",
                candidate_lineage=query_models.CandidateLineage.COMMIT_CURRENT,
                ready_review=True,
                actions=actions,
                brief=brief,
            )
            with self.subTest(relation=relation.value, phase=phase.value):
                self.assertIsInstance(selected, expected)

        pending = query_models.AttemptReconciliation(
            "target-revision",
            query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
            query_models.RepositoryPhase.DISPOSITION,
            observations(query_models.RepositoryPhase.DISPOSITION),
        )
        working_tree = select_resumed_review_operation(
            pending,
            attempt_id="attempt-1",
            candidate_revision="candidate-1",
            candidate_lineage=query_models.CandidateLineage.WORKING_TREE_CURRENT,
            ready_review=True,
            actions=actions,
            brief=brief,
        )
        self.assertIsInstance(working_tree, query_models.CommitThenReinspectContinuation)

        drifted = select_resumed_review_operation(
            pending,
            attempt_id="attempt-1",
            candidate_revision="candidate-1",
            candidate_lineage=query_models.CandidateLineage.DRIFTED,
            ready_review=True,
            actions=actions,
            brief=brief,
        )
        self.assertIsInstance(drifted, query_models.ActionContinuation)
        assert isinstance(drifted, query_models.ActionContinuation)
        self.assertIn("no longer matches the checkout", drifted.condition)
        self.assertIn("same attempt", drifted.condition)
        self.assertIn("history_id", drifted.condition)
        self.assertIn("correction-source review", drifted.condition)
        self.assertIn("no user input is required", drifted.condition)

        for relation in query_models.IntegrationRelation:
            for phase in query_models.RepositoryPhase:
                if (relation, phase) in legal_pairs:
                    continue
                with (
                    self.subTest(invalid_relation=relation.value, invalid_phase=phase.value),
                    self.assertRaises(ValueError),
                ):
                    query_models.AttemptReconciliation("target-revision", relation, phase, observations(phase))

        for phase, phase_required in required.items():
            relation = {
                query_models.RepositoryPhase.DISPOSITION: (
                    query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE
                ),
                query_models.RepositoryPhase.CLEANUP: query_models.IntegrationRelation.CANDIDATE_INTEGRATED,
                query_models.RepositoryPhase.TERMINAL: query_models.IntegrationRelation.CANDIDATE_INTEGRATED,
                query_models.RepositoryPhase.CORRECTION: query_models.IntegrationRelation.CANDIDATE_RESIDUAL,
                query_models.RepositoryPhase.REFRESH: query_models.IntegrationRelation.TARGET_STALE,
            }[phase]
            for index, effect_required in enumerate(phase_required):
                for status in query_models.RuntimeEffectStatus:
                    valid = (
                        status != query_models.RuntimeEffectStatus.NOT_REQUIRED
                        if effect_required
                        else status == query_models.RuntimeEffectStatus.NOT_REQUIRED
                    )
                    with self.subTest(phase=phase.value, effect=order[index].value, status=status.value):
                        if not valid:
                            with self.assertRaises(ValueError):
                                query_models.AttemptReconciliation(
                                    "target-revision", relation, phase, observations(phase, (index, status))
                                )
                            continue
                        reconciliation = query_models.AttemptReconciliation(
                            "target-revision", relation, phase, observations(phase, (index, status))
                        )
                        selected = select_resumed_review_operation(
                            reconciliation,
                            attempt_id="attempt-1",
                            candidate_revision="candidate-1",
                            candidate_lineage=query_models.CandidateLineage.COMMIT_CURRENT,
                            ready_review=True,
                            actions=actions,
                            brief=brief,
                        )
                        if status in (
                            query_models.RuntimeEffectStatus.DENIED,
                            query_models.RuntimeEffectStatus.UNKNOWN,
                        ):
                            self.assertIsInstance(selected, query_models.PermissionRecoveryContinuation)
                            assert isinstance(selected, query_models.PermissionRecoveryContinuation)
                            self.assertEqual(order[index], selected.effect)

        representative = query_models.AttemptReconciliation(
            "squash-equivalent-head",
            query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE,
            query_models.RepositoryPhase.DISPOSITION,
            observations(
                query_models.RepositoryPhase.DISPOSITION,
                (2, query_models.RuntimeEffectStatus.DENIED),
            ),
        )
        selected = select_resumed_review_operation(
            representative,
            attempt_id="attempt-1",
            candidate_revision="candidate-1",
            candidate_lineage=query_models.CandidateLineage.COMMIT_CURRENT,
            ready_review=True,
            actions=actions,
            brief=brief,
        )
        self.assertIsInstance(selected, query_models.PermissionRecoveryContinuation)
        assert isinstance(selected, query_models.PermissionRecoveryContinuation)
        self.assertEqual(query_models.RuntimeEffect.GIT_METADATA, selected.effect)
        self.assertIsInstance(
            select_resumed_review_operation(
                representative,
                attempt_id="attempt-1",
                candidate_revision="candidate-1",
                candidate_lineage=query_models.CandidateLineage.COMMIT_CURRENT,
                ready_review=False,
                actions=actions,
                brief=brief,
            ),
            query_models.ReviewContinuation,
        )


RECEIPT_AT = SQLITE_NOW + timedelta(hours=1)
READY_AT = SQLITE_NOW + timedelta(hours=2)


def _receipt(
    action_kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind,
    input_schema: str,
    input_json: str,
    outcome_schema: str,
    outcome_json: str,
) -> query_models.ConsumedTransitionReceipt:
    return query_models.ConsumedTransitionReceipt(
        HistoryId(41),
        41,
        ActionId(f"{action_kind.value}:work-a-1"),
        action_kind,
        HistorySubjectId("work-a-1"),
        None,
        decision_models.AuthorizationKind.PROJECT,
        None,
        None,
        input_schema,
        input_json,
        outcome_schema,
        outcome_json,
        RECEIPT_AT,
    )


def _outcome(**fields: str | None) -> str:
    return msgspec.json.encode(fields, order="sorted").decode()


class BoardProjectionQueriesTest(unittest.TestCase):
    def _live(self) -> tuple[SQLiteWorkStore, query_models.LiveBoardRecords]:
        project = Path(tempfile.mkdtemp()).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        return store, store.read_board_records(SQLITE_NOW)

    def _project(
        self,
        live: query_models.LiveBoardRecords,
        records: query_models.BoardAttemptRecords,
        ready: query_models.ReadyRecordAcceptance | None,
        histories: tuple[query_models.BoardDefinitionHistory, ...] | None = None,
    ) -> query_models.BoardItem:
        history = query_models.BoardHistoryFacts(
            (
                query_models.BoardAttemptFacts(
                    records,
                    work_brief_models.WorkBriefFailure(work_brief_models.WorkBriefErrorCode.BRIEF_INVALID, "opaque"),
                    ready,
                ),
            ),
            live.records.definition_histories if histories is None else histories,
        )
        board = project_live_portfolio(live.portfolio, history, SQLITE_NOW)
        return next(item for item in board.items if item.overview.item_id == "work-a")

    def test_every_latest_receipt_shape_projects_its_recorded_condition(self) -> None:
        _store, live = self._live()
        (attempt,) = live.records.attempts
        kinds = decision_models.ActionKind
        transition = "transition-receipt/v1"
        returned = _outcome(candidate="c", evidence="Rework it.", outcome="return-for-correction")
        cases: tuple[
            tuple[
                str,
                query_models.ConsumedTransitionReceipt | None,
                query_models.NonterminalAttemptState,
                query_models.ReadyRecordAcceptance | None,
                query_models.BoardCondition | type[query_models.UnreadableCondition],
            ],
            ...,
        ] = (
            (
                "activate",
                _receipt(kinds.ACTIVATE, "decision/v1", "{}", transition, _outcome(evidence=None, outcome="activate")),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.ActivatedCondition(RECEIPT_AT),
            ),
            (
                "resume",
                _receipt(kinds.RESUME, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.ResumedCondition(RECEIPT_AT),
            ),
            (
                "block",
                _receipt(kinds.BLOCK, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.BLOCKED,
                None,
                query_models.BlockedCondition(RECEIPT_AT, False),
            ),
            (
                "pause",
                _receipt(kinds.PAUSE, "decision/v1", "{}", transition, _outcome(evidence="Wait.", outcome="pause")),
                work_models.AttemptState.PAUSED,
                None,
                query_models.PausedCondition(RECEIPT_AT, "Wait."),
            ),
            (
                "pause without reason",
                _receipt(kinds.PAUSE, "decision/v1", "{}", transition, _outcome(evidence=None, outcome="pause")),
                work_models.AttemptState.PAUSED,
                None,
                query_models.PausedCondition(RECEIPT_AT, None),
            ),
            (
                "damaged pause",
                _receipt(kinds.PAUSE, "decision/v1", "{}", transition, '{"unexpected":1}'),
                work_models.AttemptState.PAUSED,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "paused rebind",
                _receipt(
                    kinds.REBIND_ATTEMPT,
                    "decision/v1",
                    "{}",
                    transition,
                    _outcome(evidence="Carried.", outcome="rebind-attempt"),
                ),
                work_models.AttemptState.PAUSED,
                None,
                query_models.ReboundCondition(RECEIPT_AT, work_models.AttemptState.PAUSED, "Carried."),
            ),
            (
                "active rebind",
                _receipt(kinds.REBIND_ATTEMPT, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.ReboundCondition(RECEIPT_AT, work_models.AttemptState.ACTIVE, None),
            ),
            (
                "damaged rebind",
                _receipt(kinds.REBIND_ATTEMPT, "decision/v1", "{}", "other/v1", "{}"),
                work_models.AttemptState.PAUSED,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "submission",
                _receipt(kinds.SUBMIT_REVIEW, "pinboard-candidate-snapshot/v3", "{}", transition, "{}"),
                work_models.AttemptState.REVIEW,
                None,
                query_models.SubmittedForReviewCondition(RECEIPT_AT),
            ),
            (
                "pre-snapshot submission",
                _receipt(kinds.SUBMIT_REVIEW, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.REVIEW,
                None,
                query_models.SubmittedForReviewCondition(RECEIPT_AT),
            ),
            (
                "reviewed submission",
                _receipt(kinds.SUBMIT_REVIEW, "pinboard-candidate-snapshot/v3", "{}", transition, "{}"),
                work_models.AttemptState.REVIEW,
                query_models.ReadyRecordAcceptance(READY_AT),
                query_models.ReviewedReadyCondition(RECEIPT_AT, READY_AT),
            ),
            (
                "return",
                _receipt(
                    kinds.RETURN_FOR_CORRECTION,
                    "return-for-correction/v1",
                    '{"reason":"Rework it."}',
                    transition,
                    returned,
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.ReturnedCondition(RECEIPT_AT, "Rework it."),
            ),
            (
                "return without JSON",
                _receipt(
                    kinds.RETURN_FOR_CORRECTION,
                    "return-for-correction/v1",
                    '{"reason":"Rework it."}',
                    transition,
                    "not json",
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "noncanonical return",
                _receipt(
                    kinds.RETURN_FOR_CORRECTION, "return-for-correction/v1", '{"reason":"Other."}', transition, returned
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "retained return",
                _receipt(
                    kinds.RETURN_FOR_CORRECTION,
                    "decision/v1",
                    "{}",
                    transition,
                    _outcome(evidence="Old reason.", outcome="return-for-correction"),
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.RetainedReturnedCondition(RECEIPT_AT, "Old reason."),
            ),
            (
                "retained return without outcome",
                _receipt(kinds.RETURN_FOR_CORRECTION, "decision/v1", "{}", "decision/v1", "{}"),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.RetainedReturnedCondition(RECEIPT_AT, None),
            ),
            (
                "unsupported return",
                _receipt(kinds.RETURN_FOR_CORRECTION, "other/v1", "{}", transition, returned),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "continuation",
                _receipt(
                    kinds.ACCEPT_REVIEW_AND_CONTINUE,
                    "decision/v1",
                    "{}",
                    transition,
                    _outcome(candidate="c", evidence="Go on.", outcome="accept-review-and-continue"),
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.ContinuedCondition(RECEIPT_AT, "Go on."),
            ),
            (
                "misrecorded continuation",
                _receipt(
                    kinds.ACCEPT_REVIEW_AND_CONTINUE,
                    "decision/v1",
                    "{}",
                    transition,
                    _outcome(evidence="Go on.", outcome="pause"),
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "continuation schema",
                _receipt(kinds.ACCEPT_REVIEW_AND_CONTINUE, "decision/v1", "{}", "other/v1", "{}"),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "undecodable continuation",
                _receipt(kinds.ACCEPT_REVIEW_AND_CONTINUE, "decision/v1", "{}", transition, '{"x":1}'),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "checkpoint",
                _receipt(
                    kinds.ACCEPT_CHECKPOINT,
                    "decision/v1",
                    "{}",
                    "checkpoint-acceptance/v2",
                    _outcome(candidate="c", checkpoint="first-step", evidence="Done.", outcome="accept-checkpoint"),
                ),
                work_models.AttemptState.PAUSED,
                None,
                query_models.CheckpointAcceptedCondition(RECEIPT_AT, "first-step", "Done."),
            ),
            (
                "undecodable checkpoint",
                _receipt(kinds.ACCEPT_CHECKPOINT, "decision/v1", "{}", "checkpoint-acceptance/v2", "{}"),
                work_models.AttemptState.PAUSED,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "retained checkpoint",
                _receipt(
                    kinds.ACCEPT_CHECKPOINT,
                    "decision/v1",
                    "{}",
                    transition,
                    _outcome(checkpoint="first-step", evidence="Done.", outcome="accept-checkpoint"),
                ),
                work_models.AttemptState.PAUSED,
                None,
                query_models.RetainedCheckpointAcceptedCondition(RECEIPT_AT, "first-step", "Done."),
            ),
            (
                "retained checkpoint without outcome",
                _receipt(kinds.ACCEPT_CHECKPOINT, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.PAUSED,
                None,
                query_models.RetainedCheckpointAcceptedCondition(RECEIPT_AT, None, None),
            ),
            (
                "unsupported checkpoint",
                _receipt(kinds.ACCEPT_CHECKPOINT, "decision/v1", "{}", "other/v1", "{}"),
                work_models.AttemptState.PAUSED,
                None,
                query_models.UnreadableCondition,
            ),
            (
                "released v6 action",
                _receipt(
                    released_receipt_compatibility.HistoricalActionKind.MARK_READY,
                    "decision/v1",
                    "{}",
                    transition,
                    "{}",
                ),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.RecordedActionCondition(
                    RECEIPT_AT, released_receipt_compatibility.HistoricalActionKind.MARK_READY
                ),
            ),
            (
                "other action",
                _receipt(kinds.DISPATCH, "decision/v1", "{}", transition, "{}"),
                work_models.AttemptState.ACTIVE,
                None,
                query_models.RecordedActionCondition(RECEIPT_AT, kinds.DISPATCH),
            ),
            ("no receipt", None, work_models.AttemptState.ACTIVE, None, query_models.NoReceiptCondition()),
        )
        for label, receipt, state, ready, expected in cases:
            with self.subTest(label):
                item = self._project(live, replace(attempt, latest_receipt=receipt, state=state), ready)
                assert item.attempt is not None
                condition = item.attempt.condition
                if isinstance(expected, type):
                    self.assertIsInstance(condition, expected)
                    assert isinstance(condition, query_models.UnreadableCondition)
                    self.assertEqual((HistoryId(41), RECEIPT_AT), (condition.history_id, condition.at))
                else:
                    self.assertEqual(expected, condition)
                self.assertEqual(query_models.UnreadableBrief(AttemptId("work-a-1"), "opaque"), item.attempt.checkpoint)

    def test_items_without_an_open_attempt_carry_no_attempt_facts(self) -> None:
        _store, live = self._live()
        board = project_live_portfolio(
            live.portfolio, query_models.BoardHistoryFacts((), live.records.definition_histories), SQLITE_NOW
        )
        self.assertEqual(
            {"intake-work", "work-a", "work-c", "zz-proposal-a"}, {item.overview.item_id for item in board.items}
        )
        self.assertTrue(all(item.attempt is None for item in board.items))
        self.assertTrue(
            all(isinstance(item.scope_revisions[0].changes, query_models.OriginalScope) for item in board.items)
        )

    def test_scope_changes_project_a_retained_v1_revision_and_its_v2_successor_mechanically(self) -> None:
        _store, live = self._live()
        (attempt,) = live.records.attempts
        current = next(value for value in live.records.definition_histories if value.item_id == WorkItemId("work-a"))
        (revision,) = current.revisions
        definition = revision.definition
        assert isinstance(definition, work_models.WorkItemDefinition)
        retained = definition_compatibility.HistoricalDefinitionV1(
            definition.acceptance_criteria,
            tuple(str(value) for value in definition.dependencies),
            definition.effect,
            definition.evidence,
            definition.hypothesis,
            ("Retained boundary.",),
            "Retained objective.",
            definition.scope,
            definition.title,
            definition.unlock,
        )
        histories = tuple(
            replace(
                value,
                revisions=(
                    replace(revision, definition=retained, reason="Original intake."),
                    replace(revision, revision=2, reason="Adopt the current schema.", accepted_at=READY_AT),
                ),
            )
            if value.item_id == WorkItemId("work-a")
            else value
            for value in live.records.definition_histories
        )

        item = self._project(live, attempt, None, histories)

        original, adopted = item.scope_revisions
        self.assertEqual(
            (1, "Original intake.", query_models.OriginalScope()),
            (original.revision, original.reason, original.changes),
        )
        self.assertEqual((2, READY_AT), (adopted.revision, adopted.accepted_at))
        self.assertEqual(
            query_models.ScopeRevisionChanges(
                (
                    query_models.TextFieldChange(
                        query_models.DefinitionTextField.OBJECTIVE, "Retained objective.", definition.objective
                    ),
                    query_models.TextFieldChange(
                        query_models.DefinitionTextField.CHECKOUT_POLICY, None, definition.checkout_policy.value
                    ),
                ),
                (
                    query_models.ListFieldChange(
                        query_models.DefinitionListField.NON_SCOPE, definition.non_scope, ("Retained boundary.",)
                    ),
                ),
                definition.obligations,
                (),
                (),
            ),
            adopted.changes,
        )
        self.assertEqual(definition.title, item.definition.title)

    def test_complete_state_selection_matches_the_live_board_read(self) -> None:
        store, live = self._live()
        selected = select_board_records(store.validated_snapshot())
        self.assertEqual(live.records.attempts, selected.attempts)
        self.assertEqual(
            {value.item_id: value.revisions for value in live.records.definition_histories},
            {value.item_id: value.revisions for value in selected.definition_histories},
        )


if __name__ == "__main__":
    unittest.main()
