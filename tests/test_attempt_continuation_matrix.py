"""Every reachable live-attempt continuation reaches the advertised pinboard_attempt_inspect schema.

Each case runs the continuation producer, the MCP projection, the nonterminal inspection result the tool builds and
its wire content, then validates each distinct payload against the advertised output schema through one SDK client.
The matrix crosses attempt state, item state, brief disposition, definition staleness, replacement, unsatisfied
dependencies, ready review, reconciliation, candidate lineage, pause reason and decision batch. It couples or
excludes values only by these reachability rules:

- An item state differs from its attempt state only in the disagreement cases. Storage rejects that disagreement when
  it reads the attempt context, so only directly built facts reach the producer, which reports it as a typed failure.
- A review attempt always has a protected candidate, because submission to review records one. Other states are
  crossed with and without a candidate.
- Ready review is true only for a review attempt: the tool reads a current candidate review only for an attempt in
  review with a protected candidate.
- Candidate lineage is observed only with ready review, a pending candidate relation and no denied or unknown runtime
  effect; otherwise the tool passes no lineage.
- Reconciliation reaches every state, because the request carries it. Each relation appears only in the phases
  AttemptReconciliation accepts for it, and each phase's unrequired runtime effects are not-required. Required
  effects are represented by all allowed, the first required effect denied, and the first required effect unknown.
- A pause reason exists only on a paused attempt.
- A paused or blocked item always records an unblocker and an active or review item records none: waiting for the
  unsatisfied dependencies when there are some, otherwise a human decision (paused) or an outside condition (blocked).
- Route facts follow the brief: a small brief binds only to a small item without checkpoints, a v4 brief to a
  standard item.

The continuation types narrow each state's operations and action kinds, but not the relations among a record's own
fields. Their single producer holds those relations by construction, and every case proves them here: legal actions
are present and unique, an action next operation names one of them, and a review-subagent operation targets its own
attempt and candidate and appears only while accept-checkpoint or complete is legal.
"""

import asyncio
import itertools
import json
import unittest
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar, override
from unittest import mock

import msgspec
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult

from pinboard.application import decision_batches, queries, query_models, stored_state, work_brief_models
from pinboard.application.artifacts import BriefArtifactRef
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CheckpointId, WorkItemId
from pinboard.mcp import contracts, execution, instructions
from pinboard.mcp import read_operations as mcp_reads
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointPackageSupport
from tests.native_support import native_tools
from tests.support import HOLD_UNBLOCKER, SQLITE_DIGEST
from tests.test_small_item_route import small_work_a_brief
from tests.work_brief_support import example_work_brief

PROJECT_ROOT = "/project"
WORK_ROOT = "/project/.pinboard"
ACCEPTED_DIGEST = "a" * 64
STALE_DIGEST = "b" * 64

ATTEMPT_STATES: tuple[query_models.NonterminalAttemptState, ...] = (
    work_models.AttemptState.ACTIVE,
    work_models.AttemptState.REVIEW,
    work_models.AttemptState.PAUSED,
    work_models.AttemptState.BLOCKED,
)
ITEM_STATES: tuple[query_models.NonterminalItemState, ...] = (
    stored_state.StoredWorkItemState.ACTIVE,
    stored_state.StoredWorkItemState.REVIEW,
    stored_state.StoredWorkItemState.PAUSED,
    stored_state.StoredWorkItemState.BLOCKED,
)
DEPENDENCIES: tuple[work_models.Dependency, ...] = (
    WorkItemId("dependency-1"),
    work_models.CheckpointDependency(WorkItemId("dependency-2"), CheckpointId("checkpoint-1")),
)
SMALL_ROUTE = work_models.RouteFacts(
    work_models.SizeClass.SMALL, work_models.ArchitectureImpact.NONE, work_models.ExternalEffects.NONE, False
)
STANDARD_ROUTE = work_models.RouteFacts(
    work_models.SizeClass.STANDARD, work_models.ArchitectureImpact.NONE, work_models.ExternalEffects.NONE, False
)
DECISION_BATCH = decision_batches.DecisionBatchView(
    1,
    datetime(2026, 9, 6, 12, 0, tzinfo=UTC),
    "task-1",
    "Mac",
    "Need decision",
    (decision_batches.PauseDecision("d1", "Pick approach?", ("A", "B"), "A", "Proceed", "Blocks delivery"),),
    None,
)


