"""Within-item obligation phasing through publication, independent review and completion."""

import dataclasses
import hashlib

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.application import work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.domain.identifiers import CheckpointId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import SQLITE_DEFINITION, JsonObject, JsonValue
from tests.test_close_and_completion_enforcement import SubmittedCandidateSupport


class CheckpointObligationPhasingTest(SubmittedCandidateSupport):
    def continuing_brief(self, *, outside_deferral: bool) -> CheckpointFixture:
        remaining_work = "Finish the reporting requirement in phase-2."
        later = work_models.WorkObligation(
            work_models.ObligationId("reporting"),
            "The report is available.",
            work_models.ObligationDeferralPolicy.FORBIDDEN,
        )
        outside = work_models.WorkObligation(
            work_models.ObligationId("outside-review"),
            "Obtain the separable outside review.",
            work_models.ObligationDeferralPolicy.ALLOWED,
        )
        assert SQLITE_DEFINITION.route_facts is not None
        definition = dataclasses.replace(
            SQLITE_DEFINITION,
            checkpoints=(CheckpointId("phase-1"), CheckpointId("phase-2")),
            route_facts=dataclasses.replace(SQLITE_DEFINITION.route_facts, declares_checkpoints=True),
            obligations=(*SQLITE_DEFINITION.obligations, later, *((outside,) if outside_deferral else ())),
        )

        def configure(brief: work_brief_models.WorkBrief) -> work_brief_models.WorkBrief:
            checkpoint = replace_struct(
                brief.checkpoint,
                checkpoint_id="phase-1",
                disposition=work_brief_models.ContinueCheckpointDisposition(remaining_work),
                deferrals=(work_brief_models.Deferral("external-review", "Separate review.", "Review opens."),),
            )
            correspondence = [
                *brief.obligation_correspondence,
                work_brief_models.CurrentObligationCorrespondence(
                    later.obligation_id, work_brief_models.CheckpointPhasingObligationTarget(remaining_work)
                ),
            ]
            if outside_deferral:
                correspondence.append(
                    work_brief_models.CurrentObligationCorrespondence(
                        outside.obligation_id, work_brief_models.DeferralObligationTarget("external-review")
                    )
                )
            return replace_struct(brief, checkpoint=checkpoint, obligation_correspondence=tuple(correspondence))

        fixture = self.checkpoint_fixture(local=True, submitted=False, definition=definition, configure_brief=configure)
        self.run_json_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        phase = replace_struct(fixture.brief, artifact_revision=2)
        refused = replace_struct(
            phase,
            obligation_correspondence=(
                phase.obligation_correspondence[0],
                work_brief_models.CurrentObligationCorrespondence(
                    later.obligation_id, work_brief_models.DeferralObligationTarget("external-review")
                ),
                *phase.obligation_correspondence[2:],
            ),
        )
        self.assert_publication_refused(fixture, refused, "deferral is forbidden")
        return self.publish_and_bind(fixture, phase)

    def publish(self, fixture: CheckpointFixture, brief: work_brief_models.WorkBrief) -> JsonObject:
        return fixture.call_advertised_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {**self.roots(fixture), "brief": self.json_object(msgspec.to_builtins(brief))},
        )

    def assert_publication_refused(
        self, fixture: CheckpointFixture, brief: work_brief_models.WorkBrief, message: str
    ) -> None:
        before = inspect_state(fixture.store)
        refused = self.publish(fixture, brief)
        self.assertEqual(("WORK_BRIEF_INVALID", "unchanged"), (refused["code"], refused["effect"]), refused)
        self.assertIn(message, str(refused["message"]))
        self.assertEqual(before, inspect_state(fixture.store))

    def publish_and_bind(self, fixture: CheckpointFixture, brief: work_brief_models.WorkBrief) -> CheckpointFixture:
        published = self.publish(fixture, brief)
        self.assertEqual("committed", published["status"], published)
        self.transition(
            fixture,
            "rebind-attempt:work-a-1",
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": self.json_object(published["reference"])["artifact_ref_id"],
            },
        )
        return dataclasses.replace(fixture, brief=brief)

    def test_two_forbidden_deferral_obligations_progress_through_continue_to_terminal_completion(self) -> None:
        fixture = self.continuing_brief(outside_deferral=False)
        candidate = self.submit_review(fixture, "phase one", "first-worker")
        self.record_commissioned_review(fixture, candidate, "first-reviewer")
        accepted = self.transition(
            fixture,
            "accept-checkpoint:work-a-1",
            {"checkpoint": "phase-1", "candidate": candidate, "evidence": "The first obligation is discharged."},
        )
        phase = fixture.brief
        terminal = replace_struct(
            phase,
            artifact_revision=3,
            checkpoint=replace_struct(
                phase.checkpoint, checkpoint_id="phase-2", disposition=work_brief_models.TerminalCheckpointDisposition()
            ),
            obligation_correspondence=tuple(
                replace_struct(row, target=work_brief_models.CriterionObligationTarget(1))
                for row in phase.obligation_correspondence
            ),
        )
        self.assert_publication_refused(
            fixture,
            replace_struct(terminal, obligation_correspondence=terminal.obligation_correspondence[:1]),
            "reporting",
        )
        fixture = self.publish_and_bind(fixture, terminal)
        candidate = self.submit_review(fixture, "phase two", "second-worker")
        self.record_commissioned_review(fixture, candidate, "second-reviewer")
        reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE, work_briefs.checkpoint_package_key(phase), 1
        )
        assert reference is not None
        self.transition(
            fixture,
            "complete:work-a-1",
            self.completion_request(
                fixture,
                candidate,
                "second-reviewer",
                [
                    {
                        "history_id": accepted["history_id"],
                        "package_sha256": reference.content_sha256,
                        "disposition": "revalidated",
                        "evidence": "The first obligation still passes the final check.",
                    }
                ],
            ),
        )
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def completion_request(
        self, fixture: CheckpointFixture, candidate: str, reviewer: str, packages: list[JsonValue]
    ) -> JsonObject:
        attempt = fixture.work / "attempts" / fixture.brief.attempt_id
        return {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Complete the whole item with the accounted obligations.",
            "candidate": candidate,
            "evidence": "The commissioned review is ready.",
            "reviewer_task_id": reviewer,
            "result_sha256": hashlib.sha256((attempt / "result.md").read_bytes()).hexdigest(),
            "review_sha256": hashlib.sha256((attempt / "review.md").read_bytes()).hexdigest(),
            "packages": packages,
        }

    def test_early_completion_requires_separate_evidence_for_phased_and_deferred_rows(self) -> None:
        fixture = self.continuing_brief(outside_deferral=True)
        candidate = self.submit_review(fixture, "early candidate", "early-worker")
        reviewer = "early-reviewer"
        self.record_commissioned_review(fixture, candidate, reviewer)
        action = self.project_action(fixture, "complete:work-a-1")
        contract = self.json_object(action["input_contract"])
        reviewed: JsonObject = {"kind": "reviewed", "obligation_id": "next-decision"}
        done: tuple[JsonObject, ...] = (
            {"kind": "done", "obligation_id": "reporting", "evidence": "The report was checked."},
            {"kind": "done", "obligation_id": "outside-review", "evidence": "The outside review was received."},
        )
        accounting: JsonObject = {
            "kind": "continue",
            "brief_sha256": contract["accepted_brief_sha256"],
            "remaining_work": contract["remaining_work"],
            "required_step_ids": ["reporting"],
            "steps": [{"kind": "done", "step_id": "reporting", "evidence": "The report is available."}],
            "obligations": [reviewed, *done],
        }
        payload = self.completion_request(fixture, candidate, reviewer, []) | {"accounting": accounting}
        before = inspect_state(fixture.store)
        for index, row in enumerate(done):
            obligations: list[JsonValue] = [reviewed, *done]
            obligations[index + 1] = {"kind": "reviewed", "obligation_id": row["obligation_id"]}
            refused = self.transition_result(
                fixture, action, payload | {"accounting": accounting | {"obligations": obligations}}
            )
            self.assertEqual(("TRANSITION_INPUT_INVALID", "unchanged"), (refused["code"], refused["effect"]), refused)
            self.assertIn(str(row["obligation_id"]), str(refused["message"]))
            self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual("committed", self.transition_result(fixture, action, payload)["status"])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_early_completion_accepts_reviewed_discharge_backed_by_a_contract(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        obligation = fixture.brief.obligation_correspondence[0]
        self.assertIsInstance(obligation.target, work_brief_models.ContractRefObligationTarget)
        candidate = fixture.candidate_revision
        reviewer = "contract-reviewer"
        self.record_commissioned_review(fixture, candidate, reviewer)
        action = self.project_action(fixture, "complete:work-a-1")
        contract = self.json_object(action["input_contract"])
        accounting: JsonObject = {
            "kind": "continue",
            "brief_sha256": contract["accepted_brief_sha256"],
            "remaining_work": contract["remaining_work"],
            "required_step_ids": ["structural-cleanup"],
            "steps": [
                {"kind": "done", "step_id": "structural-cleanup", "evidence": "The structural cleanup was checked."},
            ],
            "obligations": [{"kind": "reviewed", "obligation_id": obligation.obligation_id}],
        }
        payload = self.completion_request(fixture, candidate, reviewer, []) | {"accounting": accounting}
        completed = self.transition_result(fixture, action, payload)
        self.assertEqual("committed", completed["status"], completed)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_terminal_v6_completion_verifies_v5_checkpoint_and_bound_review(self) -> None:
        fixture = self.accepted_package_fixture(candidate_form="current-head")
        package = self.package(fixture)
        basis = package.review_basis
        assert isinstance(basis, work_brief_models.CrossBoundaryReviewBasis)
        legacy_brief_ref = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, package.accepted_brief.key, package.accepted_brief.revision
        )
        review_ref = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE, basis.brief_review.key, basis.brief_review.revision
        )
        assert legacy_brief_ref is not None and review_ref is not None
        local = self.local_brief(fixture.project)
        terminal = replace_struct(
            fixture.brief,
            artifact_revision=2,
            checkpoint=replace_struct(
                local.checkpoint, checkpoint_id="last", disposition=work_brief_models.TerminalCheckpointDisposition()
            ),
            obligation_correspondence=local.obligation_correspondence,
        )
        bound = self.publish_and_bind(fixture, terminal)
        candidate = self.submit_review(bound, "current terminal candidate", "last-worker")
        self.record_commissioned_review(bound, candidate, "last-reviewer")
        checkpoint_receipt = next(
            row
            for row in inspect_state(fixture.store).transition_receipts
            if row.artifact_ref_id == fixture.package_reference.artifact_ref_id
        )
        action = self.project_action(bound, "complete:work-a-1")

        def finish() -> JsonObject:
            current = fixture.store.read_artifact_reference_by_id(fixture.package_reference.artifact_ref_id)
            assert current is not None
            return self.transition_result(
                bound,
                action,
                self.completion_request(
                    bound,
                    candidate,
                    "last-reviewer",
                    [
                        {
                            "history_id": int(checkpoint_receipt.history_id),
                            "package_sha256": current.content_sha256,
                            "disposition": "revalidated",
                            "evidence": "Rechecked the first checkpoint.",
                        }
                    ],
                ),
            )

        # Model the saved bytes a v5 producer would have written, including its original review bindings.
        original = read_artifact_bytes(fixture.work, legacy_brief_ref.selector)
        legacy = original.replace(b'"schema":"pinboard-work-brief/v6"', b'"schema":"pinboard-work-brief/v5"')
        legacy_digest = hashlib.sha256(legacy).hexdigest()
        self.replace_artifact_bytes(fixture, legacy_brief_ref, legacy)
        stale = finish()
        self.assertEqual(("TRANSITION_INPUT_INVALID", "unchanged"), (stale["code"], stale["effect"]), stale)
        self.assertIn("accepted-brief identity", str(stale["message"]))

        package = replace_struct(
            package,
            accepted_brief=replace_struct(package.accepted_brief, content_sha256=legacy_digest),
        )
        self.replace_package(fixture, package)
        stale = finish()
        self.assertEqual(("TRANSITION_INPUT_INVALID", "unchanged"), (stale["code"], stale["effect"]), stale)
        self.assertIn("not bound to the exact accepted brief", str(stale["message"]))

        review = read_artifact_bytes(fixture.work, review_ref.selector)
        legacy_review = review.replace(legacy_brief_ref.content_sha256.encode(), legacy_digest.encode())
        self.replace_artifact_bytes(fixture, review_ref, legacy_review)
        self.replace_package(
            fixture,
            replace_struct(
                package,
                review_basis=replace_struct(
                    basis,
                    brief_review=replace_struct(
                        basis.brief_review, content_sha256=hashlib.sha256(legacy_review).hexdigest()
                    ),
                ),
            ),
        )
        completed = finish()
        self.assertEqual("committed", completed["status"], completed)
