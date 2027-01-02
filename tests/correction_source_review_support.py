"""Shared native fixture setup for correction and replacement reviews."""

import contextlib
import dataclasses
import hashlib
import json
import sqlite3
from copy import deepcopy
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard.adapters.files import root
from pinboard.adapters.files.brief_sources import observe_checkout_brief_source
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import action_models, stored_state, work_brief_models
from pinboard.application.brief_source_models import BriefSourceFailure, parse_authority_selector
from pinboard.application.brief_sources import AbsentBriefSource
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import AttemptId, HistoryId
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import job_operations as mcp_jobs
from pinboard.mcp import server
from tests import test_dispatch
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import block_sqlite_commit
from tests.support import JsonObject
from tests.work_brief_support import correction_dispatch_review, ready_review, set_correction_contract_review


class CorrectionSourceReviewSupport(CheckpointPackageSupport):
    def correction_fixture(
        self,
        *,
        review_condition: Literal["ready", "missing", "malformed", "stale", "wrong-owner"] = "ready",
        test_baseline: str = "assert True\n",
        base_authority: str | None = None,
    ) -> CheckpointFixture:
        """Return the fixture candidate for correction on an accepted base that already holds the test file.

        A drifted authority gives the accepted base reviewed-source bytes that differ from the brief's pin, so any
        difference from the pin is external drift rather than the returned candidate's own edit.
        """

        drift = () if base_authority is None else (("architecture.md", base_authority),)
        fixture = self.checkpoint_fixture(
            review_condition=review_condition,
            base_files=(("tests/test_only.py", test_baseline), *drift),
        )
        payload = fixture.work / "bootstrap-return.json"
        payload.write_text('{"reason":"Prepare the real correction scenario."}', encoding="utf-8")
        self.transition_json(fixture, self.project_action(fixture, "return-for-correction:work-a-1"), payload)
        (fixture.project / "tracked.txt").write_text("base\n", encoding="utf-8")
        return fixture

    def submit_and_return(
        self,
        fixture: CheckpointFixture,
        label: str,
        *,
        committed: bool,
        reason: str = "Repair the test-only candidate.",
        approved: bool = False,
    ) -> tuple[int, JsonObject]:
        (fixture.project / "tests" / "test_only.py").write_text(f"assert {label!r}\n", encoding="utf-8")
        candidate = (
            self.commit_all(fixture.project, label)
            if committed
            else root.read_working_tree_candidate(fixture.project).identity
        )
        lease = self.native_attempt_acquire(fixture, label)
        action = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        payload = fixture.work / "submit.json"
        payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
        self.transition_json(fixture, action, payload)
        context = SQLiteWorkStore(fixture.work / "state.sqlite3").read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert context is not None
        reference = context.reference
        receipt = self._return_pf(fixture, reason, label, approved_candidate=candidate if approved else None)
        self.assertEqual("committed", receipt["status"], receipt)
        history_id = receipt["history_id"]
        assert isinstance(history_id, int)
        return history_id, self.correction_choice(fixture, label, reference, history_id, reason)

    def correction_choice(
        self,
        fixture: CheckpointFixture,
        label: str,
        reference: stored_state.ArtifactReference,
        history_id: int,
        reason: str,
    ) -> JsonObject:
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        authorities: list[work_brief_models.ReviewedAuthority] = []
        for authority in checkpoint.reviewed_authorities:
            selector = parse_authority_selector(authority.selector)
            assert not isinstance(selector, BriefSourceFailure)
            selected = observe_checkout_brief_source(fixture.project, selector, True)
            assert not isinstance(selected, BriefSourceFailure)
            if isinstance(selected, AbsentBriefSource):
                authorities.append(authority)
                continue
            authorities.append(
                msgspec.structs.replace(authority, reviewed_sha256=hashlib.sha256(selected.content).hexdigest())
            )
        effective_brief = msgspec.structs.replace(
            fixture.brief, checkpoint=msgspec.structs.replace(checkpoint, reviewed_authorities=tuple(authorities))
        )
        review = work_brief_models.CorrectionSourceReview(
            "pinboard-correction-source-review/v1",
            msgspec.json.decode(ready_review(effective_brief), type=work_brief_models.WorkBriefReview),
            work_brief_models.PortableArtifactIdentity(
                "candidate",
                "evidence",
                reference.key,
                reference.revision,
                reference.selector,
                reference.content_sha256,
                reference.size_bytes,
            ),
            action_models.ReasonInputPayload(reason),
            "The complete accepted starting snapshot includes the changed test; the proposed repair preserves the reviewed contracts.",
        )
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=fixture.brief.branch,
            starting_revision=fixture.brief.base_revision,
        )
        choice = msgspec.to_builtins(
            {
                "kind": "correction",
                "receipt": {
                    "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                    "subject_revision": action["subject_revision"],
                },
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "environment": environment,
                "prompt": None,
                "brief_review": correction_dispatch_review(review),
                "review_id": label,
                "correction_history_id": history_id,
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(choice, dict)
        return choice

    def dispatch_native(self, fixture: CheckpointFixture, choice: JsonObject) -> JsonObject:
        return mcp_execution.wire_content(
            mcp_jobs._dispatch_job(
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
                mcp_execution.CancellationToken(),
            ).record
        )

    def current_candidate_choice(self, fixture: CheckpointFixture, history_id: int, choice: JsonObject) -> JsonObject:
        context = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "selection": {"kind": "current-candidate", "return_history_id": history_id},
            },
        )
        self.assertEqual("ready", context["status"], context)
        selected = self.json_object(context["context"])
        correction = self.json_object(selected["review_context"])
        result = deepcopy(choice)
        source = self.json_object(result["brief_review"])
        effective = msgspec.convert(correction["effective_brief"], type=work_brief_models.WorkBrief, strict=True)
        set_correction_contract_review(source, ready_review(effective))
        source["starting_candidate"] = correction["starting_candidate"]
        source["correction_input"] = {"reason": correction["correction_reason"]}
        result["kind"] = "candidate-correction"
        result["brief_review"] = {
            "schema": "pinboard-dispatch-current-correction-source-review/v1",
            "boundary": "cross-boundary",
            "source_review": source,
            "current_candidate": selected["current_candidate"],
        }
        return result

    def change_architecture(self, fixture: CheckpointFixture, text: str | None) -> None:
        source = fixture.project / "architecture.md"
        if text is None:
            source.unlink()
        else:
            source.write_text(text, encoding="utf-8")

    def bind_replacement(
        self, fixture: CheckpointFixture, replacement: work_brief_models.WorkBrief
    ) -> tuple[CheckpointFixture, JsonObject]:
        published = fixture.call_native_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": msgspec.to_builtins(replacement),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": replacement.branch,
                "base_revision": replacement.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        return dataclasses.replace(fixture, brief=replacement), reference

    def readiness_choice(self, fixture: CheckpointFixture, history_id: int, candidate: str) -> JsonObject:
        returned = SQLiteWorkStore(fixture.work / "state.sqlite3").read_review_job_context(
            AttemptId("work-a-1"), None, HistoryId(history_id), None, None
        )
        assert returned is not None and returned.returned_candidate_snapshot is not None
        choice = self.correction_choice(
            fixture,
            "replacement-readiness",
            returned.returned_candidate_snapshot.reference,
            history_id,
            "Repair the test-only candidate.",
        )
        choice["kind"] = "replacement-readiness"
        choice["current_candidate"] = candidate
        del choice["environment"]
        del choice["prompt"]
        return choice

    def dispatch_binding_busy(
        self, fixture: CheckpointFixture, choice: JsonObject, *, begin: bool = False
    ) -> JsonObject:
        bind = SQLiteWorkStore.record_dispatch_review_binding

        def blocked(
            writer: SQLiteWorkStore,
            binding: work_models.BriefReviewBinding,
            action: decision_models.DispatchAction,
        ) -> DecisionResult[bool, DecisionFailureCode]:
            if begin:
                with (
                    contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3", isolation_level=None)) as other,
                    patch("pinboard.adapters.sqlite.database.BUSY_TIMEOUT_MS", 0),
                ):
                    other.execute("BEGIN IMMEDIATE")
                    return bind(writer, binding, action)
            with block_sqlite_commit(fixture.work / "state.sqlite3"):
                return bind(writer, binding, action)

        with patch.object(SQLiteWorkStore, "record_dispatch_review_binding", autospec=True, side_effect=blocked):
            failure = self.dispatch_native(fixture, choice)
        self.assertEqual(
            "STORAGE_BUSY" if self.json_array(failure["changed_surfaces"]) else "DISPATCH_BINDING_FAILED",
            failure["code"],
        )
        self.assertEqual("retry-same-input", failure["retry"])
        return failure