def _briefs() -> tuple[tuple[str, work_brief_models.AcceptedBrief], ...]:
    continuing = example_work_brief()
    checkpoint = continuing.checkpoint
    return (
        ("continue", continuing),
        (
            "terminal",
            replace_brief(
                continuing, replace_checkpoint(checkpoint, work_brief_models.TerminalCheckpointDisposition())
            ),
        ),
        (
            "final-human-steps",
            replace_brief(
                continuing,
                replace_checkpoint(
                    checkpoint,
                    work_brief_models.FinalHumanStepsDisposition(
                        (work_brief_models.FinalHumanStep("publish", "Publish the release."),)
                    ),
                ),
            ),
        ),
        ("small", small_work_a_brief(SQLITE_DIGEST)),
    )


def replace_brief(
    brief: work_brief_models.WorkBrief, checkpoint: work_brief_models.WorkBriefCheckpoint
) -> work_brief_models.WorkBrief:
    return msgspec.structs.replace(brief, checkpoint=checkpoint)


def replace_checkpoint(
    checkpoint: work_brief_models.WorkBriefCheckpoint, disposition: work_brief_models.CheckpointDisposition
) -> work_brief_models.WorkBriefCheckpoint:
    return msgspec.structs.replace(checkpoint, disposition=disposition)


def _effects(
    phase: query_models.RepositoryPhase, required: tuple[bool, bool, bool]
) -> tuple[tuple[str, tuple[query_models.RuntimeEffectObservation, ...]], ...]:
    effects = (
        query_models.RuntimeEffect.SOURCE_CHECKOUT,
        query_models.RuntimeEffect.SHARED_WORK_ROOT,
        query_models.RuntimeEffect.GIT_METADATA,
    )
    variants = [("allowed", query_models.RuntimeEffectStatus.ALLOWED)]
    if any(required):
        variants += [
            ("denied", query_models.RuntimeEffectStatus.DENIED),
            ("unknown", query_models.RuntimeEffectStatus.UNKNOWN),
        ]
    first = required.index(True) if any(required) else -1
    observations = []
    for label, varied in variants:
        statuses = tuple(
            query_models.RuntimeEffectStatus.NOT_REQUIRED
            if not needed
            else varied
            if index == first
            else query_models.RuntimeEffectStatus.ALLOWED
            for index, needed in enumerate(required)
        )
        observations.append(
            (
                f"{phase.value}:{label}",
                tuple(
                    query_models.RuntimeEffectObservation(effect, status)
                    for effect, status in zip(effects, statuses, strict=True)
                ),
            )
        )
    return tuple(observations)


def _reconciliations() -> tuple[tuple[str, query_models.AttemptReconciliation | None], ...]:
    relations = query_models.IntegrationRelation
    phases = query_models.RepositoryPhase
    required = {
        phases.DISPOSITION: (True, True, True),
        phases.CLEANUP: (True, False, True),
        phases.TERMINAL: (False, True, False),
        phases.CORRECTION: (False, False, False),
        phases.REFRESH: (False, False, False),
    }
    pairs = (
        (relations.CANDIDATE_PENDING_ON_ACCEPTED_BASE, phases.DISPOSITION),
        (relations.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE, phases.DISPOSITION),
        (relations.CANDIDATE_INTEGRATED, phases.CLEANUP),
        (relations.CANDIDATE_INTEGRATED, phases.TERMINAL),
        (relations.CANDIDATE_RESIDUAL, phases.CORRECTION),
        (relations.DIVERGED, phases.CORRECTION),
        (relations.TARGET_STALE, phases.REFRESH),
    )
    values: list[tuple[str, query_models.AttemptReconciliation | None]] = [("absent", None)]
    for relation, phase in pairs:
        for label, effects in _effects(phase, required[phase]):
            values.append(
                (
                    f"{relation.value}/{label}",
                    msgspec.convert(
                        {
                            "target_revision": "target-head",
                            "relation": relation.value,
                            "phase": phase.value,
                            "effects": [msgspec.to_builtins(value) for value in effects],
                        },
                        type=query_models.AttemptReconciliation,
                    ),
                )
            )
    return tuple(values)


