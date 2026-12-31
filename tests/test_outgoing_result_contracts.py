"""Producer-emitted results validate against the advertised schemas, and each closed correlation now rejects.

One shared SDK client session validates a producer payload for every member of every outgoing record whose type or
advertised schema the contract audit changed. Each payload is also decoded into the member it is named after, so a
flow that silently produced a sibling member fails instead of leaving that member unvalidated.
"""

import dataclasses
import json
import subprocess
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard.adapters import candidate_evidence, dispatch_operations
from pinboard.adapters.files import contributor_traces, root
from pinboard.adapters.files.models import ViewRefreshResult, ViewWarning
from pinboard.adapters.native_inputs import NativeLaunchProjectionWarning
from pinboard.adapters.sqlite.errors import SQLiteWriteUnconfirmed, StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import service
from pinboard.application.artifact_publication import (
    ArtifactAcceptanceFailure,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
)
from pinboard.application.artifacts import PreparedArtifactIdentity
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.domain import initiatives, work_models
from pinboard.domain.errors import ChangedSurface, DecisionFailure, DecisionFailureCode, FailureFact, RetryDisposition
from pinboard.domain.identifiers import AttemptId, HistoryId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import consolidation_contracts, contracts, initiative_contracts, initiative_operations
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import job_operations as mcp_jobs
from pinboard.mcp import mutation_operations as mcp_mutations
from pinboard.mcp import server as mcp_server
from tests import (
    test_cancellation,
    test_consolidation,
    test_correction_source_review,
    test_mcp_jobs,
    test_mcp_schema_failures,
)
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import call_advertised_tool, validate_advertised_result
from tests.sqlite_support import block_sqlite_commit
from tests.support import HOLD_UNBLOCKER, JsonObject, JsonValue
from tests.work_brief_support import CHECKPOINT_ID

WARNING = ViewRefreshResult(12, ViewWarning("Generated views need repair.", "Run 'pinboard views rebuild'."))
ACCEPTANCE_FAULT = StorageError(StorageErrorCode.BUSY, "database unavailable", retryable=True)
UNCONFIRMED_WRITE = SQLiteWriteUnconfirmed(StorageErrorCode.OPERATION_FAILED, "Unable to verify the commit.")

# A committed transition omits its unset local cleanup on the wire, and its record declares no default that could
# decode that omission, so its member is identified by its status instead of by decoding.
TRANSITION_STATUS: dict[type[msgspec.Struct], str] = {
    contracts.TransitionCommitted: "committed",
    contracts.TransitionCommittedWithWarning: "committed-with-warning",
}

# Each live continuation member is identified by the state tag of an inspection's nested continuation.
CONTINUATION_STATE = {
    f"NonterminalAttemptInspectionSuccess/{state}": state for state in ("review", "active", "paused", "blocked")
}

type Emitted = tuple[str, type[msgspec.Struct], JsonObject]


def _content[Result: msgspec.Struct](result: mcp_execution.TypedOperationResult[Result]) -> JsonObject:
    content: JsonObject = json.loads(json.dumps(mcp_execution.wire_content(result.record)))
    return content


