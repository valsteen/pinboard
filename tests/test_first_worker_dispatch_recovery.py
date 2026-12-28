"""End-to-end public MCP and unit tests for first worker dispatch recovery.

Exercises both entry states on a disposable board:
1. Preventing activation of a newly prepared cross-boundary brief whose reviewed
   authority is missing or modified at the accepted Git base revision, leaving
   the item ready and its preparation claim live.
2. Recovering an already-active pre-worker attempt (no worker-authority record)
   directly via same-attempt rebind, reloading saved brief and attempt state,
   obtaining a ready launch recipe bound to the correction, and preserving
   existing-worker fencing and stale-action rejection.
3. Recording the observed block -> item resume -> fresh reviewed dispatch route
   as the baseline for comparison, and verifying worker vs project/preparer
   rejection recovery scoping.
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.application import work_brief_models
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, RetryDisposition
from pinboard.mcp import common as mcp_common
from pinboard.mcp import contracts, mutation_operations, server
from tests.native_support import NativeTools, native_tools
from tests.work_brief_support import example_work_brief, ready_review

_HOST = "recovery-test-host"
_OWNER = "coordinator-task-1"
_REVIEWER = "brief-reviewer-task-1"
_WORKER = "worker-task-1"
_BASE_SECTION = "## Base Contract\n\nCommitted base authority.\n"
_WORKTREE_SECTION = "## Worktree Only\n\nUncommitted working-tree heading.\n"


def _obj(value: contracts.JsonValue) -> dict[str, contracts.JsonValue]:
    assert isinstance(value, dict), value
    return value


def _str(value: contracts.JsonValue) -> str:
    assert isinstance(value, str), value
    return value


def _int(value: contracts.JsonValue) -> int:
    assert isinstance(value, int) and not isinstance(value, bool), value
    return value


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", "-C", str(repo), *args),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _init_disposable_board() -> tuple[tempfile.TemporaryDirectory[str], Path, DurableRoots, str, str]:
    temporary = tempfile.TemporaryDirectory()
    project = Path(temporary.name).resolve()
    subprocess.run(("git", "init", "--quiet", "-b", "main", str(project)), check=True)
    doc = project / "docs" / "spec.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(f"# Spec\n\n{_BASE_SECTION}", encoding="utf-8")
    _git(project, "add", "docs/spec.md")
    _git(
        project,
        "-c",
        "user.name=Pinboard Test",
        "-c",
        "user.email=pinboard@example.invalid",
        "commit",
        "-m",
        "Initial base commit",
    )
    base_revision = _git(project, "rev-parse", "HEAD")
    branch = _git(project, "rev-parse", "--abbrev-ref", "HEAD")
    durable = resolve_durable_roots(project)
    initialize_database(durable, datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
    return temporary, project, durable, branch, base_revision


def _cross_boundary_brief(
    *,
    item_id: str,
    attempt_id: str,
    branch: str,
    base_revision: str,
    scope_revision: int,
    scope_digest: str,
    artifact_revision: int,
    selector: str,
    reviewed_sha256: str,
) -> work_brief_models.WorkBrief:
    template = example_work_brief()
    checkpoint = template.checkpoint
    assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    authority = work_brief_models.ReviewedAuthority(
        authority_id="spec-doc",
        selector=selector,
        reviewed_sha256=reviewed_sha256,
        families=("base-contract",),
    )
    contract = replace_struct(
        checkpoint.contracts[0],
        authorization_basis=work_brief_models.AcceptedScopeAuthorization(
            item_id=item_id, scope_revision=scope_revision
        ),
    )
    coverage = replace_struct(
        checkpoint.coverage[0],
        authority_id="spec-doc",
        family="base-contract",
    )
    verification = replace_struct(
        checkpoint.verification[0],
        authorization_basis=work_brief_models.AcceptedScopeAuthorization(
            item_id=item_id, scope_revision=scope_revision
        ),
    )
    updated_checkpoint = replace_struct(
        checkpoint,
        checkpoint_id="delivery-checkpoint",
        title="Deliver recovery checkpoint",
        architecture_impact=work_brief_models.NoArchitectureImpact(reason="Disposable test fixture."),
        disposition=work_brief_models.TerminalCheckpointDisposition(),
        contracts=(contract,),
        reviewed_authorities=(authority,),
        coverage=(coverage,),
        verification=(verification,),
        deferrals=(),
    )
    return replace_struct(
        template,
        artifact_revision=artifact_revision,
        attempt_id=attempt_id,
        item_id=item_id,
        branch=branch,
        base_revision=base_revision,
        owner_task_id=_OWNER,
        accepted_scope=work_brief_models.AcceptedScope(revision=scope_revision, digest=scope_digest),
        checkout_selection=work_models.CheckoutSelection.MAIN,
        checkpoint=updated_checkpoint,
        obligation_correspondence=(
            work_brief_models.CurrentObligationCorrespondence(
                "deliver-recovery",
                work_brief_models.ContractRefObligationTarget(1),
            ),
        ),
    )


def _create_ready_item(
    native: NativeTools,
    roots: dict[str, contracts.JsonValue],
    item_id: str,
) -> tuple[int, str]:
    created = native.call_advertised_tool(
        server.PROPOSAL_CREATE_TOOL,
        {
            **roots,
            "actor_task_id": _OWNER,
            "actor_host_id": _HOST,
            "proposal": {
                "schema": "pinboard-proposal/v6",
                "proposal_id": item_id,
                "created_at": "2026-11-29T12:00:00Z",
                "source_task_id": _OWNER,
                "user_label": f"Recover {item_id}",
                "trigger": "Disposable MCP reproduction",
                "evidence": ["Disposable MCP test."],
                "why_it_matters": "Base checks and pre-worker rebind prevent stalled attempts.",
                "relation": {"kind": "independent", "item": None},
                "effect": "Coordinator recovers without block/resume workaround.",
                "unlock": "Clean first-worker launch.",
                "urgency_evidence": "Required for first-worker dispatch recovery.",
                "freshness_assumptions": ["Disposable board stays local."],
                "checkout_policy": "main",
                "route_facts": {
                    "size_class": "standard",
                    "architecture_impact": "none",
                    "external_effects": "none",
                    "declares_checkpoints": False,
                },
                "membership_intent": {"kind": "no-initiatives"},
                "related_disposition": {"kind": "none"},
                "obligations": [
                    {
                        "obligation_id": "deliver-recovery",
                        "statement": "Deliver verified recovery behavior.",
                        "deferral_policy": "forbidden",
                    }
                ],
                "position": None,
                "checkpoints": [],
            },
        },
    )
    assert created["status"] == "committed", created
    definition = native.call_advertised_tool(
        server.ITEM_DEFINITION_TOOL,
        {"request": {**roots, "operation": "current", "item_id": item_id}},
    )
    return _int(definition["definition_revision"]), _str(definition["definition_digest"])


def _publish_brief(
    native: NativeTools,
    roots: dict[str, contracts.JsonValue],
    brief: work_brief_models.WorkBrief,
) -> dict[str, contracts.JsonValue]:
    published = native.call_advertised_tool(
        server.BRIEF_PUBLISH_TOOL,
        {**roots, "brief": msgspec.to_builtins(brief)},
    )
    assert published["status"] == "committed", published
    return _obj(published["reference"])


def _find_action(
    native: NativeTools,
    request: dict[str, contracts.JsonValue],
    kind: str,
    subject: str,
) -> dict[str, contracts.JsonValue]:
    listed = native.call_advertised_tool(server.ACTIONS_TOOL, {"request": request})
    assert listed["status"] == "ok", listed
    actions = listed["actions"]
    assert isinstance(actions, list), listed
    for raw_action in actions:
        action = _obj(raw_action)
        action_id = _obj(action["action_id"])
        if action_id["kind"] == kind and action_id["subject"] == subject:
            return action
    raise AssertionError(f"Action {kind}:{subject} not found in {actions}")


def _dispatch_environment(project: Path, branch: str, base_revision: str) -> dict[str, contracts.JsonValue]:
    return {
        "schema": "pinboard-dispatch/v2",
        "runtime": "antigravity",
        "background": False,
        "checkout": str(project),
        "branch": branch,
        "starting_revision": base_revision,
        "host_id": _HOST,
        "fresh_context": True,
        "lease_ttl_seconds": 600,
        "permissions": ["repository-read", "repository-write"],
    }


def _reviewed_dispatch_payload(
    action: dict[str, contracts.JsonValue],
    project: Path,
    branch: str,
    base_revision: str,
    brief: work_brief_models.WorkBrief,
    review_id: str,
) -> dict[str, contracts.JsonValue]:
    review_json = _obj(msgspec.json.decode(ready_review(brief, reviewer=_REVIEWER)))
    return {
        "kind": "reviewed",
        "receipt": {
            "action_id": action["action_id"],
            "subject_revision": action["subject_revision"],
        },
        "checkpoint_id": "delivery-checkpoint",
        "environment": _dispatch_environment(project, branch, base_revision),
        "prompt": None,
        "brief_review": review_json,
        "review_id": review_id,
    }


def _activate_initial_attempt(
    native: NativeTools,
    roots: dict[str, contracts.JsonValue],
    item_id: str,
    attempt_id: str,
    branch: str,
    base_revision: str,
    scope_rev: int,
    scope_digest: str,
) -> None:
    prep = native.call_advertised_tool(
        server.PREPARATION_AUTHORITY_TOOL,
        {
            "request": {
                **roots,
                "operation": "start",
                "item_id": item_id,
                "task_id": _OWNER,
                "host_id": _HOST,
                "ttl_seconds": 600,
            }
        },
    )
    valid_initial = _cross_boundary_brief(
        item_id=item_id,
        attempt_id=attempt_id,
        branch=branch,
        base_revision=base_revision,
        scope_revision=scope_rev,
        scope_digest=scope_digest,
        artifact_revision=1,
        selector="docs/spec.md#Base Contract",
        reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
    )
    pub_initial = _publish_brief(native, roots, valid_initial)
    activate_action = _find_action(
        native,
        {
            **roots,
            "role": "preparer",
            "lease_id": prep["lease_id"],
            "generation": prep["generation"],
            "action_id": {"kind": "activate", "subject": item_id},
        },
        "activate",
        item_id,
    )
    activated = native.call_advertised_tool(
        server.TRANSITION_TOOL,
        {
            "request": {
                **roots,
                "role": "preparer",
                "lease_id": prep["lease_id"],
                "generation": prep["generation"],
                "receipt": {
                    "action_id": activate_action["action_id"],
                    "subject_revision": activate_action["subject_revision"],
                },
                "payload": {"brief_artifact_ref_id": pub_initial["artifact_ref_id"]},
            }
        },
    )
    assert activated["status"] == "committed", activated


def _rebind_attempt(
    native: NativeTools,
    roots: dict[str, contracts.JsonValue],
    rebind_action: dict[str, contracts.JsonValue],
    branch: str,
    base_revision: str,
    brief_ref_id: contracts.JsonValue,
) -> dict[str, contracts.JsonValue]:
    return native.call_advertised_tool(
        server.TRANSITION_TOOL,
        {
            "request": {
                **roots,
                "role": "project",
                "actor_task_id": _OWNER,
                "actor_host_id": _HOST,
                "receipt": {
                    "action_id": rebind_action["action_id"],
                    "subject_revision": rebind_action["subject_revision"],
                },
                "payload": {
                    "branch": branch,
                    "base_revision": base_revision,
                    "brief_artifact_ref_id": brief_ref_id,
                },
            }
        },
    )


class FirstWorkerDispatchRecoveryTest(unittest.TestCase):
    def test_activation_rejects_worktree_only_heading_and_mismatched_base_bytes_while_keeping_preparation_live(
        self,
    ) -> None:
        temporary, project, durable, branch, base_revision = _init_disposable_board()
        self.addCleanup(temporary.cleanup)
        roots: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(durable.work_root)}
        item_id = "entry-one"
        attempt_id = f"{item_id}-1"

        with native_tools() as native:
            scope_rev, scope_digest = _create_ready_item(native, roots, item_id)
            prep = native.call_advertised_tool(
                server.PREPARATION_AUTHORITY_TOOL,
                {
                    "request": {
                        **roots,
                        "operation": "start",
                        "item_id": item_id,
                        "task_id": _OWNER,
                        "host_id": _HOST,
                        "ttl_seconds": 600,
                    }
                },
            )
            self.assertEqual("committed", prep["status"])
            prep_lease = _str(prep["lease_id"])
            prep_gen = _int(prep["generation"])

            # Mutate the working tree only: add a worktree-only heading and alter the existing base heading.
            modified_base = "## Base Contract\n\nUncommitted working-tree edit.\n"
            (project / "docs" / "spec.md").write_text(
                f"# Spec\n\n{modified_base}\n{_WORKTREE_SECTION}",
                encoding="utf-8",
            )

            # 1a. Worktree-only heading missing at accepted Git base.
            missing_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=1,
                selector="docs/spec.md#Worktree Only",
                reviewed_sha256=hashlib.sha256(_WORKTREE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_missing = _publish_brief(native, roots, missing_brief)

            activate_action = _find_action(
                native,
                {
                    **roots,
                    "role": "preparer",
                    "lease_id": prep_lease,
                    "generation": prep_gen,
                    "action_id": {"kind": "activate", "subject": item_id},
                },
                "activate",
                item_id,
            )
            rejected_missing = native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "preparer",
                        "lease_id": prep_lease,
                        "generation": prep_gen,
                        "receipt": {
                            "action_id": activate_action["action_id"],
                            "subject_revision": activate_action["subject_revision"],
                        },
                        "payload": {"brief_artifact_ref_id": pub_missing["artifact_ref_id"]},
                    }
                },
            )
            self.assertEqual("rejected", rejected_missing["status"])
            self.assertEqual("TRANSITION_INPUT_INVALID", rejected_missing["code"])
            self.assertFalse(rejected_missing["state_changed"])
            missing_message = _str(rejected_missing["message"])
            self.assertIn("spec-doc", missing_message)
            self.assertIn("docs/spec.md#Worktree Only", missing_message)
            self.assertIn(base_revision, missing_message)
            self.assertIn("Publish a corrected brief", missing_message)

            status_after_missing = native.call_advertised_tool(
                server.ITEM_STATUS_TOOL,
                {"request": {**roots, "operation": "item", "item_id": item_id}},
            )
            self.assertEqual("ready", status_after_missing["state"])
            prep_status = native.call_advertised_tool(
                server.PREPARATION_AUTHORITY_TOOL,
                {"request": {**roots, "operation": "status", "item_id": item_id}},
            )
            self.assertEqual("present", prep_status["status"])
            self.assertEqual("active", prep_status["authority_status"])
            self.assertEqual(prep_lease, prep_status["lease_id"])

            # 1b. Existing heading with mismatched bytes relative to accepted Git base.
            mismatch_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=2,
                selector="docs/spec.md#Base Contract",
                reviewed_sha256=hashlib.sha256(modified_base.encode("utf-8")).hexdigest(),
            )
            pub_mismatch = _publish_brief(native, roots, mismatch_brief)
            rejected_mismatch = native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "preparer",
                        "lease_id": prep_lease,
                        "generation": prep_gen,
                        "receipt": {
                            "action_id": activate_action["action_id"],
                            "subject_revision": activate_action["subject_revision"],
                        },
                        "payload": {"brief_artifact_ref_id": pub_mismatch["artifact_ref_id"]},
                    }
                },
            )
            self.assertEqual("rejected", rejected_mismatch["status"])
            self.assertEqual("TRANSITION_INPUT_INVALID", rejected_mismatch["code"])
            mismatch_message = _str(rejected_mismatch["message"])
            self.assertIn("spec-doc", mismatch_message)
            self.assertIn("docs/spec.md#Base Contract", mismatch_message)
            self.assertIn(base_revision, mismatch_message)
            self.assertTrue(rejected_mismatch["mismatches"])

            # 1c. Corrected brief matching accepted base activates cleanly with the same live preparation claim.
            valid_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=3,
                selector="docs/spec.md#Base Contract",
                reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_valid = _publish_brief(native, roots, valid_brief)
            activated = native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "preparer",
                        "lease_id": prep_lease,
                        "generation": prep_gen,
                        "receipt": {
                            "action_id": activate_action["action_id"],
                            "subject_revision": activate_action["subject_revision"],
                        },
                        "payload": {"brief_artifact_ref_id": pub_valid["artifact_ref_id"]},
                    }
                },
            )
            self.assertEqual("committed", activated["status"])
            self.assertEqual("active", _obj(activated["item_status"])["state"])
            authority_status = native.call_advertised_tool(
                server.ATTEMPT_AUTHORITY_TOOL,
                {"request": {**roots, "operation": "status", "attempt_id": attempt_id}},
            )
            self.assertEqual("absent", authority_status["status"])

    def test_pre_worker_active_attempt_recovers_via_rebind_and_existing_worker_sibling_still_fences(self) -> None:
        temporary, project, durable, branch, base_revision = _init_disposable_board()
        self.addCleanup(temporary.cleanup)
        roots: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(durable.work_root)}
        item_id = "entry-two"
        attempt_id = f"{item_id}-1"

        with native_tools() as native:
            scope_rev, scope_digest = _create_ready_item(native, roots, item_id)
            _activate_initial_attempt(
                native, roots, item_id, attempt_id, branch, base_revision, scope_rev, scope_digest
            )

            # Publish a brief referencing a worktree-only heading and point the pre-existing active attempt at it
            # to reproduce an already-active pre-worker attempt whose brief fails dispatch's independent base check.
            invalid_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=2,
                selector="docs/spec.md#Worktree Only",
                reviewed_sha256=hashlib.sha256(_WORKTREE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_invalid = _publish_brief(native, roots, invalid_brief)
            with sqlite3.connect(durable.database_path) as connection:
                connection.execute(
                    "UPDATE attempts SET brief_artifact_ref_id = ? WHERE attempt_id = ?",
                    (_int(pub_invalid["artifact_ref_id"]), attempt_id),
                )
                connection.commit()

            # Confirm dispatch keeps its independent base-source check and rejects the invalid active attempt.
            dispatch_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "dispatch", "subject": attempt_id}},
                "dispatch",
                attempt_id,
            )
            invalid_dispatch = native.call_advertised_tool(
                server.DISPATCH_TOOL,
                {
                    **roots,
                    "dispatch": _reviewed_dispatch_payload(
                        dispatch_action, project, branch, base_revision, invalid_brief, "invalid-review-1"
                    ),
                },
            )
            self.assertEqual("rejected", invalid_dispatch["status"])
            self.assertEqual("DISPATCH_AUTHORITY_UNREADABLE", invalid_dispatch["code"])
            invalid_dispatch_message = _str(invalid_dispatch["message"])
            self.assertIn("docs/spec.md#Worktree Only", invalid_dispatch_message)
            self.assertIn(base_revision, invalid_dispatch_message)

            # Publish corrected brief and recover directly on the same active attempt via project rebind-attempt.
            corrected_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=3,
                selector="docs/spec.md#Base Contract",
                reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_corrected = _publish_brief(native, roots, corrected_brief)
            rebind_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "rebind-attempt", "subject": attempt_id}},
                "rebind-attempt",
                attempt_id,
            )
            self.assertIn("when present", _str(_obj(rebind_action["semantics"])["practical_result"]))
            rebound = _rebind_attempt(
                native, roots, rebind_action, branch, base_revision, pub_corrected["artifact_ref_id"]
            )
            self.assertEqual("committed", rebound["status"])
            self.assertEqual("active", _obj(rebound["item_status"])["state"])

            # Stale rebind using the old subject_revision remains rejected unchanged.
            stale_rebind = _rebind_attempt(
                native, roots, rebind_action, branch, base_revision, pub_corrected["artifact_ref_id"]
            )
            self.assertEqual("rejected", stale_rebind["status"])
            self.assertEqual("ACTION_NOT_AVAILABLE", stale_rebind["code"])
            self.assertNotIn(mcp_common.ATTEMPT_LEASE_RECOVERY, _str(stale_rebind["continuation"]))

            # Reload saved brief and attempt via public MCP inspection: absent worker authority stays absent.
            inspected = native.call_advertised_tool(
                server.ATTEMPT_INSPECT_TOOL,
                {**roots, "attempt_id": attempt_id, "reconciliation": None},
            )
            self.assertEqual("ok", inspected["status"])
            self.assertEqual("active", _obj(inspected["continuation"])["state"])
            accepted_brief = _obj(inspected["accepted_brief"])
            self.assertEqual(pub_corrected["artifact_ref_id"], accepted_brief["artifact_ref_id"])
            self.assertEqual(pub_corrected["sha256"], accepted_brief["sha256"])

            authority_after_rebind = native.call_advertised_tool(
                server.ATTEMPT_AUTHORITY_TOOL,
                {"request": {**roots, "operation": "status", "attempt_id": attempt_id}},
            )
            self.assertEqual("absent", authority_after_rebind["status"])

            # Fresh reviewed dispatch succeeds and returns a ready launch recipe bound to the corrected brief.
            fresh_dispatch_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "dispatch", "subject": attempt_id}},
                "dispatch",
                attempt_id,
            )
            dispatched = native.call_advertised_tool(
                server.DISPATCH_TOOL,
                {
                    **roots,
                    "dispatch": _reviewed_dispatch_payload(
                        fresh_dispatch_action, project, branch, base_revision, corrected_brief, "corrected-review-1"
                    ),
                },
            )
            self.assertEqual("ready", dispatched["status"])
            self.assertEqual(attempt_id, dispatched["attempt_id"])
            self.assertIn("native_launch", dispatched)
            prompt_reference = _obj(dispatched["prompt_reference"])
            prompt_path = durable.work_root / _str(prompt_reference["selector"])
            self.assertIn(_str(pub_corrected["sha256"]), prompt_path.read_text(encoding="utf-8"))

            self._assert_existing_worker_fencing_sibling(
                native, roots, item_id, attempt_id, branch, base_revision, scope_rev, scope_digest
            )

    def _assert_existing_worker_fencing_sibling(
        self,
        native: NativeTools,
        roots: dict[str, contracts.JsonValue],
        item_id: str,
        attempt_id: str,
        branch: str,
        base_revision: str,
        scope_rev: int,
        scope_digest: str,
    ) -> None:
        acquired = native.call_advertised_tool(
            server.ATTEMPT_AUTHORITY_TOOL,
            {
                "request": {
                    **roots,
                    "operation": "acquire",
                    "attempt_id": attempt_id,
                    "task_id": _WORKER,
                    "host_id": _HOST,
                    "ttl_seconds": 600,
                }
            },
        )
        self.assertEqual("committed", acquired["status"])
        old_lease = _str(acquired["lease_id"])
        self.assertEqual(1, _int(acquired["generation"]))

        later_brief = _cross_boundary_brief(
            item_id=item_id,
            attempt_id=attempt_id,
            branch=branch,
            base_revision=base_revision,
            scope_revision=scope_rev,
            scope_digest=scope_digest,
            artifact_revision=4,
            selector="docs/spec.md#Base Contract",
            reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
        )
        pub_later = _publish_brief(native, roots, later_brief)
        rebind_with_worker = _find_action(
            native,
            {**roots, "role": "project", "action_id": {"kind": "rebind-attempt", "subject": attempt_id}},
            "rebind-attempt",
            attempt_id,
        )
        fenced_rebind = _rebind_attempt(
            native, roots, rebind_with_worker, branch, base_revision, pub_later["artifact_ref_id"]
        )
        self.assertEqual("committed", fenced_rebind["status"])
        fenced_status = native.call_advertised_tool(
            server.ATTEMPT_AUTHORITY_TOOL,
            {"request": {**roots, "operation": "status", "attempt_id": attempt_id}},
        )
        self.assertEqual("present", fenced_status["status"])
        self.assertEqual("revoked", fenced_status["authority_status"])
        self.assertEqual(old_lease, fenced_status["lease_id"])
        self.assertEqual(2, _int(fenced_status["generation"]))

        stale_renew = native.call_advertised_tool(
            server.ATTEMPT_AUTHORITY_TOOL,
            {
                "request": {
                    **roots,
                    "operation": "renew",
                    "attempt_id": attempt_id,
                    "lease_id": old_lease,
                    "generation": 1,
                    "ttl_seconds": 600,
                }
            },
        )
        self.assertEqual("rejected", stale_renew["status"])
        self.assertIn(stale_renew["code"], ("ATTEMPT_LEASE_REQUIRED", "LEASE_FENCED"))

    def test_baseline_block_resume_dispatch_route_remains_supported_for_comparison(self) -> None:
        """Record the observed pre-fix block -> item resume -> fresh reviewed dispatch route as the baseline."""
        temporary, project, durable, branch, base_revision = _init_disposable_board()
        self.addCleanup(temporary.cleanup)
        roots: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(durable.work_root)}
        item_id = "baseline-route"
        attempt_id = f"{item_id}-1"

        with native_tools() as native:
            scope_rev, scope_digest = _create_ready_item(native, roots, item_id)
            prep = native.call_advertised_tool(
                server.PREPARATION_AUTHORITY_TOOL,
                {
                    "request": {
                        **roots,
                        "operation": "start",
                        "item_id": item_id,
                        "task_id": _OWNER,
                        "host_id": _HOST,
                        "ttl_seconds": 600,
                    }
                },
            )
            initial_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=1,
                selector="docs/spec.md#Base Contract",
                reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_initial = _publish_brief(native, roots, initial_brief)
            activate_action = _find_action(
                native,
                {
                    **roots,
                    "role": "preparer",
                    "lease_id": prep["lease_id"],
                    "generation": prep["generation"],
                    "action_id": {"kind": "activate", "subject": item_id},
                },
                "activate",
                item_id,
            )
            native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "preparer",
                        "lease_id": prep["lease_id"],
                        "generation": prep["generation"],
                        "receipt": {
                            "action_id": activate_action["action_id"],
                            "subject_revision": activate_action["subject_revision"],
                        },
                        "payload": {"brief_artifact_ref_id": pub_initial["artifact_ref_id"]},
                    }
                },
            )

            # Baseline workaround: block attempt -> resume item with replacement brief -> reviewed dispatch.
            block_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "block", "subject": attempt_id}},
                "block",
                attempt_id,
            )
            blocked = native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "project",
                        "actor_task_id": _OWNER,
                        "actor_host_id": _HOST,
                        "receipt": {
                            "action_id": block_action["action_id"],
                            "subject_revision": block_action["subject_revision"],
                        },
                        "payload": {
                            "unblocker": {
                                "kind": "outside-condition",
                                "condition": "Replace brief before first worker dispatch.",
                            }
                        },
                    }
                },
            )
            self.assertEqual("committed", blocked["status"])
            self.assertEqual("blocked", _obj(blocked["item_status"])["state"])

            replacement_brief = _cross_boundary_brief(
                item_id=item_id,
                attempt_id=attempt_id,
                branch=branch,
                base_revision=base_revision,
                scope_revision=scope_rev,
                scope_digest=scope_digest,
                artifact_revision=2,
                selector="docs/spec.md#Base Contract",
                reviewed_sha256=hashlib.sha256(_BASE_SECTION.encode("utf-8")).hexdigest(),
            )
            pub_replacement = _publish_brief(native, roots, replacement_brief)
            resume_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "resume", "subject": item_id}},
                "resume",
                item_id,
            )
            resumed = native.call_advertised_tool(
                server.TRANSITION_TOOL,
                {
                    "request": {
                        **roots,
                        "role": "project",
                        "actor_task_id": _OWNER,
                        "actor_host_id": _HOST,
                        "receipt": {
                            "action_id": resume_action["action_id"],
                            "subject_revision": resume_action["subject_revision"],
                        },
                        "payload": {"brief_artifact_ref_id": pub_replacement["artifact_ref_id"]},
                    }
                },
            )
            self.assertEqual("committed", resumed["status"])
            self.assertEqual("active", _obj(resumed["item_status"])["state"])

            dispatch_action = _find_action(
                native,
                {**roots, "role": "project", "action_id": {"kind": "dispatch", "subject": attempt_id}},
                "dispatch",
                attempt_id,
            )
            dispatched = native.call_advertised_tool(
                server.DISPATCH_TOOL,
                {
                    **roots,
                    "dispatch": _reviewed_dispatch_payload(
                        dispatch_action, project, branch, base_revision, replacement_brief, "baseline-review-1"
                    ),
                },
            )
            self.assertEqual("ready", dispatched["status"])

    def test_worker_lease_recovery_stays_scoped_to_worker_rejections(self) -> None:
        worker_continuation = mutation_operations._transition_rejection_continuation(
            decision_models.ActionKind.SUBMIT_REVIEW,
            DecisionFailureCode.ATTEMPT_LEASE_EXPIRED,
            RetryDisposition.REACQUIRE_AUTHORITY,
            decision_models.Role.WORKER,
        )
        self.assertEqual(mcp_common.ATTEMPT_LEASE_RECOVERY, worker_continuation)

        project_continuation = mutation_operations._transition_rejection_continuation(
            decision_models.ActionKind.REBIND_ATTEMPT,
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            RetryDisposition.REACQUIRE_AUTHORITY,
            decision_models.Role.PROJECT,
        )
        self.assertNotIn(mcp_common.ATTEMPT_LEASE_RECOVERY, project_continuation)
        self.assertIn("pinboard_attempt_inspect", project_continuation)

        preparer_continuation = mutation_operations._transition_rejection_continuation(
            decision_models.ActionKind.ACTIVATE,
            DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
            RetryDisposition.REACQUIRE_AUTHORITY,
            decision_models.Role.PREPARER,
        )
        self.assertNotIn(mcp_common.ATTEMPT_LEASE_RECOVERY, preparer_continuation)
        self.assertIn("pinboard_preparation_authority", preparer_continuation)

        failure: DecisionFailure[Literal[DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED]] = DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Authority mismatch.",
            None,
        )
        project_message = mutation_operations._authority_rejection_message(
            failure,
            include_worker_lease_recovery=False,
        )
        worker_message = mutation_operations._authority_rejection_message(
            failure,
            include_worker_lease_recovery=True,
        )
        self.assertNotIn(mcp_common.ATTEMPT_LEASE_RECOVERY, project_message)
        self.assertIn(mcp_common.ATTEMPT_LEASE_RECOVERY, worker_message)


if __name__ == "__main__":
    unittest.main()