def _lineages(
    ready_review: bool, reconciliation: query_models.AttemptReconciliation | None
) -> tuple[query_models.CandidateLineage | None, ...]:
    if (
        not ready_review
        or reconciliation is None
        or reconciliation.relation
        not in (
            query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
            query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE,
        )
        or any(
            value.status in (query_models.RuntimeEffectStatus.DENIED, query_models.RuntimeEffectStatus.UNKNOWN)
            for value in reconciliation.effects
        )
    ):
        return (None,)
    return tuple(query_models.CandidateLineage)


def _unblocker(
    state: work_models.AttemptState, dependencies: tuple[work_models.Dependency, ...]
) -> work_models.Unblocker | None:
    if state in (work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW):
        return None
    if dependencies:
        return work_models.WaitingForItemsToFinish(tuple(work_models.dependency_item(value) for value in dependencies))
    if state == work_models.AttemptState.PAUSED:
        return work_models.WaitingForHumanDecision("Which option does the maintainer choose?")
    return work_models.WaitingForOutsideCondition("The release window opens.")


@dataclass(frozen=True, slots=True)
class Case:
    attempt_state: str
    item_state: str
    brief: str
    stale: bool
    replacement: str
    dependencies: bool
    candidate: bool
    ready_review: bool
    reconciliation: str
    lineage: str
    pause_reason: bool
    decision_batch: bool


@dataclass(frozen=True, slots=True)
class MatrixRun:
    cases: int
    payloads: dict[str, list[Case]]
    failures: Counter[tuple[str, str]]
    crashes: list[tuple[Case, str]]
    unexpected_failures: list[tuple[Case, str]]
    violations: list[tuple[Case, str]]


def _context(
    state: query_models.NonterminalAttemptState,
    item_state: query_models.NonterminalItemState,
    brief: work_brief_models.AcceptedBrief,
    *,
    stale: bool,
    replacement: str,
    dependencies: tuple[work_models.Dependency, ...],
    candidate: bool,
    pause_reason: bool,
    decision_batch: bool,
) -> query_models.NonterminalAttemptContextFacts:
    small = isinstance(brief, work_brief_models.SmallWorkBrief)
    return query_models.NonterminalAttemptContextFacts(
        7,
        AttemptId("attempt-1"),
        "attempt-subject",
        WorkItemId("item-1"),
        state,
        "feature/item-1",
        "base-head",
        3,
        ACCEPTED_DIGEST,
        "candidate-1" if candidate else None,
        ArtifactRefId(1),
        query_models.AttemptContextItemFacts(
            WorkItemId("item-1"),
            "item-subject",
            item_state,
            4 if stale else 3,
            STALE_DIGEST if stale else ACCEPTED_DIGEST,
            SMALL_ROUTE if small else STANDARD_ROUTE,
            dependencies,
            None if replacement == "none" else 2,
            replacement != "unresolved",
            _unblocker(state, dependencies),
        ),
        BriefArtifactRef("brief", 1, "artifacts/briefs/item-1/1.json", "c" * 64, 1, work_models.ArtifactKind.BRIEF),
        "Waiting for the maintainer's choice." if pause_reason else None,
        DECISION_BATCH if decision_batch else None,
        query_models.AttemptAmendmentFacts((), (), None),
        False,
        work_models.BriefReviewBinding(
            ArtifactRefId(1),
            AttemptId("attempt-1"),
            ArtifactRefId(99),
            ArtifactRefId(1),
            work_models.BriefReviewBindingKind.DIRECT,
        )
        if not small
        else None,
    )


