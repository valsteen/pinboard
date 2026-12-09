"""Producer-emitted results validate against the advertised schemas, and each closed correlation now rejects."""

import asyncio
import json
from typing import Literal
from unittest.mock import patch

import msgspec
from mcp import Client
from mcp_types import CallToolResult

from pinboard.adapters import dispatch_operations
from pinboard.adapters.files.models import ViewRefreshResult, ViewWarning
from pinboard.application.artifact_publication import PublishedArtifactRejected, PublishedFailureDetails
from pinboard.domain import initiatives
from pinboard.domain.errors import ChangedSurface, DecisionFailure, DecisionFailureCode
from pinboard.mcp import common as mcp_common
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import initiative_operations
from pinboard.mcp import job_operations as mcp_jobs
from pinboard.mcp import mutation_operations as mcp_mutations
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import native_tools
from tests.support import JsonObject

WARNING = ViewRefreshResult(12, ViewWarning("Generated views need repair.", "Run 'pinboard views rebuild'."))
DISPATCH_SCHEMA: Literal["pinboard-mcp-dispatch-result/v1"] = "pinboard-mcp-dispatch-result/v1"
REVIEW_SCHEMA: Literal["pinboard-mcp-review-job-result/v2"] = "pinboard-mcp-review-job-result/v2"


def _content[Result: msgspec.Struct](result: mcp_execution.TypedOperationResult[Result]) -> JsonObject:
    content: JsonObject = json.loads(json.dumps(mcp_execution.wire_content(result.record)))
    return content


