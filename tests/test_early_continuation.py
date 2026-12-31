"""Exercise an early landing through the installed MCP lifecycle and both Codex hooks."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import msgspec

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.candidate_evidence import read_candidate_evidence
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.root import read_commit_patch
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import dispatch_models, query_models
from pinboard.domain import work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.mcp import server
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import JsonObject
from tests.test_codex_hook import _codex_stop_payload, _link_default_board, _run_codex_stop
from tests.test_hook_reminders import _post_tool_use_payload, _run_post_tool_use
from tests.test_item_integration import FixedGitIdentity, git


class EarlyContinuationTest(FixedGitIdentity, CheckpointPackageSupport):
    def roots(self, fixture: CheckpointFixture) -> JsonObject:
        return {"project_root": str(fixture.project), "work_root": str(fixture.work)}

    def inspect(self, fixture: CheckpointFixture) -> JsonObject:
        return fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {**self.roots(fixture), "attempt_id": fixture.brief.attempt_id, "reconciliation": None},
        )

    def publish_rebind_brief(self, fixture: CheckpointFixture, base_revision: str, *, branch: str) -> int:
        brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            branch=branch,
            base_revision=base_revision,
        )
        published = fixture.call_advertised_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                **self.roots(fixture),
                "brief": self.json_object(msgspec.to_builtins(brief)),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])["artifact_ref_id"]
        assert isinstance(reference, int)
        return reference

    def bind_followup(
        self, fixture: CheckpointFixture, branch: str, landing: JsonObject, *, proven: bool, returned_prefix: str | None
    ) -> CheckpointFixture:
        brief = msgspec.structs.replace(
            fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1, branch=branch
        )
        reference_id = self.publish_rebind_brief(fixture, brief.base_revision, branch=brief.branch)
        action = self.project_action(fixture, "rebind-attempt:work-a-1")
        payload: JsonObject = {
            "branch": brief.branch,
            "base_revision": brief.base_revision,
            "brief_artifact_ref_id": reference_id,
            "early_landing": landing,
        }
        invalid = self.transition_result(fixture, action, payload | {"early_landing": landing | {"landed_depth": 0}})
        self.assertEqual(("rejected", "unchanged"), (invalid["status"], invalid["effect"]), invalid)
        if returned_prefix is not None:
            truncated = landing | {
                "pre_landing_revision": returned_prefix,
                "pre_landing_depth": 2,
                "operator_observation": "The operator attributes only the original branch's final commit.",
            }
            contradicted = self.transition_result(fixture, action, payload | {"early_landing": truncated})
            self.assertEqual(("rejected", "unchanged"), (contradicted["status"], contradicted["effect"]), contradicted)
            self.assertIn("contradicts first-parent attempt evidence", str(contradicted["message"]))
        if landing["operator_observation"] is not None:
            unproven = self.transition_result(
                fixture, action, payload | {"early_landing": landing | {"operator_observation": None}}
            )
            self.assertEqual(("rejected", "unchanged"), (unproven["status"], unproven["effect"]), unproven)
            self.assertIn("early_landing.operator_observation", str(unproven["message"]))
            if landing["pre_landing_revision"] != brief.base_revision:
                broader = landing | {
                    "pre_landing_revision": brief.base_revision,
                    "pre_landing_depth": 3,
                    "operator_observation": None,
                }
                unproven = self.transition_result(fixture, action, payload | {"early_landing": broader})
                self.assertEqual(("rejected", "unchanged"), (unproven["status"], unproven["effect"]), unproven)
                self.assertIn("early_landing.operator_observation", str(unproven["message"]))
        elif proven:
            unattributed_extension = landing | {"landed_revision": landing["followup_preimage"], "landed_depth": 0}
            contradicted = self.transition_result(fixture, action, payload | {"early_landing": unattributed_extension})
            self.assertEqual(("rejected", "unchanged"), (contradicted["status"], contradicted["effect"]), contradicted)
            unrelated_segment = landing | {
                "pre_landing_revision": landing["landed_revision"],
                "landed_revision": landing["followup_preimage"],
                "pre_landing_depth": 1,
                "landed_depth": 0,
                "operator_observation": "The operator attributes this target change to the original PR.",
            }
            contradicted = self.transition_result(fixture, action, payload | {"early_landing": unrelated_segment})
            self.assertEqual(("rejected", "unchanged"), (contradicted["status"], contradicted["effect"]), contradicted)
            self.assertIn(
                f"first-parent attempt evidence at {landing['landed_revision']}", str(contradicted["message"])
            )
            if landing["pre_landing_revision"] != brief.base_revision:
                broader = landing | {
                    "pre_landing_revision": brief.base_revision,
                    "pre_landing_depth": 3,
                    "operator_observation": "The operator includes the earlier target commit.",
                }
                contradicted = self.transition_result(fixture, action, payload | {"early_landing": broader})
                self.assertEqual(
                    ("rejected", "unchanged"), (contradicted["status"], contradicted["effect"]), contradicted
                )
                self.assertIn("contradicts first-parent attempt evidence", str(contradicted["message"]))
        rebound = self.transition_result(fixture, action, payload)
        self.assertEqual("committed", rebound["status"], rebound)
        return replace(fixture, brief=brief)

    def dispatch_input(self, fixture: CheckpointFixture, action: JsonObject) -> JsonObject:
        return {
            "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
            "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
            "environment": {
                "schema": "pinboard-dispatch/v2",
                "runtime": "codex",
                "background": False,
                "checkout": str(fixture.project),
                "branch": fixture.brief.branch,
                "starting_revision": fixture.brief.base_revision,
                "host_id": "codex",
                "fresh_context": True,
                "lease_ttl_seconds": 3600,
                "permissions": ["repository-read", "repository-write"],
            },
            "prompt": None,
        }

    def verify_dispatch(self, fixture: CheckpointFixture, preimage: str) -> None:
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        self.assertIn("dispatch.kind 'ordinary'", str(action["label"]))
        dispatched = fixture.call_advertised_tool(
            server.DISPATCH_TOOL,
            {
                **self.roots(fixture),
                "dispatch": self.dispatch_input(fixture, action) | {"kind": "ordinary"},
            },
        )
        self.assertEqual("ready", dispatched["status"], dispatched)
        selector = self.json_object(dispatched["prompt_reference"])["selector"]
        self.assertIn(
            f"follow-up preimage {preimage}", read_artifact_bytes(fixture.work, str(selector)).decode("utf-8")
        )

    def commission(
        self, fixture: CheckpointFixture, early_parent: str, early_revision: str, preimage: str
    ) -> JsonObject:
        attempt_id = AttemptId(fixture.brief.attempt_id)
        context = fixture.store.read_candidate_snapshot_context(attempt_id)
        assert context is not None
        ready_request = self.ready_review_request(fixture, fixture.candidate_revision, "follow-up-reviewer", "a" * 64)
        subject = dispatch_models.ReviewerPromptSubject(
            fixture.brief.attempt_id,
            fixture.candidate_revision,
            context.reference.content_sha256,
            str(ready_request["accepted_brief_sha256"]),
            str(ready_request["result_sha256"]),
        )
        followup_only = dispatch_models.publish_agent_prompt(
            fixture.store,
            ArtifactRepository(resolve_durable_roots(fixture.project, fixture.work)),
            item_id=WorkItemId(fixture.brief.item_id),
            subject=subject,
            prompt="Review only the follow-up candidate.\n",
            accepted_at=datetime.now(UTC),
        )
        assert isinstance(followup_only, dispatch_models.PublishedAgentPrompt)
        rejected = fixture.call_advertised_tool(
            server.REVIEW_JOB_TOOL,
            {
                **self.roots(fixture),
                "review": ready_request | {"reviewer_prompt_sha256": followup_only.reference.sha256},
            },
        )
        self.assertEqual("REVIEWER_PROMPT_NOT_COMMISSIONED", rejected["code"], rejected)
        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("ready", job["status"], job)
        prompt_ref = self.json_object(job["prompt_reference"])
        prompt = read_artifact_bytes(fixture.work, str(prompt_ref["selector"])).decode("utf-8")
        self.assertIn(f"{early_parent}..{early_revision}", prompt)
        self.assertIn(f"follow-up preimage {preimage}", prompt)
        self.assertIn("Review both item patches", prompt)
        result = fixture.call_advertised_tool(
            server.REVIEW_JOB_TOOL,
            {
                **self.roots(fixture),
                "review": ready_request | {"reviewer_prompt_sha256": prompt_ref["sha256"]},
            },
        )
        self.assertEqual("recorded", result["status"], result)
        self.assertEqual(preimage, self.json_object(result["merge_readiness"])["base_revision"])
        return ready_request | {"ready_ref": self.json_object(result["candidate_review"])["artifact_ref_id"]}

    def create_early_landing(self, fixture: CheckpointFixture, initial: str) -> tuple[str, str, str | None]:
        early_parent = fixture.brief.base_revision
        early_revision = fixture.candidate_revision
        returned_prefix = None
        if initial in {"two-parent", "squash", "returned-squash", "rebased-fast-forward"}:
            git(fixture.project, "switch", "-c", "main", early_parent)
            if initial in {"two-parent", "rebased-fast-forward"}:
                (fixture.project / "target-before.txt").write_text("earlier unrelated target change\n")
                early_parent = self.commit_all(fixture.project, "Earlier unrelated target work")
            if initial == "two-parent":
                git(fixture.project, "merge", "--no-ff", "--no-commit", fixture.brief.branch)
                (fixture.project / "merge-resolution.txt").write_text("change made during the item merge\n")
                early_revision = self.commit_all(fixture.project, "Early item landing")
            elif initial == "rebased-fast-forward":
                git(fixture.project, "switch", fixture.brief.branch)
                git(fixture.project, "rebase", "main")
                git(fixture.project, "switch", "main")
                git(fixture.project, "merge", "--ff-only", fixture.brief.branch)
                early_revision = git(fixture.project, "rev-parse", "HEAD")
            else:
                git(fixture.project, "merge", "--squash", fixture.brief.branch)
                early_revision = self.commit_all(fixture.project, "Early item landing")
        else:
            if initial == "returned-descendant":
                returned_prefix = early_revision
                (fixture.project / "early-correction.txt").write_text("unreviewed correction on the original branch\n")
                early_revision = self.commit_all(fixture.project, "Correct the returned original candidate")
            git(fixture.project, "switch", "-c", "main")
        return early_parent, early_revision, returned_prefix

    def land_early(
        self, fixture: CheckpointFixture, initial: str, return_history_id: int | None
    ) -> tuple[CheckpointFixture, str, str, str]:
        early_parent, early_revision, returned_prefix = self.create_early_landing(fixture, initial)
        (fixture.project / "target-only.txt").write_text("unrelated target change\n")
        preimage = self.commit_all(fixture.project, "Unrelated target work")
        branch = "follow-up"
        if initial in {"same-branch-fast-forward", "returned-same-branch"}:
            branch = fixture.brief.branch
            git(fixture.project, "switch", branch)
            git(fixture.project, "merge", "--ff-only", "main")
        else:
            git(fixture.project, "switch", "-c", branch)
        if initial == "returned-target-sync":
            git(fixture.project, "branch", "-f", fixture.brief.branch, "main")
        elif return_history_id is not None and returned_prefix is None and branch != fixture.brief.branch:
            self.verify_return_checkout_recovery(fixture, return_history_id, preimage)
            git(fixture.project, "branch", "-D", fixture.brief.branch)
        observation = None
        if initial == "operator-observed":
            git(fixture.project, "branch", "-D", fixture.brief.branch)
            observation = "The operator matched the original PR to the selected local landing commit."
        elif initial in {"unprotected", "same-branch-fast-forward", "rebased-fast-forward"}:
            observation = "The operator verified the original PR fast-forwarded from the preceding target commit."
        elif initial == "returned-descendant":
            observation = "The operator verified the fast-forward included the returned commit and its correction."
        elif initial == "squash":
            observation = "The operator verified the original PR was squashed at the selected commit."
        landing: JsonObject = {
            "target": "main",
            "pre_landing_revision": early_parent,
            "landed_revision": early_revision,
            "followup_preimage": preimage,
            "pre_landing_depth": 2 if returned_prefix is None else 3,
            "landed_depth": 1,
            "operator_observation": observation,
        }
        fixture = self.bind_followup(
            fixture,
            branch,
            landing,
            proven=initial not in {"squash", "returned-squash"},
            returned_prefix=returned_prefix,
        )
        return fixture, early_parent, early_revision, preimage

    def verify_return_checkout_recovery(
        self, fixture: CheckpointFixture, return_history_id: int, preimage: str
    ) -> None:
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        label = str(action["label"])
        self.assertIn("pinboard_actions", label)
        self.assertIn("action_id.kind 'rebind-attempt'", label)
        self.assertIn(f"checkout_branch expected '{fixture.brief.branch}', observed 'follow-up'", label)
        self.assertIn(f"checkout_head expected '{fixture.candidate_revision}', observed '{preimage}'", label)
        self.assertNotIn("dispatch.kind 'local-correction'", label)
        request: JsonObject = {
            **self.roots(fixture),
            "attempt_id": fixture.brief.attempt_id,
            "selection": {"kind": "current-candidate", "return_history_id": return_history_id},
        }
        rejected = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, request)
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", rejected["code"], rejected)
        self.assertIn("action_id.kind 'rebind-attempt'", str(rejected["message"]))
        self.assertNotIn("dispatch.kind 'local-correction'", str(rejected["message"]))
        mismatches = rejected["mismatches"]
        assert isinstance(mismatches, list)
        self.assertEqual(
            {"checkout_branch", "checkout_head"},
            {self.json_object(mismatch)["field"] for mismatch in mismatches},
        )
        historical = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL,
            request | {"selection": {"kind": "historical", "return_history_id": return_history_id}},
        )
        self.assertEqual("ready", historical["status"], historical)

    def test_ordinary_rebind_distinguishes_early_landing_from_unrelated_target_advance(self) -> None:
        for landing in (
            "absent",
            "same-branch-target-sync",
            "cross-branch-target-sync",
            "fast-forward",
            "two-parent",
            "returned-descendant",
        ):
            with self.subTest(landing=landing):
                fixture = self.terminalize_brief(
                    self.checkpoint_fixture(
                        local=True, candidate_form="current-head", submitted=landing == "returned-descendant"
                    )
                )
                if landing == "returned-descendant":
                    returned = self.transition_result(
                        fixture,
                        self.project_action(fixture, "return-for-correction:work-a-1"),
                        {"reason": "Complete the missing behavior."},
                    )
                    self.assertEqual("committed", returned["status"], returned)
                    (fixture.project / "early-correction.txt").write_text("unreviewed correction\n")
                    self.commit_all(fixture.project, "Correct the returned original candidate")
                git(fixture.project, "switch", "-c", "main", fixture.brief.base_revision)
                if landing in {"fast-forward", "returned-descendant"}:
                    git(fixture.project, "merge", "--ff-only", fixture.brief.branch)
                elif landing == "two-parent":
                    git(fixture.project, "merge", "--no-ff", "--no-commit", fixture.brief.branch)
                    self.commit_all(fixture.project, "Two-parent item landing")
                (fixture.project / "target-only.txt").write_text("unrelated target change\n")
                preimage = self.commit_all(fixture.project, "Unrelated target work")
                branch = "follow-up"
                if landing in {"same-branch-target-sync", "cross-branch-target-sync"}:
                    git(fixture.project, "switch", fixture.brief.branch)
                    git(fixture.project, "reset", "--hard", preimage)
                    if landing == "same-branch-target-sync":
                        branch = fixture.brief.branch
                if branch != fixture.brief.branch:
                    git(fixture.project, "switch", "-c", branch)
                reference_id = self.publish_rebind_brief(fixture, preimage, branch=branch)
                rebound = self.transition_result(
                    fixture,
                    self.project_action(fixture, "rebind-attempt:work-a-1"),
                    {"branch": branch, "base_revision": preimage, "brief_artifact_ref_id": reference_id},
                )
                attempt = fixture.store.read_attempt_context(AttemptId(fixture.brief.attempt_id))
                assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
                if landing in {"two-parent", "returned-descendant"}:
                    self.assertEqual(("rejected", "unchanged"), (rebound["status"], rebound["effect"]), rebound)
                    self.assertIn("with early_landing and the unchanged trusted base_revision", str(rebound["message"]))
                    if landing == "returned-descendant":
                        self.assertIn(
                            f"from first-parent landing {fixture.candidate_revision}", str(rebound["message"])
                        )
                    self.assertEqual(fixture.brief.base_revision, attempt.base_revision)
                else:
                    self.assertEqual("committed", rebound["status"], rebound)
                    self.assertEqual(preimage, attempt.base_revision)

    def verify_early_binding(
        self,
        fixture: CheckpointFixture,
        fresh: SQLiteWorkStore,
        expected: tuple[str, str, str],
        *,
        operator_attributed: bool,
    ) -> None:
        attempt_id = AttemptId(fixture.brief.attempt_id)
        attempt = fresh.read_attempt_context(attempt_id)
        assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(fixture.brief.base_revision, attempt.base_revision)
        stored = fresh.read_early_continuation(
            attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision, snapshot_ref_id=None
        )
        assert stored is not None
        landing = stored.landing
        self.assertEqual(expected, (landing.pre_landing_revision, landing.landed_revision, landing.followup_preimage))
        if operator_attributed:
            self.assertIsInstance(stored.attribution, work_models.EarlyOperatorAttribution)
            early_patch = read_commit_patch(fixture.project, landing.pre_landing_revision, landing.landed_revision)
            self.assertEqual(sha256(early_patch).hexdigest(), stored.diff_sha256)
            self.assertIn(b"tracked.txt", early_patch)
            self.assertNotIn(b"target-before.txt", early_patch)
            self.assertNotIn(b"target-only.txt", early_patch)

    def verify_isolated_followup_admission(
        self, fixture: CheckpointFixture, observed: JsonObject, preimage: str, lease: JsonObject
    ) -> None:
        submission = self.json_object(observed["submission"])
        self.assertEqual(
            (fixture.brief.base_revision, preimage, "commit-required", preimage),
            (
                observed["accepted_base_revision"],
                observed["preimage_revision"],
                submission["kind"],
                submission["head_revision"],
            ),
        )
        message = "isolated attempt requires a clean HEAD commit"
        self.assertIn(message, str(submission["message"]))
        self.assertIn(f"comparison preimage {preimage}", str(submission["message"]))
        self.assertEqual("submit-head-commit", submission["next_step"])
        cannot_submit = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease),
            {"candidate": observed["candidate"]},
        )
        self.assertEqual(("rejected", "unchanged"), (cannot_submit["status"], cannot_submit["effect"]))
        self.assertIn(message, str(cannot_submit["message"]))

    def test_mutable_branch_patch_cannot_attribute_a_squash_and_later_target_work(self) -> None:
        fixture = self.terminalize_brief(
            self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        )
        early_parent, _, _ = self.create_early_landing(fixture, "squash")
        (fixture.project / "target-only.txt").write_text("unrelated target change\n")
        target = self.commit_all(fixture.project, "Unrelated target work")
        git(fixture.project, "switch", fixture.brief.branch)
        git(fixture.project, "cherry-pick", "--no-commit", target)
        branch_tip = self.commit_all(fixture.project, "Copy target changes onto the old branch")
        self.assertNotEqual(target, branch_tip)
        self.assertEqual(
            read_commit_patch(fixture.project, early_parent, target),
            read_commit_patch(fixture.project, early_parent, branch_tip),
        )
        git(fixture.project, "switch", "-c", "follow-up", "main")

        reference_id = self.publish_rebind_brief(fixture, fixture.brief.base_revision, branch="follow-up")
        before = inspect_state(fixture.store)
        rejected = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": "follow-up",
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": reference_id,
                "early_landing": {
                    "target": "main",
                    "pre_landing_revision": early_parent,
                    "landed_revision": target,
                    "followup_preimage": target,
                    "pre_landing_depth": 2,
                    "landed_depth": 0,
                    "operator_observation": None,
                },
            },
        )
        self.assertEqual(("rejected", "unchanged"), (rejected["status"], rejected["effect"]), rejected)
        self.assertIn("early_landing.operator_observation", str(rejected["message"]))
        self.assertEqual(before, inspect_state(fixture.store))

    def test_early_local_return_dispatches_discovered_leaf_after_reattaching_checkout(self) -> None:
        fixture = self.terminalize_brief(
            self.checkpoint_fixture(
                local=True,
                candidate_form="current-head",
                submitted=False,
                checkout_selection=work_models.CheckoutSelection.ISOLATED,
            )
        )
        fixture, _, _, preimage = self.land_early(fixture, "two-parent", None)
        (fixture.project / "follow-up.txt").write_text("Finish the item.\n")
        head = self.commit_all(fixture.project, "Follow-up patch")
        attempt_id = fixture.brief.attempt_id
        lease = self.native_attempt_acquire(fixture, "follow-up-worker")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", attempt_id, role="worker", lease=lease),
            {"candidate": head},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        returned = self.transition_result(
            fixture, self.project_action(fixture, "return-for-correction:work-a-1"), {"reason": "Complete the item."}
        )
        self.assertEqual("committed", returned["status"], returned)
        return_id = returned["history_id"]
        assert isinstance(return_id, int)
        context = fixture.call_advertised_tool(
            server.CORRECTION_CONTEXT_TOOL,
            {**self.roots(fixture), "attempt_id": attempt_id, "correction_history_id": return_id},
        )
        self.assertEqual("ready", context["status"], context)
        action = self.native_actions(fixture, "dispatch", attempt_id)
        kind = str(action["label"]).partition("dispatch.kind '")[2].partition("'")[0]
        request: JsonObject = {
            **self.roots(fixture),
            "dispatch": self.dispatch_input(fixture, action)
            | {
                "kind": kind,
                "correction_history_id": return_id,
                "review_id": "local-follow-up-review",
                "brief_review": {
                    "schema": "pinboard-local-correction-source-review/v1",
                    "accepted_brief_sha256": context["effective_brief_sha256"],
                    "starting_candidate": context["starting_candidate"],
                    "correction_input": {"reason": context["correction_reason"]},
                    "reviewer_task_id": "independent-follow-up-reviewer",
                    "assessment": "The reviewed follow-up snapshot is the exact current return.",
                },
            },
        }

        git(fixture.project, "switch", "--detach", head)
        before = inspect_state(fixture.store)
        rejected = fixture.call_advertised_tool(server.DISPATCH_TOOL, request)
        self.assertEqual(("DISPATCH_BRANCH_MISMATCH", "unchanged"), (rejected["code"], rejected["effect"]), rejected)
        self.assertEqual(
            [{"field": "checkout_branch", "expected": fixture.brief.branch, "observed": None}], rejected["mismatches"]
        )
        observed = rejected["observed"]
        assert isinstance(observed, list)
        self.assertIn({"field": "followup_preimage", "value": preimage}, observed)
        self.assertIn("action_id.kind 'rebind-attempt'", str(rejected["message"]))
        self.assertEqual(before, inspect_state(fixture.store))

        git(fixture.project, "switch", fixture.brief.branch)
        self.assert_local_dispatch_recovers_after_assessed_drift(fixture, return_id, request)
        ready = fixture.call_advertised_tool(server.DISPATCH_TOOL, request)
        self.assertEqual("ready", ready["status"], ready)
        self.assertEqual("local-correction", kind)

    def assert_local_dispatch_recovers_after_assessed_drift(
        self, fixture: CheckpointFixture, return_id: int, exact_request: JsonObject
    ) -> None:
        roots = self.roots(fixture)
        selection_request: JsonObject = {
            **roots,
            "attempt_id": fixture.brief.attempt_id,
            "selection": {"kind": "current-candidate", "return_history_id": return_id},
        }
        returned = fixture.call_advertised_tool(server.RETURN_CONTEXT_TOOL, selection_request)
        self.assertEqual("ready", returned["status"], returned)
        local_dispatch = self.json_object(exact_request["dispatch"])
        local_review = self.json_object(local_dispatch["brief_review"])
        assessed_review: JsonObject = {
            "schema": "pinboard-current-correction-source-review/v1",
            "boundary": "local",
            "source_review": local_review,
            "current_candidate": self.json_object(returned["context"])["current_candidate"],
        }
        tracked = fixture.project / "follow-up.txt"
        original = tracked.read_bytes()
        omitted = fixture.project / "notes.txt"
        for path, field in ((tracked, "current_candidate"), (omitted, "omitted_untracked_paths")):
            with self.subTest(drift=field):
                assessment = local_dispatch | {
                    "kind": "candidate-correction",
                    "review_id": f"{field}-assessment",
                    "brief_review": assessed_review,
                }
                changed_bytes = b"An edit after independent assessment.\n"
                path.write_bytes(changed_bytes)
                try:
                    before = inspect_state(fixture.store)
                    rejected = fixture.call_advertised_tool(server.DISPATCH_TOOL, roots | {"dispatch": assessment})
                    self.assertEqual(
                        ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged"), (rejected["code"], rejected["effect"]), rejected
                    )
                    mismatches = rejected["mismatches"]
                    assert isinstance(mismatches, list)
                    self.assertEqual([field], [self.json_object(value)["field"] for value in mismatches], rejected)
                    exact_rejected = fixture.call_advertised_tool(server.DISPATCH_TOOL, exact_request)
                    self.assertEqual(
                        ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged"),
                        (exact_rejected["code"], exact_rejected["effect"]),
                        exact_rejected,
                    )
                    self.assertEqual(before, inspect_state(fixture.store))
                    self.assertEqual(changed_bytes, path.read_bytes())
                    self.assertIn("restore the exact returned checkout", str(exact_rejected["message"]))
                    self.assertIn("dispatch.kind 'local-correction'", str(exact_rejected["message"]))

                    message = str(rejected["message"])
                    self.assertIn("pinboard_return_context", message)
                    self.assertIn("fresh independent assessment", message)
                    selection = message.partition("selection.kind '")[2].partition("'")[0]
                    leaf = message.partition("dispatch.kind '")[2].partition("'")[0]
                    self.assertEqual(("current-candidate", "candidate-correction"), (selection, leaf), rejected)
                    refreshed = fixture.call_advertised_tool(
                        server.RETURN_CONTEXT_TOOL,
                        {**selection_request, "selection": {"kind": selection, "return_history_id": return_id}},
                    )
                    self.assertEqual("ready", refreshed["status"], refreshed)
                    refreshed_binding = self.json_object(refreshed["context"])["current_candidate"]
                    self.assertNotEqual(assessed_review["current_candidate"], refreshed_binding)
                    retry = assessment | {
                        "kind": leaf,
                        "brief_review": assessed_review
                        | {
                            "current_candidate": refreshed_binding,
                            "source_review": local_review
                            | {"assessment": f"The current checkout and its changed {field} were reassessed."},
                        },
                    }
                    ready = fixture.call_advertised_tool(server.DISPATCH_TOOL, roots | {"dispatch": retry})
                    self.assertEqual("ready", ready["status"], ready)
                    self.assertEqual(changed_bytes, path.read_bytes())
                finally:
                    if path == tracked:
                        tracked.write_bytes(original)
                    else:
                        omitted.unlink()

    def test_combined_review_covers_early_and_multi_commit_followup_landings(self) -> None:
        for initial in (
            "unprotected",
            "same-branch-fast-forward",
            "operator-observed",
            "rebased-fast-forward",
            "returned",
            "returned-same-branch",
            "returned-descendant",
            "returned-target-sync",
            "amended-ready",
            "two-parent",
            "squash",
            "returned-squash",
        ):
            with self.subTest(initial=initial):
                returned = initial.startswith("returned")
                fixture = self.terminalize_brief(
                    self.checkpoint_fixture(
                        local=True,
                        candidate_form="current-head",
                        submitted=returned or initial == "amended-ready",
                        checkout_selection=(
                            work_models.CheckoutSelection.ISOLATED
                            if initial == "returned"
                            else work_models.CheckoutSelection.MAIN
                        ),
                    )
                )
                return_history_id = None
                if returned:
                    result = self.transition_result(
                        fixture,
                        self.project_action(fixture, "return-for-correction:work-a-1"),
                        {"reason": "Complete the missing behavior."},
                    )
                    self.assertEqual("committed", result["status"], result)
                    return_history_id = result["history_id"]
                    assert isinstance(return_history_id, int)
                    action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
                    self.assertIn("current-candidate", str(action["label"]))
                    self.assertIn("dispatch.kind 'local-correction'", str(action["label"]))
                first_review = None
                if initial == "amended-ready":
                    first_review = self.record_commissioned_review(
                        fixture, fixture.candidate_revision, "prior-reviewer"
                    )
                    result = self.transition_result(
                        fixture,
                        self.project_action(fixture, "record-amendment:work-a-1"),
                        {
                            "schema": "pinboard-attempt-amendment/v1",
                            "amendment_class": "in-scope-behavioral",
                            "change": "Finish the promised behavior.",
                            "reason": "The original patch needs a follow-up.",
                            "human_decision": "Approve the follow-up repair.",
                        },
                    )
                    self.assertEqual("committed", result["status"], result)
                active = self.json_object(self.inspect(fixture)["continuation"])
                next_op = self.json_object(active["next_operation"])
                self.assertEqual("dispatch", self.json_object(next_op["action"])["action_kind"])
                fixture, early_parent, early_revision, preimage = self.land_early(fixture, initial, return_history_id)
                fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
                attempt_id = AttemptId(fixture.brief.attempt_id)
                self.verify_early_binding(
                    fixture,
                    fresh,
                    (early_parent, early_revision, preimage),
                    operator_attributed=initial
                    in {
                        "unprotected",
                        "same-branch-fast-forward",
                        "operator-observed",
                        "rebased-fast-forward",
                        "returned-descendant",
                        "squash",
                    },
                )
                self.verify_dispatch(fixture, preimage)
                observed = fixture.call_advertised_tool(
                    server.CANDIDATE_OBSERVE_TOOL,
                    {
                        **self.roots(fixture),
                        "attempt_id": fixture.brief.attempt_id,
                    },
                )
                self.assertEqual("observed", observed["status"], observed)
                lease = self.native_attempt_acquire(fixture, "follow-up-worker")
                if initial == "returned":
                    self.verify_isolated_followup_admission(fixture, observed, preimage, lease)
                for name in ("fix.txt", "test.txt"):
                    (fixture.project / name).write_text(f"follow-up {name}\n")
                    head = self.commit_all(fixture.project, f"Follow-up {name}")
                fixture = replace(fixture, candidate_revision=head)
                submitted = self.transition_result(
                    fixture,
                    self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease),
                    {"candidate": head},
                )
                self.assertEqual("committed", submitted["status"], submitted)
                followup = read_candidate_evidence(fresh, attempt_id, head)
                assert not isinstance(followup, DecisionFailure)
                self.assertEqual(preimage, followup.snapshot.preimage_revision)
                self.assertIn(b"fix.txt", followup.snapshot.diff)
                self.assertNotIn(b"early-correction.txt", followup.snapshot.diff)
                self.assertNotIn(b"tracked.txt", followup.snapshot.diff)
                self.assertNotIn(b"target-only.txt", followup.snapshot.diff)
                if first_review is not None:
                    prior = self.json_object(first_review["candidate_review"])
                    self.assertTrue(read_artifact_bytes(fixture.work, str(prior["selector"])))
                ready = self.commission(fixture, early_parent, early_revision, preimage)
                self.verify_completion(fixture, early_revision, preimage, head, ready)

    def test_ready_early_continuation_rebinds_only_to_a_moved_followup_preimage(self) -> None:
        fixture = self.terminalize_brief(
            self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        )
        fixture, early_parent, early_revision, preimage = self.land_early(fixture, "two-parent", None)
        attempt_id = AttemptId(fixture.brief.attempt_id)
        lease = self.native_attempt_acquire(fixture, "follow-up-worker")
        (fixture.project / "follow-up.txt").write_text("Complete the item.\n")
        head = self.commit_all(fixture.project, "Follow-up patch")
        fixture = replace(fixture, candidate_revision=head)
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease),
            {"candidate": head},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        self.commission(fixture, early_parent, early_revision, preimage)

        brief = fixture.brief
        reference_id = self.publish_rebind_brief(fixture, brief.base_revision, branch=brief.branch)
        payload: JsonObject = {
            "branch": brief.branch,
            "base_revision": brief.base_revision,
            "brief_artifact_ref_id": reference_id,
        }
        landing: JsonObject = {
            "target": "main",
            "pre_landing_revision": early_parent,
            "landed_revision": early_revision,
            "followup_preimage": preimage,
            "pre_landing_depth": 2,
            "landed_depth": 1,
            "operator_observation": None,
        }
        action = self.project_action(fixture, "rebind-attempt:work-a-1")
        before = inspect_state(fixture.store)
        for refused in (payload, payload | {"early_landing": landing}):
            rejected = self.transition_result(fixture, action, refused)
            self.assertEqual(("rejected", "unchanged"), (rejected["status"], rejected["effect"]), rejected)
            self.assertEqual(before, inspect_state(fixture.store))

        git(fixture.project, "switch", "main")
        (fixture.project / "more-target.txt").write_text("Unrelated target work.\n")
        new_preimage = self.commit_all(fixture.project, "Advance target")
        git(fixture.project, "switch", brief.branch)
        git(fixture.project, "merge", "--no-edit", "main")
        updated = landing | {"followup_preimage": new_preimage, "pre_landing_depth": 3, "landed_depth": 2}
        synced = self.transition_result(fixture, action, payload | {"early_landing": updated})
        self.assertEqual("committed", synced["status"], synced)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.verify_early_binding(
            fixture, fresh, (early_parent, early_revision, new_preimage), operator_attributed=False
        )
        after = fresh.read_attempt_context(attempt_id)
        assert isinstance(after, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(work_models.AttemptState.ACTIVE, after.state)
        self.assertIsNone(after.candidate_revision)
        observed = fixture.call_advertised_tool(
            server.CANDIDATE_OBSERVE_TOOL, {**self.roots(fixture), "attempt_id": fixture.brief.attempt_id}
        )
        self.assertEqual("observed", observed["status"], observed)
        admission = self.json_object(observed["submission"])
        self.assertIn(f"comparison preimage {new_preimage}", str(admission["message"]))
        lease = self.native_attempt_acquire(fixture, "synced-worker")
        synced_head = git(fixture.project, "rev-parse", "HEAD")
        submitted = self.transition_result(
            fixture,
            self.native_actions(fixture, "submit-review", fixture.brief.attempt_id, role="worker", lease=lease),
            {"candidate": synced_head},
        )
        self.assertEqual("committed", submitted["status"], submitted)
        snapshot = read_candidate_evidence(fresh, attempt_id, synced_head)
        assert not isinstance(snapshot, DecisionFailure)
        self.assertEqual(new_preimage, snapshot.snapshot.preimage_revision)
        self.assertIn(b"follow-up.txt", snapshot.snapshot.diff)
        self.assertNotIn(b"more-target.txt", snapshot.snapshot.diff)

    def verify_completion(
        self, fixture: CheckpointFixture, early_revision: str, preimage: str, head: str, ready: JsonObject
    ) -> None:
        git(fixture.project, "switch", "main")
        git(fixture.project, "merge", "--ff-only", fixture.brief.branch)
        (fixture.project / "later-target.txt").write_text("another unrelated target change\n")
        self.commit_all(fixture.project, "Target moves after follow-up landing")
        landed: JsonObject = {
            "target": "main",
            "pre_landing_revision": preimage,
            "landed_revision": head,
            "target_depths": {"pre_landing": 3, "landed": 1},
        }
        wrong = fixture.call_advertised_tool(
            server.REVIEW_JOB_TOOL,
            {
                **self.roots(fixture),
                "review": {
                    **landed,
                    "kind": "observe-landing-difference",
                    "attempt_id": fixture.brief.attempt_id,
                    "candidate_review_ref_id": ready["ready_ref"],
                    "pre_landing_revision": early_revision,
                    "target_depths": {"pre_landing": 4, "landed": 1},
                },
            },
        )
        self.assertEqual(("rejected", "unchanged"), (wrong["status"], wrong["effect"]), wrong)
        payload: JsonObject = {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Close the combined landing.",
            "candidate": head,
            "evidence": "Both exact segments landed.",
            "reviewer_task_id": ready["reviewer_task_id"],
            "result_sha256": ready["result_sha256"],
            "review_sha256": ready["review_sha256"],
            "packages": [],
            "landed": landed,
        }
        close = self.transition_result(fixture, self.project_action(fixture, "complete:work-a-1"), payload)
        self.assertEqual("committed", close["status"], close)
        self.assertEqual("done", self.json_object(self.inspect(fixture)["continuation"])["state"])
        self.run_json_cli(*fixture.common, "validate")
        self.run_json_cli(*fixture.common, "export")

    def test_hooks_flag_only_the_named_merged_or_missing_branch_and_unbound_publication(self) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        _link_default_board(fixture)
        git(fixture.project, "switch", "-c", "main", fixture.brief.base_revision)
        git(fixture.project, "merge", "--squash", fixture.brief.branch)
        (fixture.project / "unrelated.txt").write_text("The target commit has independent content too.\n")
        self.commit_all(fixture.project, "Squash item patch with a non-overlapping target edit")
        self.assertNotEqual(fixture.candidate_revision, git(fixture.project, "rev-parse", "HEAD"))
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    git(fixture.project, "branch", "-D", fixture.brief.branch)
                stop = _codex_stop_payload(
                    fixture.project, "The early PR landed.", session_id=fixture.brief.owner_task_id
                )
                code, stdout, stderr = _run_codex_stop(stop)
                self.assertEqual((0, ""), (code, stderr))
                self.assertIn("cannot close without commissioned review", stdout)
                self.assertIn("missing locally" if missing else "already merged", stdout)
                self.assertEqual(
                    (0, "", ""),
                    _run_codex_stop(
                        _codex_stop_payload(fixture.project, "The early PR landed.", session_id="unrelated-session")
                    ),
                )
        for command in ("git push origin main", "gh pr create --draft"):
            payload = _post_tool_use_payload(fixture.project, command, session_id=fixture.brief.owner_task_id)
            code, stdout, stderr = _run_post_tool_use(payload)
            self.assertEqual((0, ""), (code, stderr))
            self.assertIn("unbound branch", stdout)
            self.assertIn("work-a-1", stdout)
        view = _post_tool_use_payload(fixture.project, "gh pr view", session_id=fixture.brief.owner_task_id)
        self.assertEqual((0, "", ""), _run_post_tool_use(view))

    def test_hooks_use_continued_review_for_its_observed_tip_and_warn_after_a_move_or_amendment(self) -> None:
        fixture = self.terminalize_brief(self.checkpoint_fixture(local=True, candidate_form="current-head"))
        _link_default_board(fixture)
        self.record_commissioned_review(fixture, fixture.candidate_revision, "reviewer")
        continued = self.transition_result(
            fixture,
            self.project_action(fixture, "accept-review-and-continue:work-a-1"),
            {"candidate": fixture.candidate_revision, "evidence": "Ready review verified. Continue to completion."},
        )
        self.assertEqual("committed", continued["status"], continued)
        continuation = self.json_object(self.inspect(fixture)["continuation"])
        self.assertEqual(
            "complete", self.json_object(self.json_object(continuation["next_operation"])["action"])["action_kind"]
        )
        git(fixture.project, "switch", "-c", "main", fixture.brief.base_revision)
        git(fixture.project, "merge", "--ff-only", fixture.brief.branch)
        stop = _codex_stop_payload(fixture.project, "The reviewed PR landed.", session_id=fixture.brief.owner_task_id)
        publication = [
            _post_tool_use_payload(fixture.project, command, session_id=fixture.brief.owner_task_id)
            for command in ("git push origin main", "gh pr create --draft")
        ]
        self.assertEqual((0, "", ""), _run_codex_stop(stop))
        for event in publication:
            self.assertEqual((0, "", ""), _run_post_tool_use(event))
        git(fixture.project, "branch", "-D", fixture.brief.branch)
        self.assertEqual((0, "", ""), _run_codex_stop(stop))
        for event in publication:
            self.assertEqual((0, "", ""), _run_post_tool_use(event))
        git(fixture.project, "switch", "-c", fixture.brief.branch, fixture.candidate_revision)
        (fixture.project / "follow-up.txt").write_text("Work after the continued review.\n")
        self.commit_all(fixture.project, "Add work beyond the continued review")
        git(fixture.project, "switch", "main")
        git(fixture.project, "merge", "--ff-only", fixture.brief.branch)
        self.assertIn("already merged", _run_codex_stop(stop)[1])
        for event in publication:
            code, stdout, stderr = _run_post_tool_use(event)
            self.assertEqual((0, ""), (code, stderr))
            self.assertIn("still needs a commissioned review", stdout)
        git(fixture.project, "branch", "-D", fixture.brief.branch)
        amended = self.transition_result(
            fixture,
            self.project_action(fixture, "record-amendment:work-a-1"),
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "in-scope-behavioral",
                "change": "Finish the promised behavior.",
                "reason": "The reviewed patch needs a follow-up.",
                "human_decision": "Approve the follow-up repair.",
            },
        )
        self.assertEqual("committed", amended["status"], amended)
        self.assertIn("cannot close without commissioned review", _run_codex_stop(stop)[1])
        self.assertIn("still needs a commissioned review", _run_post_tool_use(publication[0])[1])

    def test_hooks_advance_an_accepted_checkpoint_after_its_branch_is_deleted(self) -> None:
        fixture = self.checkpoint_fixture(checkpoint_id="checkpoint-1", candidate_form="current-head")
        _link_default_board(fixture)
        self.record_commissioned_review(fixture, fixture.candidate_revision, "checkpoint-reviewer")
        accepted = self.transition_result(
            fixture,
            self.project_action(fixture, "accept-checkpoint:work-a-1"),
            {
                "checkpoint": "checkpoint-1",
                "candidate": fixture.candidate_revision,
                "evidence": "Checkpoint 1 verified.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        push = _post_tool_use_payload(fixture.project, "git push origin HEAD", session_id=fixture.brief.owner_task_id)
        self.assertIn("next declared brief", _run_post_tool_use(push)[1])
        git(fixture.project, "switch", "-c", "main", fixture.brief.base_revision)
        git(fixture.project, "branch", "-D", fixture.brief.branch)
        stop = _codex_stop_payload(fixture.project, "Checkpoint 1 is accepted.", session_id=fixture.brief.owner_task_id)
        code, stdout, stderr = _run_codex_stop(stop)
        self.assertEqual((0, ""), (code, stderr))
        self.assertIn("next declared brief", stdout)
        self.assertNotIn("cannot close without commissioned review", stdout)
        self.assertEqual((0, "", ""), _run_post_tool_use(push))