def _inspection(
    continuation: query_models.NonterminalAttemptContinuation, wire: contracts.NonterminalAttemptContinuation
) -> dict[str, contracts.JsonValue]:
    """Build the nonterminal inspection result exactly as pinboard_attempt_inspect does for this continuation."""
    return execution.wire_content(
        contracts.NonterminalAttemptInspectionSuccess(
            "pinboard-mcp-attempt-inspection-result/v2",
            "ok",
            wire,
            contracts.CandidateRecoveryAbsent(),
            contracts.CandidateReviewAbsent(),
            contracts.AcceptedBriefIdentity(
                1, f"{WORK_ROOT}/brief.json", "artifacts/briefs/item-1/1.json", "c" * 64, 1, 1, 3, ACCEPTED_DIGEST
            ),
            (),
            contracts.EvidenceAbsent(f"{WORK_ROOT}/attempts/attempt-1/result.md"),
            contracts.EvidenceAbsent(f"{WORK_ROOT}/attempts/attempt-1/review.md"),
            contracts.EvidenceAbsent(f"{WORK_ROOT}/attempts/attempt-1/blocker.md"),
            False,
            "unchanged",
            "safe-to-repeat",
            (),
            mcp_reads._review_launch_invocations(PROJECT_ROOT, WORK_ROOT, continuation),
            instructions.native_document("recovery-launch"),
            mcp_reads._attempt_turn_continuation(continuation),
        )
    )


REVIEW_ACCEPTANCE_ACTIONS = (
    b'{"target":"attempt","action_kind":"accept-checkpoint"}',
    b'{"target":"attempt","action_kind":"complete"}',
)


def relation_violations(continuation: contracts.NonterminalAttemptContinuation) -> list[str]:
    """Name each relation among a wire continuation's fields that its types cannot express and it breaks."""
    legal_actions = [msgspec.json.encode(action) for action in continuation.legal_actions]
    operation = continuation.next_operation
    violations: list[str] = []
    if not legal_actions:
        violations.append("no legal actions")
    if len(set(legal_actions)) != len(legal_actions):
        violations.append("duplicate legal actions")
    if (
        isinstance(
            operation,
            contracts.ActiveContinuationAction | contracts.ReviewContinuationAction | contracts.HeldContinuationAction,
        )
        and (selected := msgspec.json.encode(operation.action)) not in legal_actions
    ):
        violations.append(f"selected action {selected.decode()} is not a legal action")
    if isinstance(operation, contracts.ContinuationReview) and not any(
        action in legal_actions for action in REVIEW_ACCEPTANCE_ACTIONS
    ):
        violations.append("review-subagent selected without a legal accept-checkpoint or complete action")
    return violations


def _review_target_violation(
    context: query_models.NonterminalAttemptContextFacts, continuation: query_models.NonterminalAttemptContinuation
) -> str | None:
    """Name a review-subagent operation that targets another attempt or candidate, which the wire record omits."""
    operation = continuation.next_operation
    if isinstance(operation, query_models.ReviewContinuation) and (
        operation.attempt_id != continuation.attempt_id or operation.candidate_revision != context.candidate_revision
    ):
        return "review-subagent targets another attempt or candidate"
    return None


def _expected_failure(case: Case, code: DecisionFailureCode) -> bool:
    """A typed failure is expected for disagreement and for an unavailable reviewed-candidate correction or completion."""
    if case.attempt_state != case.item_state:
        return code == DecisionFailureCode.ITEM_STATUS_INCONSISTENT
    return (
        code == DecisionFailureCode.ACTION_NOT_AVAILABLE
        and case.attempt_state == work_models.AttemptState.REVIEW.value
        and case.ready_review
        and case.reconciliation.startswith(f"{query_models.IntegrationRelation.CANDIDATE_INTEGRATED.value}/terminal")
        and (case.stale or case.replacement == "unresolved")
    )