def _git(cwd: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@contextmanager
def _views(*, warned: bool) -> Generator[None]:
    """Optionally make the producer's view refresh report a repair warning after its commit."""
    if not warned:
        yield
        return
    with patch.object(mcp_common, "_refresh_affected_views", return_value=WARNING):
        yield


class OutgoingResultContractTest(CheckpointPackageSupport):
    def test_emitted_members_validate_and_closed_correlations_reject(self) -> None:
        emitted: dict[str, Emitted] = {}
        emitted |= self.job_failures()
        emitted |= self.initiative_results()
        emitted |= self.lifecycle_results(self.checkpoint_fixture())
        emitted |= self.board_results(self.checkpoint_fixture())
        emitted |= self.held_results()
        emitted |= self.dispatch_results()
        emitted |= self.correction_results()
        emitted |= self.proposed_return_results()
        emitted |= self.landing_results()
        emitted |= self.schema_unsupported_results()
        for member, state in CONTINUATION_STATE.items():
            _tool, _record_type, inspection = emitted[member]
            self.assertEqual(state, self.json_object(inspection["continuation"])["state"], inspection)
        for member, (_tool, record_type, payload) in emitted.items():
            with self.subTest(member=member):
                status = TRANSITION_STATUS.get(record_type)
                if status is None:
                    msgspec.convert(payload, type=record_type, strict=True)
                else:
                    self.assertEqual(status, payload["status"], payload)
        tool, _, proposed = emitted["ProposedReturnContextReady"]
        drifts = self.drifts(emitted) | {
            "proposed read reports a changed state": (tool, proposed | {"state_changed": True}),
            "proposed read claims historical return schema": (
                tool,
                proposed | {"schema": "pinboard-return-context/v2"},
            ),
        }

        for member, (tool, _record_type, payload) in emitted.items():
            with self.subTest(member=member):
                validate_advertised_result(tool, payload)
        for drift, (tool, payload) in drifts.items():
            with self.subTest(drift=drift), self.assertRaises(RuntimeError):
                validate_advertised_result(tool, payload)

        tool, _, schema_refusal = emitted["TracePreflightSchemaRefusal"]
        # A schema refusal always carries its mismatch. Ordinary failures can be corrected or retried.
        for drift in (
            schema_refusal | {"retry": "correct-input"},
            schema_refusal | {"retry": "retry-same-input"},
            schema_refusal | {"schema_mismatch": None},
        ):
            with self.subTest(preflight_drift=drift):
                for record_type in (contracts.TracePreflightResult, contracts.TracePreflightSchemaRefusal):
                    with self.assertRaises(msgspec.ValidationError):
                        msgspec.convert(drift, type=record_type, strict=True)
                with self.assertRaises(RuntimeError):
                    validate_advertised_result(tool, drift)

    @staticmethod
    def busy_drifts(emitted: dict[str, Emitted]) -> dict[str, tuple[str, JsonObject]]:
        drifts: dict[str, tuple[str, JsonObject]] = {}
        for member, file_failure in (
            ("BriefPublicationBusy", "ARTIFACT_PUBLICATION_FAILED"),
            ("DispatchBusyAfterPublication", "ARTIFACT_PUBLICATION_FAILED"),
            ("TransitionStorageBusy", "STORAGE_IO_ERROR"),
        ):
            tool, _, busy = emitted[member]
            for code in ("ACTION_NOT_AVAILABLE", file_failure):
                drifts[f"{member} recommends replay after {code}"] = (tool, busy | {"code": code})
        for member in ("BriefReviewBusy", "CandidateReviewRecordBusy"):
            tool, _, busy = emitted[member]
            drifts[f"{member} claims an artifact write after rolled-back acceptance"] = (
                tool,
                busy | {"changed_surfaces": ["immutable-artifact"]},
            )
        return drifts

    def drifts(self, emitted: dict[str, Emitted]) -> dict[str, tuple[str, JsonObject]]:
        """Return one payload per closed correlation that the advertised schema admitted before the audit."""

        def payload(member: str) -> tuple[str, JsonObject]:
            tool, _record_type, value = emitted[member]
            return tool, value

        drifts = self.busy_drifts(emitted)
        for member in ("TransitionCommitted", "AttemptAuthorityCommitted", "Committed", "DispositionCommitted"):
            tool, valid = payload(member)
            drifts[f"{member} claims a warning status without a warning"] = (
                tool,
                valid | {"status": "committed-with-warning"},
            )
            warned_tool, warned = payload(f"{member}WithWarning")
            drifts[f"{member}WithWarning drops its warning"] = (warned_tool, warned | {"warning": None})
        tool, rejected = payload("Rejected")
        drifts["initiative rejection reports a changed state"] = (tool, rejected | {"state_changed": True})
        tool, read = payload("ReadResult")
        drifts["initiative read reports a changed state"] = (tool, read | {"state_changed": True})
        tool, review_rejected = payload("ReviewJobRejected")
        drifts["review job rejection carries an undeclared code"] = (tool, review_rejected | {"code": "NOT_A_CODE"})
        drifts["review job rejection carries a dispatch code"] = (
            tool,
            review_rejected | {"code": "DISPATCH_ACTION_INVALID"},
        )
        tool, dispatch_rejected = payload("DispatchRejected")
        drifts["dispatch rejection carries an undeclared code"] = (tool, dispatch_rejected | {"code": "NOT_A_CODE"})
        tool, review_failed = payload("ReviewJobFailedAfterPublication")
        for code in ("REVIEW_JOB_PREPARATION_FAILED", "REVIEW_PROMPT_PUBLICATION_FAILED"):
            drifts[f"review job publication failure claims unproduced {code}"] = (tool, review_failed | {"code": code})
        tool, dispatch_failed = payload("DispatchFailedAfterPublication")
        drifts["dispatch publication failure carries an undeclared code"] = (
            tool,
            dispatch_failed | {"code": "NOT_A_CODE"},
        )
        tool, dispatch_uncertain = payload("DispatchWriteUnconfirmed")
        drifts["dispatch uncertainty duplicates ledger surfaces"] = (
            tool,
            dispatch_uncertain | {"changed_surfaces": ["ledger", "ledger"]},
        )
        drifts["dispatch uncertainty claims an accepted reference without the ledger"] = (
            tool,
            dispatch_uncertain | {"changed_surfaces": ["accepted-artifact-reference"]},
        )
        tool, binding_uncertain = payload("DispatchBindingWriteUnconfirmed")
        drifts["dispatch binding uncertainty claims a binding commit"] = (
            tool,
            binding_uncertain | {"changed_surfaces": ["ledger"]},
        )
        drifts["dispatch binding uncertainty claims an unaccepted review"] = (
            tool,
            binding_uncertain | {"changed_surfaces": ["immutable-artifact"]},
        )
        tool, review_uncertain = payload("ReviewJobWriteUnconfirmed")
        drifts["review job uncertainty claims a committed reference"] = (
            tool,
            review_uncertain | {"changed_surfaces": ["accepted-artifact-reference", "ledger"]},
        )
        drifts["review job uncertainty repeats immutable publication"] = (
            tool,
            review_uncertain | {"changed_surfaces": ["immutable-artifact", "immutable-artifact"]},
        )
        tool, ready = payload("ReviewJobReady")
        drifts["published review job names a partial surface set"] = (tool, ready | {"changed_surfaces": ["ledger"]})
        packet = self.json_object(ready["verification_packet"])
        shape = self.json_object(packet["diff_shape"])
        shape_drifts: dict[str, JsonObject] = {
            "unavailable retouch history names a source": {
                "retouch_history": {"kind": "unavailable", "source": "commits"}
            },
            "observed retouch history names an unknown source": {
                "retouch_history": {"kind": "observed", "source": "checkout", "hotspots": []}
            },
            "elevated diff shape lacks a trigger": {"signal": {"kind": "elevated", "triggers": []}},
            "correction delta lacks its modified-path evidence": {
                "round_delta": {"newly_added_files": [], "delta_directory_clusters": []}
            },
        }
        for description, change in shape_drifts.items():
            drifts[description] = (tool, ready | {"verification_packet": packet | {"diff_shape": shape | change}})
        tool, unchanged = payload("ReviewJobReadyUnchanged")
        drifts["unchanged review job reports a commit"] = (
            tool,
            unchanged | {"state_changed": True, "effect": "committed", "retry": "do-not-retry"},
        )
        tool, recorded = payload("CandidateReviewRecorded")
        drifts["recorded review names only the artifact"] = (
            tool,
            recorded | {"changed_surfaces": ["immutable-artifact"]},
        )
        tool, restored = payload("CandidateRestoreUnchanged")
        drifts["unchanged restore names the source checkout"] = (
            tool,
            restored | {"changed_surfaces": ["source-checkout"]},
        )
        tool, commissioned = payload("LandingDifferenceCommissioned")
        prompt = self.json_object(commissioned["prompt_reference"])
        drifts["landing commission reports a created prompt without its artifact surface"] = (
            tool,
            commissioned | {"prompt_reference": prompt | {"artifact_created": True}},
        )
        tool, commissioned_again = payload("LandingDifferenceCommissionedUnchanged")
        drifts["unchanged landing commission reports an accepted prompt"] = (
            tool,
            commissioned_again
            | {"prompt_reference": self.json_object(commissioned_again["prompt_reference"]) | {"ledger_changed": True}},
        )
        return drifts

    def job_failures(self) -> dict[str, Emitted]:
        published = PublishedFailureDetails(
            (),
            (),
            (ChangedSurface.ACCEPTED_ARTIFACT_REFERENCE, ChangedSurface.LEDGER),
            (),
            AggregateViewScope.BOARD_AND_MAP,
            RetryDisposition.DO_NOT_RETRY,
        )
        rejection: DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] = DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "The action is unavailable.", None
        )
        dispatch_rejection = dispatch_operations.DispatchFailure(
            dispatch_operations.DispatchErrorCode.DISPATCH_ACTION_INVALID, "The receipt is invalid.", None
        )
        late = NativeLaunchProjectionWarning("The native projection could not be written.", published)

        def dispatch(value: mcp_jobs.JobFailure, record_type: type[msgspec.Struct]) -> Emitted:
            failure = mcp_jobs._dispatch_job_failure("/project", "/work", "work-a-1", value, None)
            return mcp_server.DISPATCH_TOOL, record_type, _content(failure)

        def review(
            value: mcp_jobs.ReviewJobFailure,
            record_type: type[msgspec.Struct],
        ) -> Emitted:
            failure = mcp_jobs._review_job_failure("/project", "/work", "work-a-1", value, None)
            return mcp_server.REVIEW_JOB_TOOL, record_type, _content(failure)

        selector = "artifacts/evidence/ready/1.json"
        identity = PreparedArtifactIdentity(selector, "0" * 64, 1)
        unconfirmed = ArtifactAcceptanceFailure(
            identity,
            UNCONFIRMED_WRITE,
            UnconfirmedWriteDetails(
                (),
                (),
                (),
                (),
                AggregateViewScope.BOARD_ONLY,
                RetryDisposition.DO_NOT_RETRY,
            ),
        )
        busy = ArtifactAcceptanceFailure(
            identity,
            ACCEPTANCE_FAULT,
            dataclasses.replace(
                published,
                observed=(FailureFact("published_artifact_selector", selector),),
                retry=RetryDisposition.RETRY_SAME_INPUT,
            ),
        )
        return {
            "DispatchRejected": dispatch(dispatch_rejection, contracts.DispatchRejected),
            "DispatchRejected/decision": dispatch(rejection, contracts.DispatchRejected),
            "ReviewJobRejected": review(rejection, contracts.ReviewJobRejected),
            "DispatchFailedAfterPublication": dispatch(late, contracts.DispatchFailedAfterPublication),
            "ReviewJobFailedAfterPublication": review(late, contracts.ReviewJobFailedAfterPublication),
            "DispatchWriteUnconfirmed": dispatch(unconfirmed, contracts.DispatchWriteUnconfirmed),
            "ReviewJobWriteUnconfirmed": review(unconfirmed, contracts.ReviewJobWriteUnconfirmed),
            "DispatchBusyAfterPublication": dispatch(busy, contracts.DispatchBusyAfterPublication),
            "BriefPublicationBusy": (
                mcp_server.BRIEF_PUBLISH_TOOL,
                contracts.BriefPublicationInfrastructureUnchangedFailure,
                _content(
                    mcp_mutations._brief_publication_failed(
                        ArtifactAcceptanceFailure(
                            identity,
                            ACCEPTANCE_FAULT,
                            UnpublishedFailureDetails((), (), RetryDisposition.RETRY_SAME_INPUT),
                        )
                    )
                ),
            ),
        }

    def initiative_results(self) -> dict[str, Emitted]:
        tool = mcp_server.INITIATIVE_TOOL
        identifier = initiatives.InitiativeId("roadmap-goal")
        warning = WARNING.warning
        assert warning is not None
        return {
            "Rejected": (
                tool,
                initiative_contracts.Rejected,
                _content(
                    initiative_operations.rejected(initiatives.RejectionCode.INITIATIVE_NOT_FOUND, "It is absent.")
                ),
            ),
            "Committed": (
                tool,
                initiative_contracts.Committed,
                _content(initiative_operations._initiative_committed(identifier, (3, None))),
            ),
            "CommittedWithWarning": (
                tool,
                initiative_contracts.CommittedWithWarning,
                _content(initiative_operations._initiative_committed(identifier, (3, warning))),
            ),
            "DispositionCommitted": (
                tool,
                initiative_contracts.DispositionCommitted,
                _content(initiative_operations._disposition_committed("work-a", "mark-off-roadmap", (3, None))),
            ),
            "DispositionCommittedWithWarning": (
                tool,
                initiative_contracts.DispositionCommittedWithWarning,
                _content(initiative_operations._disposition_committed("work-a", "mark-off-roadmap", (3, warning))),
            ),
        }

    def inspect(self, fixture: CheckpointFixture) -> JsonObject:
        return call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "reconciliation": None,
            },
        )

    def lifecycle_results(self, fixture: CheckpointFixture) -> dict[str, Emitted]:
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        token = mcp_execution.CancellationToken()
        human = {"human": "Reviewer", "date": "2026-12-09", "reason": "Track the goal.", "actor_task_id": "owner"}
        created = initiative_operations.operate(
            {
                "request": roots
                | human
                | {
                    "operation": "create",
                    "actor_host_id": "local",
                    "initiative_id": "roadmap-goal",
                    "title": "Roadmap goal",
                    "goal": "Ship the goal.",
                    "rationale": "It matters.",
                    "success_signal": "It ships.",
                    "project_references": [],
                }
            },
            token,
        )
        self.assertEqual("committed", _content(created)["status"])
        read = initiative_operations.operate(
            {"request": roots | {"operation": "read", "initiative_id": "roadmap-goal"}}, token
        )
        roadmap = initiative_operations.operate({"request": roots | {"operation": "roadmap"}}, token)
        review_inspection = self.inspect(fixture)
        self.assertIsNotNone(review_inspection["review_launch"], review_inspection)

        lease = self.native_attempt_acquire(fixture, "contract-worker")
        renewal = {
            "request": roots
            | {
                "operation": "renew",
                "attempt_id": fixture.brief.attempt_id,
                "lease_id": lease["lease_id"],
                "generation": lease["generation"],
                "ttl_seconds": 300,
            }
        }
        with _views(warned=True):
            renewed = _content(mcp_mutations._attempt_authority(renewal, token))
        candidate = fixture.candidate_revision
        first = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        repeated = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        with patch.object(SQLiteWorkStore, "accept_artifact_reference", side_effect=ACCEPTANCE_FAULT):
            review_fault = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        prompt = self.json_object(first["prompt_reference"])
        record = {
            **roots,
            "review": self.ready_review_request(fixture, candidate, "contract-reviewer", str(prompt["sha256"])),
        }
        with block_sqlite_commit(fixture.work / "state.sqlite3"):
            record_busy = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, record)
        self.assertEqual(
            ("ARTIFACT_ACCEPTANCE_FAILED", "retry-same-input", []),
            (record_busy["code"], record_busy["retry"], record_busy["changed_surfaces"]),
        )
        recorded = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, record)
        recorded_again = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, record)
        restore = roots | {"attempt_id": fixture.brief.attempt_id, "candidate": candidate}
        restored_unchanged = fixture.call_native_tool(mcp_server.CANDIDATE_RESTORE_TOOL, restore)
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "checkout"
        _git(fixture.project, "clone", "-q", str(fixture.project), str(target))
        self.run_json_cli("--project-root", str(target), "init")
        elsewhere = restore | {"project_root": str(target)}
        unverified = root.CandidateRestoreVerificationFailure(
            root.RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "The restored checkout changed."
        )
        with patch.object(candidate_evidence.root, "restore_working_tree_candidate", return_value=unverified):
            restore_failed = fixture.call_native_tool(mcp_server.CANDIDATE_RESTORE_TOOL, elsewhere)
        restored = fixture.call_native_tool(mcp_server.CANDIDATE_RESTORE_TOOL, elsewhere)
        action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
        with _views(warned=True):
            warned_transition = self.transition_result(fixture, action, {"reason": "Correct the contract."})
        active_inspection = self.inspect(fixture)
        self.assertIsNone(active_inspection["review_launch"], active_inspection)
        transition, transition_busy, transition_uncertain = self.submit_correction(fixture, roots)
        initiative = mcp_server.INITIATIVE_TOOL
        authority = mcp_server.ATTEMPT_AUTHORITY_TOOL
        review = mcp_server.REVIEW_JOB_TOOL
        restore_tool = mcp_server.CANDIDATE_RESTORE_TOOL
        inspection = mcp_server.ATTEMPT_INSPECT_TOOL
        return {
            "ReadResult": (initiative, initiative_contracts.ReadResult, _content(read)),
            "RoadmapResult": (initiative, initiative_contracts.RoadmapResult, _content(roadmap)),
            "NonterminalAttemptInspectionSuccess/review": (
                inspection,
                contracts.NonterminalAttemptInspectionSuccess,
                review_inspection,
            ),
            "NonterminalAttemptInspectionSuccess/active": (
                inspection,
                contracts.NonterminalAttemptInspectionSuccess,
                active_inspection,
            ),
            "AttemptAuthorityCommitted": (authority, contracts.AttemptAuthorityCommitted, lease),
            "AttemptAuthorityCommittedWithWarning": (
                authority,
                contracts.AttemptAuthorityCommittedWithWarning,
                renewed,
            ),
            "ReviewJobReady": (review, contracts.ReviewJobReady, first),
            "ReviewJobReadyUnchanged": (review, contracts.ReviewJobReadyUnchanged, repeated),
            "ReviewJobInfrastructureFailure": (review, contracts.ReviewJobInfrastructureFailure, review_fault),
            "CandidateReviewRecorded": (review, contracts.CandidateReviewRecorded, recorded),
            "CandidateReviewRecordBusy": (review, contracts.ReviewJobInfrastructureFailure, record_busy),
            "CandidateReviewRecordedUnchanged": (review, contracts.CandidateReviewRecordedUnchanged, recorded_again),
            "CandidateRestoreUnchanged": (restore_tool, contracts.CandidateRestoreUnchanged, restored_unchanged),
            "CandidateRestoreFailed": (restore_tool, contracts.CandidateRestoreFailed, restore_failed),
            "CandidateRestoreReady": (restore_tool, contracts.CandidateRestoreReady, restored),
            "TransitionCommittedWithWarning": (
                mcp_server.TRANSITION_TOOL,
                contracts.TransitionCommittedWithWarning,
                warned_transition,
            ),
            "TransitionWriteUnconfirmed": (
                mcp_server.TRANSITION_TOOL,
                contracts.TransitionWriteUnconfirmed,
                transition_uncertain,
            ),
            "TransitionStorageBusy": (
                mcp_server.TRANSITION_TOOL,
                contracts.TransitionStorageBusy,
                transition_busy,
            ),
            "TransitionCommitted": (mcp_server.TRANSITION_TOOL, contracts.TransitionCommitted, transition),
        }

    def submit_correction(
        self, fixture: CheckpointFixture, roots: JsonObject
    ) -> tuple[JsonObject, JsonObject, JsonObject]:
        (fixture.project / "tracked.txt").write_text("corrected\n", encoding="utf-8")
        observed = fixture.call_native_tool(
            mcp_server.CANDIDATE_OBSERVE_TOOL, roots | {"attempt_id": fixture.brief.attempt_id}
        )
        corrector = self.native_attempt_acquire(fixture, "contract-corrector")
        submit = self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=corrector)
        with block_sqlite_commit(fixture.work / "state.sqlite3"):
            transition_busy = self.transition_result(fixture, submit, {"candidate": observed["candidate"]})
        with patch.object(service, "decide_and_commit_review_submission", side_effect=UNCONFIRMED_WRITE):
            transition_uncertain = self.transition_result(fixture, submit, {"candidate": observed["candidate"]})
        self.assertEqual([], transition_uncertain["changed_surfaces"])
        transition = self.transition_result(fixture, submit, {"candidate": observed["candidate"]})
        return transition, transition_busy, transition_uncertain

    def held_results(self) -> dict[str, Emitted]:
        """Inspect one returned attempt held by pause and another held by block."""
        held: dict[str, Emitted] = {}
        holds: tuple[tuple[str, str, JsonObject], ...] = (
            ("pause", "paused", {"reason": "Hold the attempt.", "unblocker": HOLD_UNBLOCKER}),
            ("block", "blocked", {"unblocker": HOLD_UNBLOCKER}),
        )
        for hold, state, payload in holds:
            fixture = self.checkpoint_fixture()
            attempt = fixture.brief.attempt_id
            returned: JsonObject = {"reason": "Return before holding."}
            for action, action_payload in (("return-for-correction", returned), (hold, payload)):
                result = self.transition_result(
                    fixture, self.project_action(fixture, f"{action}:{attempt}"), action_payload
                )
                self.assertEqual("committed", result["status"], result)
            held[f"NonterminalAttemptInspectionSuccess/{state}"] = (
                mcp_server.ATTEMPT_INSPECT_TOOL,
                contracts.NonterminalAttemptInspectionSuccess,
                self.inspect(fixture),
            )
        return held

    def board_results(self, fixture: CheckpointFixture) -> dict[str, Emitted]:
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        live: list[JsonValue] = [item.item_id for item in fixture.store.read_overview_page(0, 25).items]
        order: JsonObject = {
            "request": roots
            | {
                "actor_task_id": "contract-owner",
                "actor_host_id": "local",
                "order": {"schema": "pinboard-live-order/v1", "expected_order": live, "requested_order": live},
            }
        }
        ordered = call_advertised_tool(mcp_server.ORDER_TOOL, order)
        with _views(warned=True):
            ordered_warned = call_advertised_tool(mcp_server.ORDER_TOOL, order)
        placement: JsonObject = {
            "request": roots
            | {
                "actor_task_id": "contract-owner",
                "actor_host_id": "local",
                "order": {"schema": "pinboard-live-order-place/v1", "moves": [{"target": "top", "item_id": live[0]}]},
            }
        }
        placed = call_advertised_tool(mcp_server.ORDER_TOOL, placement)
        with _views(warned=True):
            placed_warned = call_advertised_tool(mcp_server.ORDER_TOOL, placement)
        placement_rejected = call_advertised_tool(
            mcp_server.ORDER_TOOL,
            {
                "request": roots
                | {
                    "actor_task_id": "contract-owner",
                    "actor_host_id": "local",
                    "order": {
                        "schema": "pinboard-live-order-place/v1",
                        "moves": [{"target": "top", "item_id": "absent"}],
                    },
                }
            },
        )
        preparation = roots | {"item_id": "work-c"}
        started = call_advertised_tool(
            mcp_server.PREPARATION_AUTHORITY_TOOL,
            {
                "request": preparation
                | {"operation": "start", "task_id": "contract-preparer", "host_id": "local", "ttl_seconds": 600}
            },
        )
        with _views(warned=True):
            renewed = call_advertised_tool(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                {
                    "request": preparation
                    | {
                        "operation": "renew",
                        "lease_id": started["lease_id"],
                        "generation": started["generation"],
                        "ttl_seconds": 600,
                    }
                },
            )

        consolidation = test_consolidation.ConsolidationTest()
        cancellation = test_cancellation.CancellationTest()
        for item in ("source-a", "source-b", "source-c", "source-d", "cancel-a", "cancel-b"):
            consolidation.create(fixture, item)
        consolidated: list[JsonObject] = []
        for sources, campaign in ((("source-a", "source-b"), "campaign-a"), (("source-c", "source-d"), "campaign-b")):
            selection = consolidation.selection(fixture, sources, campaign, True)
            preview = consolidation.preview(fixture, selection)
            self.assertEqual("ok", preview["status"], preview)
            with _views(warned=bool(consolidated)):
                consolidated.append(consolidation.confirm(fixture, selection, preview))
        cancelled: list[JsonObject] = []
        for item in ("cancel-a", "cancel-b"):
            preview = cancellation.preview(fixture, item)
            with _views(warned=bool(cancelled)):
                cancelled.append(cancellation.confirm(fixture, item, preview))

        brief_reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert brief_reference is not None
        export: JsonObject = {
            "request": roots
            | {
                "brief_artifact_ref_id": int(brief_reference.artifact_ref_id),
                "destination": str(fixture.work / "draft.json"),
                "base_revision": None,
                "source_plan": None,
            }
        }
        exported = call_advertised_tool(mcp_server.BRIEF_DRAFT_EXPORT_TOOL, export)
        exported_again = call_advertised_tool(mcp_server.BRIEF_DRAFT_EXPORT_TOOL, export)
        plan: JsonObject = {
            "request": roots
            | {
                "operation": "plan-to-file",
                "manifest": {
                    "schema": "pinboard-brief-sources/v1",
                    "sources": [{"authority_id": "tracked", "selector": "tracked.txt", "families": ["contract"]}],
                },
                "max_batch_bytes": 24_000,
                "destination": str(fixture.work / "plan.json"),
            }
        }
        planned = call_advertised_tool(mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL, plan)
        planned_again = call_advertised_tool(mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL, plan)
        preview = call_advertised_tool(mcp_server.PARALLEL_PREVIEW_TOOL, {"request": roots | {"selection": "all-safe"}})
        brief = self.json_object(msgspec.to_builtins(fixture.brief))
        self.json_object(self.json_object(brief["checkpoint"])["architecture_impact"])["kind"] = "unsupported"
        impact_rejected = call_advertised_tool(mcp_server.BRIEF_PUBLISH_TOOL, roots | {"brief": brief})
        trace_results = self.trace_preflight_failures(fixture)

        authority = mcp_server.PREPARATION_AUTHORITY_TOOL
        consolidate = mcp_server.CONSOLIDATE_TOOL
        export_tool = mcp_server.BRIEF_DRAFT_EXPORT_TOOL
        plan_tool = mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL
        return {
            "OrderCommitted": (mcp_server.ORDER_TOOL, contracts.OrderCommitted, ordered),
            "OrderCommittedWithWarning": (mcp_server.ORDER_TOOL, contracts.OrderCommittedWithWarning, ordered_warned),
            "PlacementCommitted": (mcp_server.ORDER_TOOL, contracts.PlacementCommitted, placed),
            "PlacementCommittedWithWarning": (
                mcp_server.ORDER_TOOL,
                contracts.PlacementCommittedWithWarning,
                placed_warned,
            ),
            "OrderRejected": (mcp_server.ORDER_TOOL, contracts.OrderRejected, placement_rejected),
            "PreparationAuthorityCommitted": (authority, contracts.PreparationAuthorityCommitted, started),
            "PreparationAuthorityCommittedWithWarning": (
                authority,
                contracts.PreparationAuthorityCommittedWithWarning,
                renewed,
            ),
            "consolidation/Committed": (consolidate, consolidation_contracts.Committed, consolidated[0]),
            "consolidation/CommittedWithWarning": (
                consolidate,
                consolidation_contracts.CommittedWithWarning,
                consolidated[1],
            ),
            "CancellationCommitted": (mcp_server.CANCEL_TOOL, contracts.CancellationCommitted, cancelled[0]),
            "CancellationCommittedWithWarning": (
                mcp_server.CANCEL_TOOL,
                contracts.CancellationCommittedWithWarning,
                cancelled[1],
            ),
            "BriefDraftExportSuccess": (export_tool, contracts.BriefDraftExportSuccess, exported),
            "BriefDraftExportUnchanged": (export_tool, contracts.BriefDraftExportUnchanged, exported_again),
            "BriefSourcePlanOutputResult": (plan_tool, contracts.BriefSourcePlanOutputResult, planned),
            "BriefSourcePlanOutputUnchanged": (plan_tool, contracts.BriefSourcePlanOutputUnchanged, planned_again),
            "ParallelPreviewSuccess": (mcp_server.PARALLEL_PREVIEW_TOOL, contracts.ParallelPreviewSuccess, preview),
            "BriefArchitectureImpactRejected": (
                mcp_server.BRIEF_PUBLISH_TOOL,
                contracts.BriefArchitectureImpactRejected,
                impact_rejected,
            ),
            **trace_results,
        }

    def trace_preflight_failures(self, fixture: CheckpointFixture) -> dict[str, Emitted]:
        """Produce both ordinary retry dispositions from the same linked-worktree preflight."""
        worktree = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "trace-worktree"
        _git(fixture.project, "worktree", "add", "-q", "-b", "trace-worktree", str(worktree))
        settings = fixture.work / contributor_traces.SETTINGS_NAME
        settings.write_text(
            '[pinboard "unsafe_persist_exact_pinboard_traces"]\n\tmode = off\n[item "work-a"]\n\tmode = invalid\n',
            encoding="utf-8",
        )
        capture = mcp_execution.AutomaticCapture(mcp_common.select_capture_item)
        arguments: JsonObject = {"work_root": str(fixture.work), "item_id": "work-a"}
        try:
            invalid = capture.resolve(str(worktree), arguments)
            with patch.object(
                contributor_traces,
                "read_project_trace_settings",
                side_effect=FileNotFoundError(2, "Git unavailable", "git"),
            ):
                unavailable = capture.resolve(str(worktree), arguments)
        finally:
            settings.unlink()
        results: dict[str, Emitted] = {}
        for retry, rejected in (("correct-input", invalid), ("retry-same-input", unavailable)):
            assert isinstance(rejected, contracts.TracePreflightResult)
            self.assertEqual(retry, rejected.retry)
            results[f"TracePreflightResult/{retry}"] = (
                mcp_server.ITEM_STATUS_TOOL,
                contracts.TracePreflightResult,
                mcp_execution.wire_content(rejected),
            )
        return results

    def dispatch_results(self) -> dict[str, Emitted]:
        jobs = test_mcp_jobs.McpJobsTest()
        self.addCleanup(jobs.doCleanups)
        project, work, choice = jobs.dispatch_fixture()
        roots: JsonObject = {"project_root": str(project), "work_root": str(work)}
        inspected = call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL, roots | {"attempt_id": "work-a-1", "reconciliation": None}
        )
        reference = self.json_object(inspected["accepted_brief"])
        request = roots | {"operation": "status", "brief_artifact_ref_id": reference["artifact_ref_id"]}
        status = call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
        bindings = {
            field: status[field]
            for field in ("accepted_brief_sha256", "checkpoint_sha256", "reviewed_authority_set_sha256")
        }
        published: list[JsonObject] = []
        review_busy: JsonObject | None = None
        review_uncertain: JsonObject | None = None
        for revision in (1, 2):
            negative: JsonObject = {
                "schema": "pinboard-work-brief-review-needs-correction/v1",
                "attempt_id": "work-a-1",
                "checkpoint_id": CHECKPOINT_ID,
                **bindings,
                "reviewer_task_id": "contract-brief-reviewer",
                "status": "complete",
                "artifact_revision": revision,
                "verdict": "needs-correction",
                "findings": [
                    {
                        "finding_id": f"missing-owner-{revision}",
                        "summary": "Owner is missing.",
                        "detail": "A selected effect has no owner.",
                        "correction": "Name the effect owner.",
                    }
                ],
            }
            if revision == 1:
                with block_sqlite_commit(work / "state.sqlite3"):
                    review_busy = call_advertised_tool(
                        mcp_server.BRIEF_REVIEW_TOOL,
                        {"request": request | {"operation": "publish", "review": negative}},
                    )
                self.assertEqual("retry-same-input", review_busy["retry"])
                self.assertEqual([], review_busy["changed_surfaces"])
            if revision == 2:
                with patch.object(SQLiteWorkStore, "accept_artifact_reference", side_effect=UNCONFIRMED_WRITE):
                    review_uncertain = call_advertised_tool(
                        mcp_server.BRIEF_REVIEW_TOOL,
                        {"request": request | {"operation": "publish", "review": negative}},
                    )
                self.assertEqual([], review_uncertain["changed_surfaces"])
            with _views(warned=bool(published)):
                published.append(
                    call_advertised_tool(
                        mcp_server.BRIEF_REVIEW_TOOL,
                        {"request": request | {"operation": "publish", "review": negative}},
                    )
                )
        with patch.object(SQLiteWorkStore, "record_dispatch_review_binding", side_effect=UNCONFIRMED_WRITE):
            binding_uncertain = call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": choice})
        self.assertEqual(["accepted-artifact-reference", "ledger"], binding_uncertain["changed_surfaces"])
        dispatched = call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": choice})
        ordinary = {key: value for key, value in choice.items() if key not in {"brief_review", "review_id"}}
        ordinary["kind"] = "ordinary"
        repeated = call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": ordinary})
        with patch.object(SQLiteWorkStore, "accept_artifact_reference", side_effect=ACCEPTANCE_FAULT):
            fault = call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": ordinary})
        brief_review = mcp_server.BRIEF_REVIEW_TOOL
        dispatch = mcp_server.DISPATCH_TOOL
        assert review_busy is not None and review_uncertain is not None
        return {
            "BriefReviewCommitted": (brief_review, contracts.BriefReviewCommitted, published[0]),
            "BriefReviewBusy": (brief_review, contracts.BriefReviewInfrastructureUnchangedFailure, review_busy),
            "BriefReviewCommittedWithWarning": (brief_review, contracts.BriefReviewCommittedWithWarning, published[1]),
            "BriefReviewAcceptanceUnconfirmed": (
                brief_review,
                contracts.BriefReviewAcceptanceUnconfirmed,
                review_uncertain,
            ),
            "DispatchBindingWriteUnconfirmed": (dispatch, contracts.DispatchBindingWriteUnconfirmed, binding_uncertain),
            "DispatchReady": (dispatch, contracts.DispatchReady, dispatched),
            "DispatchReadyUnchanged": (dispatch, contracts.DispatchReadyUnchanged, repeated),
            "DispatchInfrastructureFailure": (dispatch, contracts.DispatchInfrastructureFailure, fault),
        }

    def proposed_return_results(self) -> dict[str, Emitted]:
        fixture = self.checkpoint_fixture()
        attempt = fixture.brief.attempt_id
        action = self.project_action(fixture, f"return-for-correction:{attempt}")
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": attempt,
            "selection": {
                "kind": "proposed",
                "subject_revision": action["subject_revision"],
                "consolidation_decision": None,
            },
        }
        tool = mcp_server.RETURN_CONTEXT_TOOL
        ready = fixture.call_native_tool(tool, request)
        self.return_for_correction(fixture, "Apply the finding.", "contract-proposed")
        rejected = fixture.call_native_tool(tool, request)
        return {
            "ProposedReturnContextReady": (tool, contracts.ProposedReturnContextReady, ready),
            "ProposedReturnContextRejected": (tool, contracts.ProposedReturnContextRejected, rejected),
        }

    def correction_results(self) -> dict[str, Emitted]:
        corrections = test_correction_source_review.CorrectionSourceReviewTest()
        self.addCleanup(corrections.doCleanups)
        fixture = corrections.correction_fixture()
        history_id, _choice = corrections.submit_and_return(fixture, "contract-reuse", committed=True)
        attempt: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": "work-a-1",
        }
        reusable = fixture.call_native_tool(
            mcp_server.CORRECTION_CONTEXT_TOOL, attempt | {"correction_history_id": history_id}
        )
        returned = fixture.call_advertised_tool(
            mcp_server.RETURN_CONTEXT_TOOL,
            attempt | {"selection": {"kind": "current-candidate", "return_history_id": history_id}},
        )
        read = self.json_object(reusable["starting_candidate_read"])
        recovered = fixture.call_advertised_tool(str(read["tool"]), self.json_object(read["arguments"]))
        replacement = self.replacement_readiness(corrections, fixture, history_id)
        missing = corrections.correction_fixture(review_condition="missing")
        missing_history, _missing_choice = corrections.submit_and_return(missing, "contract-blocked", committed=True)
        blocked = missing.call_native_tool(
            mcp_server.CORRECTION_CONTEXT_TOOL,
            {
                "project_root": str(missing.project),
                "work_root": str(missing.work),
                "attempt_id": "work-a-1",
                "correction_history_id": missing_history,
            },
        )
        context = mcp_server.CORRECTION_CONTEXT_TOOL
        return {
            "CorrectionContextReusable": (context, contracts.CorrectionContextReusable, reusable),
            "CorrectionContextNotReusable": (context, contracts.CorrectionContextNotReusable, blocked),
            "ReturnContextReady": (mcp_server.RETURN_CONTEXT_TOOL, contracts.ReturnContextReady, returned),
            "EvidenceReadPage": (mcp_server.EVIDENCE_READ_TOOL, contracts.EvidenceReadPage, recovered),
            "BriefPublicationAcceptanceUnconfirmed": (
                mcp_server.BRIEF_PUBLISH_TOOL,
                contracts.BriefPublicationAcceptanceUnconfirmed,
                replacement[2],
            ),
            "ReplacementReadinessReady": (
                mcp_server.DISPATCH_TOOL,
                contracts.ReplacementReadinessReady,
                replacement[0],
            ),
            "ReplacementReadinessUnchanged": (
                mcp_server.DISPATCH_TOOL,
                contracts.ReplacementReadinessUnchanged,
                replacement[1],
            ),
        }

    def replacement_readiness(
        self,
        corrections: test_correction_source_review.CorrectionSourceReviewTest,
        fixture: CheckpointFixture,
        history_id: int,
    ) -> tuple[JsonObject, JsonObject, JsonObject]:
        """Rebind the returned attempt to a replacement brief, then prove readiness of its unchanged candidate twice."""
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        candidate = _git(fixture.project, "rev-parse", "HEAD")
        replacement_brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            checkpoint=msgspec.structs.replace(fixture.brief.checkpoint, title="Replacement contract checkpoint"),
        )
        publication_request = roots | {"brief": msgspec.to_builtins(replacement_brief)}
        with patch.object(SQLiteWorkStore, "accept_artifact_reference", side_effect=UNCONFIRMED_WRITE):
            brief_uncertain = fixture.call_advertised_tool(mcp_server.BRIEF_PUBLISH_TOOL, publication_request)
        self.assertEqual([], brief_uncertain["changed_surfaces"])
        published = fixture.call_advertised_tool(mcp_server.BRIEF_PUBLISH_TOOL, publication_request)
        self.assertEqual("committed", published["status"], published)
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement_brief.branch,
                "base_revision": replacement_brief.base_revision,
                "brief_artifact_ref_id": self.json_object(published["reference"])["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        rebound_fixture = dataclasses.replace(fixture, brief=replacement_brief)
        returned = SQLiteWorkStore(fixture.work / "state.sqlite3").read_review_job_context(
            AttemptId("work-a-1"), None, HistoryId(history_id), None, None
        )
        assert returned is not None and returned.returned_candidate_snapshot is not None
        choice = corrections.correction_choice(
            rebound_fixture,
            "contract-replacement",
            returned.returned_candidate_snapshot.reference,
            history_id,
            "Repair the test-only candidate.",
        )
        choice["kind"] = "replacement-readiness"
        choice["current_candidate"] = candidate
        del choice["environment"]
        del choice["prompt"]
        busy = corrections.dispatch_binding_busy(rebound_fixture, choice)
        self.assertEqual(["accepted-artifact-reference", "ledger"], busy["changed_surfaces"])
        ready = fixture.call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": choice})
        self.assertEqual(["ledger"], ready["changed_surfaces"])
        later_busy = corrections.dispatch_binding_busy(rebound_fixture, choice, begin=True)
        self.assertEqual([], later_busy["changed_surfaces"])
        reused_facts = {
            self.json_object(fact)["field"]: self.json_object(fact)["value"]
            for fact in self.json_array(later_busy["observed"])
        }
        self.assertEqual({"binding_review_selector", "inspection_tool", "inspection_input"}, reused_facts.keys())
        self.assertEqual(
            self.json_object(ready["ready_review_reference"])["selector"], reused_facts["binding_review_selector"]
        )
        repeated = fixture.call_advertised_tool(mcp_server.DISPATCH_TOOL, roots | {"dispatch": choice})
        corrections.assert_divergent_dispatch_refused(rebound_fixture, choice)
        return ready, repeated, brief_uncertain

    def landing_results(self) -> dict[str, Emitted]:
        """Commission and record an independent review of a landing that added one unreviewed file."""
        fixture = self.terminalize_brief(self.checkpoint_fixture())
        recorded = self.record_commissioned_review(fixture, fixture.candidate_revision, "landing-candidate-reviewer")
        reference = self.json_object(recorded["candidate_review"])
        base = fixture.brief.base_revision
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "target"
        _git(fixture.project, "worktree", "add", "--quiet", "-b", "main", str(target), base)
        (target / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        (target / "extra.txt").write_text("Not part of the reviewed candidate.\n", encoding="utf-8")
        landed = self.commit_all(target, "land the reviewed work with an extra change")
        selection: JsonObject = {
            "attempt_id": "work-a-1",
            "candidate_review_ref_id": reference["artifact_ref_id"],
            "target": "main",
            "pre_landing_revision": base,
            "landed_revision": landed,
        }

        def landing(choice: JsonObject) -> JsonObject:
            return call_advertised_tool(
                mcp_server.REVIEW_JOB_TOOL,
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "review": selection | choice},
            )

        observed = landing({"kind": "observe-landing-difference"})
        self.assertEqual("landing-difference-observed", observed["status"], observed)
        commission: JsonObject = {"kind": "commission-landing-difference", "runtime": "codex", "background": False}
        commissioned = landing(commission)
        commissioned_again = landing(commission)
        review: JsonObject = {
            "schema": "pinboard-landing-difference-review/v1",
            "subject": observed["subject"],
            "commission": {
                "kind": "external",
                "commissioning_task_id": "human-coordinator",
                "human_commission": "Check independently what was added at landing.",
            },
            "reviewer_task_id": "independent-landing-reviewer",
            "verdict": "ready",
            "verified_target_baseline": True,
            "covered_complete_difference": True,
            "coverage": "Verified the baseline and reviewed extra.txt independently.",
        }
        record: JsonObject = {"kind": "record-landing-difference", "review": review}
        landing_recorded = landing(record)
        landing_recorded_again = landing(record)
        tool = mcp_server.REVIEW_JOB_TOOL
        return {
            "LandingDifferenceCommissioned": (tool, contracts.LandingDifferenceCommissioned, commissioned),
            "LandingDifferenceCommissionedUnchanged": (
                tool,
                contracts.LandingDifferenceCommissionedUnchanged,
                commissioned_again,
            ),
            "LandingDifferenceRecorded": (tool, contracts.LandingDifferenceRecorded, landing_recorded),
            "LandingDifferenceRecordedUnchanged": (
                tool,
                contracts.LandingDifferenceRecordedUnchanged,
                landing_recorded_again,
            ),
        }

    def schema_unsupported_results(self) -> dict[str, Emitted]:
        schema_failures = test_mcp_schema_failures.NativeSchemaFailureTest()
        self.addCleanup(schema_failures.doCleanups)
        project, work, native = schema_failures.world(6)
        tool = mcp_server.ATTEMPT_INSPECT_TOOL
        arguments: JsonObject = {
            "project_root": str(project),
            "work_root": str(work),
            "attempt_id": "one-1",
            "reconciliation": None,
        }
        refused = native.call_advertised_tool(tool, arguments)
        (work / contributor_traces.SETTINGS_NAME).write_text('[item "one"]\nmode = off\n')
        preflight = native.call_advertised_tool(tool, arguments)
        return {
            "SchemaUnsupportedResult": (tool, contracts.SchemaUnsupportedResult, refused),
            "TracePreflightSchemaRefusal": (tool, contracts.TracePreflightSchemaRefusal, preflight),
        }