class OutgoingResultContractTest(CheckpointPackageSupport):
    def test_emitted_members_validate_and_closed_correlations_reject(self) -> None:
        emitted: dict[str, tuple[str, JsonObject]] = {}
        emitted |= self.job_failures()
        emitted |= self.initiative_results()
        fixture = self.checkpoint_fixture()
        emitted |= self.lifecycle_results(fixture)

        drifts: dict[str, tuple[str, JsonObject]] = {}
        for member in ("TransitionCommitted", "AttemptAuthorityCommitted", "Committed", "DispositionCommitted"):
            tool, valid = emitted[member]
            drifts[f"{member} claims a warning status without a warning"] = (
                tool,
                valid | {"status": "committed-with-warning"},
            )
            warned_tool, warned = emitted[f"{member}WithWarning"]
            drifts[f"{member}WithWarning drops its warning"] = (warned_tool, warned | {"warning": None})
        tool, rejected = emitted["Rejected"]
        drifts["initiative rejection reports a changed state"] = (tool, rejected | {"state_changed": True})
        tool, read = emitted["ReadResult"]
        drifts["initiative read reports a changed state"] = (tool, read | {"state_changed": True})
        tool, review_rejected = emitted["ReviewJobRejected"]
        drifts["review job rejection carries an undeclared code"] = (tool, review_rejected | {"code": "NOT_A_CODE"})
        drifts["review job rejection carries a dispatch code"] = (
            tool,
            review_rejected | {"code": "DISPATCH_ACTION_INVALID"},
        )
        tool, dispatch_rejected = emitted["DispatchRejected"]
        drifts["dispatch rejection carries an undeclared code"] = (tool, dispatch_rejected | {"code": "NOT_A_CODE"})
        tool, review_failed = emitted["ReviewJobFailedAfterPublication"]
        for code in ("REVIEW_JOB_PREPARATION_FAILED", "REVIEW_PROMPT_PUBLICATION_FAILED"):
            drifts[f"review job publication failure claims unproduced {code}"] = (tool, review_failed | {"code": code})
        tool, dispatch_failed = emitted["DispatchFailedAfterPublication"]
        drifts["dispatch publication failure carries an undeclared code"] = (
            tool,
            dispatch_failed | {"code": "NOT_A_CODE"},
        )
        tool, ready = emitted["ReviewJobReady"]
        drifts["published review job names a partial surface set"] = (tool, ready | {"changed_surfaces": ["ledger"]})
        tool, unchanged = emitted["ReviewJobReadyUnchanged"]
        drifts["unchanged review job reports a commit"] = (
            tool,
            unchanged | {"state_changed": True, "effect": "committed", "retry": "do-not-retry"},
        )
        tool, recorded = emitted["CandidateReviewRecorded"]
        drifts["recorded review names only the artifact"] = (
            tool,
            recorded | {"changed_surfaces": ["immutable-artifact"]},
        )
        tool, restored = emitted["CandidateRestoreUnchanged"]
        drifts["unchanged restore names the source checkout"] = (
            tool,
            restored | {"changed_surfaces": ["source-checkout"]},
        )

        async def validate() -> None:
            async with Client(native.server) as client:
                for member, (tool, payload) in emitted.items():
                    with self.subTest(member=member):
                        await client.session.validate_tool_result(
                            tool, CallToolResult(content=[], structured_content=payload)
                        )
                for drift, (tool, payload) in drifts.items():
                    with self.subTest(drift=drift), self.assertRaises(RuntimeError):
                        await client.session.validate_tool_result(
                            tool, CallToolResult(content=[], structured_content=payload)
                        )

        with native_tools() as native:
            asyncio.run(validate())

    def job_failures(self) -> dict[str, tuple[str, JsonObject]]:
        published = PublishedFailureDetails(
            (),
            (),
            (ChangedSurface.IMMUTABLE_ARTIFACT, ChangedSurface.ACCEPTED_ARTIFACT_REFERENCE, ChangedSurface.LEDGER),
            (),
        )
        rejection: DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] = DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "The action is unavailable.", None
        )
        dispatch_rejection = dispatch_operations.DispatchFailure(
            dispatch_operations.DispatchErrorCode.DISPATCH_ACTION_INVALID, "The receipt is invalid.", None
        )
        late = PublishedArtifactRejected("The reference lost its compare-and-set write.", published)

        def dispatch(value: mcp_jobs.JobFailure) -> tuple[str, JsonObject]:
            failure = mcp_jobs._job_failure("/project", "/work", DISPATCH_SCHEMA, "work-a-1", value, None)
            return mcp_server.DISPATCH_TOOL, _content(failure)

        def review(
            value: DecisionFailure[mcp_jobs.JobDecisionCode] | PublishedArtifactRejected,
        ) -> tuple[str, JsonObject]:
            failure = mcp_jobs._job_failure("/project", "/work", REVIEW_SCHEMA, "work-a-1", value, None)
            return mcp_server.REVIEW_JOB_TOOL, _content(failure)

        return {
            "DispatchRejected": dispatch(dispatch_rejection),
            "DispatchRejected/decision": dispatch(rejection),
            "ReviewJobRejected": review(rejection),
            "DispatchFailedAfterPublication": dispatch(late),
            "ReviewJobFailedAfterPublication": review(late),
        }

    def initiative_results(self) -> dict[str, tuple[str, JsonObject]]:
        tool = mcp_server.INITIATIVE_TOOL
        identifier = initiatives.InitiativeId("roadmap-goal")
        warning = WARNING.warning
        assert warning is not None
        return {
            "Rejected": (
                tool,
                _content(
                    initiative_operations.rejected(initiatives.RejectionCode.INITIATIVE_NOT_FOUND, "It is absent.")
                ),
            ),
            "Committed": (tool, _content(initiative_operations._initiative_committed(identifier, (3, None)))),
            "CommittedWithWarning": (
                tool,
                _content(initiative_operations._initiative_committed(identifier, (3, warning))),
            ),
            "DispositionCommitted": (
                tool,
                _content(initiative_operations._disposition_committed("work-a", "mark-off-roadmap", (3, None))),
            ),
            "DispositionCommittedWithWarning": (
                tool,
                _content(initiative_operations._disposition_committed("work-a", "mark-off-roadmap", (3, warning))),
            ),
        }

    def lifecycle_results(self, fixture: CheckpointFixture) -> dict[str, tuple[str, JsonObject]]:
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
        with patch.object(mcp_common, "_refresh_affected_views", return_value=WARNING):
            renewed = _content(mcp_mutations._attempt_authority(renewal, token))
        candidate = fixture.candidate_revision
        first = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        repeated = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        prompt = self.json_object(first["prompt_reference"])
        record = {
            **roots,
            "review": self.ready_review_request(fixture, candidate, "contract-reviewer", str(prompt["sha256"])),
        }
        recorded = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, record)
        recorded_again = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, record)
        restore = roots | {"attempt_id": fixture.brief.attempt_id, "candidate": candidate}
        restored_unchanged = fixture.call_native_tool(mcp_server.CANDIDATE_RESTORE_TOOL, restore)
        action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
        with patch.object(mcp_common, "_refresh_affected_views", return_value=WARNING):
            warned_transition = self.transition_result(fixture, action, {"reason": "Correct the contract."})
        (fixture.project / "tracked.txt").write_text("corrected\n", encoding="utf-8")
        observed = fixture.call_native_tool(
            mcp_server.CANDIDATE_OBSERVE_TOOL, roots | {"attempt_id": fixture.brief.attempt_id}
        )
        corrector = self.native_attempt_acquire(fixture, "contract-corrector")
        submit = self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=corrector)
        transition = self.transition_result(fixture, submit, {"candidate": observed["candidate"]})
        results = {
            "ReadResult": (mcp_server.INITIATIVE_TOOL, _content(read)),
            "RoadmapResult": (mcp_server.INITIATIVE_TOOL, _content(roadmap)),
            "AttemptAuthorityCommitted": (mcp_server.ATTEMPT_AUTHORITY_TOOL, lease),
            "AttemptAuthorityCommittedWithWarning": (mcp_server.ATTEMPT_AUTHORITY_TOOL, renewed),
            "ReviewJobReady": (mcp_server.REVIEW_JOB_TOOL, first),
            "ReviewJobReadyUnchanged": (mcp_server.REVIEW_JOB_TOOL, repeated),
            "CandidateReviewRecorded": (mcp_server.REVIEW_JOB_TOOL, recorded),
            "CandidateReviewRecordedUnchanged": (mcp_server.REVIEW_JOB_TOOL, recorded_again),
            "CandidateRestoreUnchanged": (mcp_server.CANDIDATE_RESTORE_TOOL, restored_unchanged),
            "TransitionCommittedWithWarning": (mcp_server.TRANSITION_TOOL, warned_transition),
            "TransitionCommitted": (mcp_server.TRANSITION_TOOL, transition),
        }
        expected = {
            "AttemptAuthorityCommitted": ("status", "committed"),
            "AttemptAuthorityCommittedWithWarning": ("status", "committed-with-warning"),
            "ReviewJobReady": ("effect", "committed"),
            "ReviewJobReadyUnchanged": ("effect", "unchanged"),
            "CandidateReviewRecorded": ("effect", "committed"),
            "CandidateReviewRecordedUnchanged": ("effect", "unchanged"),
            "CandidateRestoreUnchanged": ("effect", "unchanged"),
            "TransitionCommittedWithWarning": ("status", "committed-with-warning"),
            "TransitionCommitted": ("status", "committed"),
        }
        for member, (field, value) in expected.items():
            payload = results[member][1]
            self.assertEqual(value, payload[field], (member, payload))
        return results