def run_matrix() -> MatrixRun:
    """Run every reachable case through the producer, projection and inspection result without a store."""
    payloads: dict[str, list[Case]] = {}
    failures: Counter[tuple[str, str]] = Counter()
    crashes: list[tuple[Case, str]] = []
    unexpected: list[tuple[Case, str]] = []
    violations: list[tuple[Case, str]] = []
    count = 0
    briefs = _briefs()
    reconciliations = _reconciliations()
    for state, item_state, (brief_label, brief) in itertools.product(ATTEMPT_STATES, ITEM_STATES, briefs):
        review = state == work_models.AttemptState.REVIEW
        for stale, replacement, has_dependencies, candidate, ready_review, pause_reason, batch in itertools.product(
            (False, True),
            ("none", "unresolved", "resolved"),
            (False, True),
            (True,) if review else (False, True),
            (False, True) if review else (False,),
            (False, True) if state == work_models.AttemptState.PAUSED else (False,),
            (False, True),
        ):
            dependencies = DEPENDENCIES if has_dependencies else ()
            context = _context(
                state,
                item_state,
                brief,
                stale=stale,
                replacement=replacement,
                dependencies=dependencies,
                candidate=candidate,
                pause_reason=pause_reason,
                decision_batch=batch,
            )
            for reconciliation_label, reconciliation in reconciliations:
                for lineage in _lineages(ready_review, reconciliation):
                    count += 1
                    case = Case(
                        state.value,
                        item_state.value,
                        brief_label,
                        stale,
                        replacement,
                        has_dependencies,
                        candidate,
                        ready_review,
                        reconciliation_label,
                        "absent" if lineage is None else lineage.value,
                        pause_reason,
                        batch,
                    )
                    try:
                        continuation = queries.project_nonterminal_attempt_continuation(
                            context, brief, reconciliation, lineage, ready_review
                        )
                        if isinstance(continuation, DecisionFailure):
                            failures[(continuation.code.value, continuation.message)] += 1
                            if not _expected_failure(case, continuation.code):
                                unexpected.append((case, continuation.message))
                            continue
                        wire = mcp_reads._mcp_attempt_continuation(continuation)
                        payload = _inspection(continuation, wire)
                    except (ValueError, TypeError, msgspec.ValidationError) as error:
                        crashes.append((case, f"{type(error).__name__}: {error}"))
                        continue
                    if (target_violation := _review_target_violation(context, continuation)) is not None:
                        violations.append((case, target_violation))
                    violations.extend((case, violation) for violation in relation_violations(wire))
                    payloads.setdefault(json.dumps(payload, sort_keys=True), []).append(case)
    return MatrixRun(count, payloads, failures, crashes, unexpected, violations)


async def _advertised_rejections(server: MCPServer, payloads: dict[str, list[Case]]) -> list[tuple[Case, str]]:
    rejected: list[tuple[Case, str]] = []
    async with Client(server) as client:
        for encoded, cases in payloads.items():
            try:
                await client.session.validate_tool_result(
                    mcp_server.ATTEMPT_INSPECT_TOOL,
                    CallToolResult(content=[], structured_content=json.loads(encoded)),
                )
            except RuntimeError as error:
                rejected.append((cases[0], str(error)))
    return rejected


def _always_review_subagent(
    attempt_id: str, candidate_revision: str, actions: tuple[decision_models.ReviewAttemptLegalAction, ...]
) -> query_models.ReviewContinuation:
    """A deliberately broken selection that reviews a candidate even when accepting its review is not legal."""
    del actions
    return query_models.ReviewContinuation(attempt_id, candidate_revision, "runtime-subagent")


class AttemptContinuationMatrixTests(unittest.TestCase):
    matrix: ClassVar[MatrixRun]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.matrix = run_matrix()

    def test_every_reachable_continuation_validates_against_the_advertised_inspect_schema(self) -> None:
        run = self.matrix

        self.assertEqual([], run.crashes[:5], f"{len(run.crashes)} cases crashed")
        self.assertEqual([], run.unexpected_failures[:5], f"{len(run.unexpected_failures)} unexpected failures")
        disagreement = sum(count for (code, _), count in run.failures.items() if code == "ITEM_STATUS_INCONSISTENT")
        self.assertGreater(disagreement, 0)
        with native_tools() as native:
            rejected = asyncio.run(_advertised_rejections(native.server, run.payloads))
        self.assertEqual([], rejected[:5], f"{len(rejected)} distinct payloads failed the advertised schema")

    def test_every_reachable_continuation_holds_its_field_relations(self) -> None:
        run = self.matrix
        kinds = {json.loads(encoded)["continuation"]["next_operation"]["kind"] for encoded in run.payloads}

        self.assertEqual([], run.violations[:5], f"{len(run.violations)} relation violations")
        self.assertLessEqual({"action", "review-subagent"}, kinds)

    def test_a_broken_review_selection_fails_the_relation_check(self) -> None:
        with mock.patch.object(queries, "_select_unreviewed_review_operation", _always_review_subagent):
            broken = run_matrix()

        self.assertIn(
            "review-subagent selected without a legal accept-checkpoint or complete action",
            {violation for _, violation in broken.violations},
        )
        self.assertTrue(all(case.attempt_state == "review" and not case.ready_review for case, _ in broken.violations))

    def test_the_relation_check_rejects_a_missing_or_duplicated_legal_action(self) -> None:
        brief = example_work_brief()
        context = _context(
            work_models.AttemptState.ACTIVE,
            stored_state.StoredWorkItemState.ACTIVE,
            brief,
            stale=False,
            replacement="none",
            dependencies=(),
            candidate=False,
            pause_reason=False,
            decision_batch=False,
        )
        continuation = queries.project_nonterminal_attempt_continuation(context, brief, None, None, False)
        if isinstance(continuation, DecisionFailure):
            self.fail(continuation.message)
        selected = mcp_reads._mcp_attempt_continuation(continuation)
        if not isinstance(selected, contracts.ActiveAttemptContinuation):
            self.fail(f"an active attempt projected {type(selected).__name__}")
        action = msgspec.json.encode(selected.next_operation.action)
        legal_actions = selected.legal_actions
        others = tuple(value for value in legal_actions if msgspec.json.encode(value) != action)

        self.assertEqual([], relation_violations(selected))
        self.assertEqual(
            [f"selected action {action.decode()} is not a legal action"],
            relation_violations(msgspec.structs.replace(selected, legal_actions=others)),
        )
        self.assertEqual(
            ["duplicate legal actions"],
            relation_violations(msgspec.structs.replace(selected, legal_actions=(*legal_actions, legal_actions[0]))),
        )
        self.assertIn("no legal actions", relation_violations(msgspec.structs.replace(selected, legal_actions=())))


class PausedTerminalAttemptInspectionTests(CheckpointPackageSupport):
    def test_paused_terminal_attempt_waits_for_dependencies_through_the_advertised_inspection(self) -> None:
        fixture = self.terminalize_brief(self.active_fixture())
        paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {"reason": "Wait for the release window.", "unblocker": HOLD_UNBLOCKER},
        )
        self.assertEqual("committed", paused["status"], paused)

        inspection = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )

        continuation = self.json_object(inspection["continuation"])
        self.assertEqual(
            {
                "state": "paused",
                "schema": "pinboard-attempt-continuation/v2",
                "attempt_id": "work-a-1",
                "item_id": "work-a",
                "revision": continuation["revision"],
                "owner_task_id": fixture.brief.owner_task_id,
                "terminal": False,
                "user_input_required": False,
                "next_operation": {"kind": "wait-for-dependencies", "dependencies": ["work-c"]},
                "legal_actions": [
                    {"target": "attempt", "action_kind": "complete"},
                    {"target": "item", "action_kind": "record-replacement"},
                    {"target": "item", "action_kind": "revise-item"},
                    {"target": "attempt", "action_kind": "rebind-attempt"},
                ],
                "forbidden_routes": ["create-user-task", "wake-user-task", "return-ownership-to-parent"],
                "decision_batch": None,
                "pause_reason": "Wait for the release window.",
                "unblocker": HOLD_UNBLOCKER,
            },
            continuation,
        )


if __name__ == "__main__":
    unittest.main()
