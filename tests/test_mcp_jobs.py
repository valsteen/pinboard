import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp_types import CallToolResult

from pinboard.adapters import candidate_evidence, dispatch_operations
from pinboard.adapters.files import root
from pinboard.adapters.files.brief_sources import select_checkout_brief_source
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    candidate_snapshots,
    dispatch_models,
    project_export,
    stored_state,
    work_brief_models,
    work_brief_views,
    work_briefs,
)
from pinboard.application.brief_source_models import BriefSourceFailure, parse_authority_selector
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import contract_schemas, contracts
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import job_operations as mcp_jobs
from pinboard.mcp import read_operations as mcp_reads
from pinboard.mcp import server as mcp_server
from tests import test_correction_source_review, test_dispatch
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import NativeTools, call_advertised_tool, native_tools
from tests.support import JsonObject
from tests.work_brief_support import (
    CHECKPOINT_ID,
    correction_dispatch_review,
    ready_review,
    set_correction_contract_review,
)


class McpJobsTest(CheckpointPackageSupport):
    def test_launch_recovery_is_delivered_by_jobs_and_inspection(self) -> None:
        project, work, choice = self.dispatch_fixture()
        worker = call_advertised_tool(
            "pinboard_dispatch", {"project_root": str(project), "work_root": str(work), "dispatch": choice}
        )
        fixture = self.checkpoint_fixture()
        reviewer = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        inspection = fixture.call_advertised_tool(
            "pinboard_attempt_inspect",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "reconciliation": None,
            },
        )
        for result in (worker, reviewer, inspection):
            with self.subTest(schema=result["schema"]):
                recovery = msgspec.convert(result["launch_recovery"], type=dispatch_models.NativeInstruction)
                path = Path(recovery.path)
                body = path.read_bytes()
                self.assertEqual((len(body), hashlib.sha256(body).hexdigest()), (recovery.size_bytes, recovery.sha256))
                catalog = json.loads((path.parent.parent / "catalog.json").read_bytes())
                self.assertEqual(["recovery.launch"], catalog["documents"]["recovery-launch"]["owners"])
                self.assertEqual("documents/" + path.name, catalog["documents"]["recovery-launch"]["path"])
        self.assertEqual(worker["launch_recovery"], inspection["launch_recovery"])

    def assert_startup_document(self, launch: JsonObject, role: str, runtime: str) -> None:
        document = msgspec.convert(launch["startup_document"], type=dispatch_models.NativeInstruction)
        path = Path(document.path)
        body = path.read_bytes()
        self.assertEqual(f"{role}-{runtime}.md", path.name)
        self.assertEqual(len(body), document.size_bytes)
        self.assertEqual(hashlib.sha256(body).hexdigest(), document.sha256)
        self.assertLessEqual(len(body), 46080)

    def test_candidate_observation_rejects_invalid_input_and_context(self) -> None:
        with patch.object(mcp_common, "resolve_mcp_roots", side_effect=AssertionError("Must not resolve")):
            invalid = mcp_jobs._observe_candidate(
                {"project_root": "", "work_root": "/work", "attempt_id": "work-a-1"}, mcp_execution.CancellationToken()
            )
            self.assertEqual("CANDIDATE_OBSERVATION_INVALID", mcp_execution.wire_content(invalid.record)["code"])
        fixture = self.checkpoint_fixture()
        for project, attempt, code in (
            (str(fixture.project), "missing", "CANDIDATE_CONTEXT_UNAVAILABLE"),
            ("/nonexistent/pinboard-observation-checkout", "work-a-1", "CANDIDATE_GIT_UNAVAILABLE"),
        ):
            with self.subTest(code=code):
                result = mcp_jobs._observe_candidate(
                    {"project_root": project, "work_root": str(fixture.work), "attempt_id": attempt},
                    mcp_execution.CancellationToken(),
                )
                self.assertEqual(code, mcp_execution.wire_content(result.record)["code"])
                self.assertEqual([], mcp_execution.wire_content(result.record)["changed_surfaces"])
        for override in ({"operation": "commit"}, {"lease_id": "borrowed"}, {"attempt_id": "../other"}):
            with self.subTest(override=override), self.assertRaises(msgspec.ValidationError):
                msgspec.convert(
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "attempt_id": "work-a-1"}
                    | override,
                    type=contracts.CandidateObserveRequest,
                    strict=True,
                )

    def test_native_candidate_observation_reports_omissions_without_effects_and_submits_exact_state(self) -> None:  # noqa: PLR0915 - one negotiated observation and persisted submission journey
        fixture = self.checkpoint_fixture()
        returned = self.transition_result(
            fixture, self.project_action(fixture, "return-for-correction:work-a-1"), {"reason": "New candidate."}
        )
        self.assertEqual("committed", returned["status"])
        (fixture.project / "GREETING.md").write_text("Hello\n", encoding="utf-8")
        (fixture.project / "unrelated-note.md").write_text("Private note\n", encoding="utf-8")
        (fixture.project / ".git" / "info" / "exclude").write_text("/.pinboard/\nignored\n", encoding="utf-8")
        (fixture.project / "ignored").write_text("Ignored\n", encoding="utf-8")
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work), "attempt_id": "work-a-1"}
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=8, line_limit=256),
        )

        def observe() -> dict[str, contracts.JsonValue]:
            result = asyncio.run(server.call_tool("pinboard_candidate_observe", roots))
            assert isinstance(result, CallToolResult)
            assert isinstance(result.structured_content, dict)
            return result.structured_content

        async def negotiated_observe() -> dict[str, contracts.JsonValue]:
            parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"])
            async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                await session.initialize()
                tools = await session.list_tools()
                self.assertIn("pinboard_candidate_observe", {tool.name for tool in tools.tools})
                result = await session.call_tool("pinboard_candidate_observe", roots)
                assert isinstance(result.structured_content, dict)
                return result.structured_content

        before = fixture.store.validated_snapshot()
        index_before = (fixture.project / ".git" / "index").read_bytes()
        os.utime(fixture.project / "tracked.txt", ns=(1_500_000_000_000_000_000, 1_500_000_000_000_000_000))
        artifacts_before = tuple(sorted((fixture.work / "artifacts").rglob("*")))
        accepted_bytes_before = tuple(
            (reference.selector, (fixture.work / reference.selector).read_bytes())
            for reference in before.artifact_references
        )
        source_bytes_before = tuple(
            (name, (fixture.project / name).read_bytes())
            for name in ("GREETING.md", "unrelated-note.md", "tracked.txt")
        )
        first = asyncio.run(negotiated_observe())
        self.assertEqual("observed", first["status"], first)
        self.assertEqual(["GREETING.md", "unrelated-note.md"], first["omitted_untracked_paths"])
        self.assertEqual({"kind": "submittable"}, first["submission"])
        self.assertEqual(root.read_working_tree_candidate(fixture.project).identity, first["candidate"])
        self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertEqual(index_before, (fixture.project / ".git" / "index").read_bytes())
        self.assertEqual(artifacts_before, tuple(sorted((fixture.work / "artifacts").rglob("*"))))
        for selector, contents in accepted_bytes_before:
            self.assertEqual(contents, (fixture.work / selector).read_bytes())
        for name, contents in source_bytes_before:
            self.assertEqual(contents, (fixture.project / name).read_bytes())
        subprocess.run(["git", "add", "--intent-to-add", "--", "GREETING.md"], cwd=fixture.project, check=True)
        prepared = observe()
        self.assertNotEqual(first["candidate"], prepared["candidate"])
        self.assertEqual(["unrelated-note.md"], prepared["omitted_untracked_paths"])
        self.assertIn(b"GREETING.md", root.read_working_tree_candidate(fixture.project).diff)
        lease = self.native_attempt_acquire(fixture, "native-observer-worker")
        selected = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        before_stale_submission = fixture.store.validated_snapshot()
        artifacts_before_rejection = tuple(sorted((fixture.work / "artifacts").rglob("*")))
        (fixture.project / "GREETING.md").write_text("Changed after observation\n", encoding="utf-8")
        stale = self.transition_result(fixture, selected, {"candidate": prepared["candidate"]})
        self.assertEqual("rejected", stale["status"], stale)
        current = observe()["candidate"]
        self.assertEqual(
            [{"field": "candidate_revision", "expected": current, "observed": prepared["candidate"]}],
            stale["mismatches"],
        )
        self.assertEqual("correct-input", stale["retry"])
        self.assertEqual("unchanged", stale["effect"])
        self.assertEqual([], stale["changed_surfaces"])
        self.assertEqual(before_stale_submission, fixture.store.validated_snapshot())
        truncated = str(prepared["candidate"])[:-1]
        rejected = self.transition_result(fixture, selected, {"candidate": truncated})
        self.assertEqual(
            [{"field": "candidate_revision", "expected": current, "observed": truncated}], rejected["mismatches"]
        )
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertEqual(before_stale_submission, fixture.store.validated_snapshot())
        self.assertEqual(artifacts_before_rejection, tuple(sorted((fixture.work / "artifacts").rglob("*"))))
        (fixture.project / "GREETING.md").write_text("Hello\n", encoding="utf-8")
        selected = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        self.assertEqual(
            "committed", self.transition_result(fixture, selected, {"candidate": prepared["candidate"]})["status"]
        )
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        context = fresh.read_candidate_snapshot_context(AttemptId("work-a-1"))
        assert context is not None
        snapshot = candidate_snapshots.decode_candidate_snapshot(
            (fixture.work / context.reference.selector).read_bytes()
        )
        self.assertEqual(prepared["candidate"], snapshot.candidate)
        self.assertEqual(prepared["preimage_revision"], snapshot.preimage_revision)
        self.assertIn(b"GREETING.md", snapshot.diff)
        self.assertNotIn(b"unrelated-note.md", snapshot.diff)
        subprocess.run(["git", "switch", "-c", "wrong-branch"], cwd=fixture.project, check=True, capture_output=True)
        rejected = observe()
        self.assertEqual("CANDIDATE_BRANCH_MISMATCH", rejected["code"])
        self.assertFalse(rejected["state_changed"])
        self.assertEqual("unchanged", rejected["effect"])

    def test_dispatch_and_review_are_installed_strict_tools(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=8, line_limit=256),
        )
        try:
            tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
            self.assertTrue(tools)
            for name in (
                "pinboard_dispatch",
                "pinboard_review_job",
                "pinboard_candidate_restore",
                "pinboard_candidate_observe",
                "pinboard_pr_review",
            ):
                self.assertIn(name, tuple(tools))
                self.assertIsNotNone(tools[name].output_schema)
                self.assertEqual(tools[name].input_schema["additionalProperties"], False)
            dispatch = tools["pinboard_dispatch"]
            canonical = contract_schemas.schema_for(contracts.DispatchRequest)
            properties = canonical["properties"]
            assert isinstance(properties, dict)
            choice = properties["dispatch"]
            assert isinstance(choice, dict)
            discriminator = choice["discriminator"]
            assert isinstance(discriminator, dict)
            mapping = discriminator["mapping"]
            assert isinstance(mapping, dict)
            self.assertEqual(
                set(mapping),
                {
                    leaf["properties"]["kind"]["enum"][0]
                    for leaf in dispatch.input_schema["properties"]["dispatch"]["anyOf"]
                },
            )
            self.assertNotIn("$defs", dispatch.input_schema)
            assert dispatch.description is not None
            self.assertIn("reuse-correction", dispatch.description)
            self.assertIn("pinboard-dispatch-correction-source-review/v1", json.dumps(dispatch.input_schema))
            assert dispatch.output_schema is not None
            self.assertIn("TracePreflightResult", dispatch.output_schema["$defs"])
            for tool_name in ("pinboard_dispatch", "pinboard_review_job"):
                output_schema = tools[tool_name].output_schema
                assert output_schema is not None
                claude_args = output_schema["$defs"]["ClaudeLaunchArguments"]
                self.assertEqual({"description", "prompt"}, set(claude_args["properties"]))
                self.assertEqual(["description", "prompt"], claude_args["required"])
                self.assertEqual(False, claude_args["additionalProperties"])
            for name in (mcp_server.PREPARATION_AUTHORITY_TOOL, mcp_server.ATTEMPT_AUTHORITY_TOOL):
                with self.subTest(name=name):
                    annotations = tools[name].annotations
                    self.assertIsNotNone(annotations)
                    assert annotations is not None
                    self.assertFalse(annotations.read_only_hint)
                    self.assertFalse(annotations.destructive_hint)
                    self.assertFalse(annotations.idempotent_hint)
                    self.assertFalse(annotations.open_world_hint)
        finally:
            executor.shutdown()

    def test_native_restore_executes_inspected_snapshot_and_preserves_board_on_real_git(self) -> None:  # noqa: PLR0915 - complete native persisted-snapshot journey
        for form in ("working-tree", "current-head"):
            with self.subTest(form=form):
                fixture = self.checkpoint_fixture(
                    candidate_form="current-head" if form == "current-head" else "working-tree"
                )
                first_inspection = mcp_reads._read_attempt_inspection(
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "reconciliation": None,
                    },
                    mcp_execution.CancellationToken(),
                )
                previously_inspected_candidate = str(
                    self.json_object(mcp_execution.wire_content(first_inspection.record)["candidate_recovery"])[
                        "candidate"
                    ]
                )
                payload = fixture.work / "real-submission.json"
                payload.write_text('{"reason":"Exercise fresh actual submission."}', encoding="utf-8")
                self.transition_json(fixture, self.project_action(fixture, "return-for-correction:work-a-1"), payload)
                (fixture.project / "tracked.txt").write_text("fresh candidate\n", encoding="utf-8")
                candidate = (
                    self.commit_all(fixture.project, "fresh candidate")
                    if form == "current-head"
                    else root.read_working_tree_candidate(fixture.project).identity
                )
                lease = self.native_attempt_acquire(fixture, "native-restore")
                selected = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
                payload.write_text(json.dumps({"candidate": candidate}), encoding="utf-8")
                self.transition_json(fixture, selected, payload)
                inspected = mcp_reads._read_attempt_inspection(
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "reconciliation": None,
                    },
                    mcp_execution.CancellationToken(),
                )
                recovery = self.json_object(mcp_execution.wire_content(inspected.record)["candidate_recovery"])
                invocation = self.json_object(recovery["restore"])
                arguments = self.json_object(invocation["arguments"])
                self.assertIsNone(arguments["project_root"])
                before = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
                evidence = candidate_evidence.read_candidate_evidence(
                    fixture.work, SQLiteWorkStore(fixture.work / "state.sqlite3"), AttemptId("work-a-1"), candidate
                )
                self.assertNotIsInstance(evidence, DecisionFailure)
                assert not isinstance(evidence, DecisionFailure)
                target_directory = tempfile.TemporaryDirectory()
                self.addCleanup(target_directory.cleanup)
                target = Path(target_directory.name).resolve() / "checkout"
                clone = Path(target_directory.name).resolve() / "repository" if form == "current-head" else target
                subprocess.run(
                    ["git", "clone", "-q", str(fixture.project), str(clone)], check=True, capture_output=True
                )
                if form == "current-head":
                    subprocess.run(["git", "switch", "--detach"], cwd=clone, check=True, capture_output=True)
                    subprocess.run(
                        ["git", "worktree", "add", "-q", str(target), fixture.brief.branch],
                        cwd=clone,
                        check=True,
                        capture_output=True,
                    )
                    subprocess.run(
                        ["git", "switch", "-C", fixture.brief.branch, evidence.snapshot.preimage_revision],
                        cwd=target,
                        check=True,
                        capture_output=True,
                    )
                self.run_json_cli("--project-root", str(target), "init")
                other_store = SQLiteWorkStore(clone / ".pinboard" / "state.sqlite3")
                other_before = other_store.validated_snapshot()
                arguments["project_root"] = str(target)

                async def scenario(
                    fixture: CheckpointFixture,
                    invocation: dict[str, contracts.JsonValue],
                    arguments: dict[str, contracts.JsonValue],
                    before: stored_state.StoredWorkState,
                    previously_inspected_candidate: str,
                ) -> None:
                    parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"))
                    async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                        await session.initialize()
                        stale = await session.call_tool(
                            str(invocation["tool"]), arguments | {"candidate": previously_inspected_candidate}
                        )
                        self.assertFalse(stale.is_error, stale.content)
                        assert isinstance(stale.structured_content, dict)
                        self.assertFalse(stale.structured_content["state_changed"])
                        for changed in (True, False):
                            result = await session.call_tool(str(invocation["tool"]), arguments)
                            self.assertFalse(result.is_error, result.content)
                            assert isinstance(result.structured_content, dict)
                            self.assertEqual("restored", result.structured_content["status"])
                            self.assertEqual(changed, result.structured_content["state_changed"])
                            self.assertEqual(
                                ["source-checkout"] if changed else [], result.structured_content["changed_surfaces"]
                            )
                    self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

                asyncio.run(scenario(fixture, invocation, arguments, before, previously_inspected_candidate))
                self.assertEqual(other_before, other_store.validated_snapshot())
                self.assertEqual("fresh candidate\n", (target / "tracked.txt").read_text())
                if form == "working-tree":
                    self.assertIn(
                        "M  tracked.txt",
                        subprocess.run(
                            ["git", "status", "--short"], cwd=target, check=True, capture_output=True, text=True
                        ).stdout,
                    )
                else:
                    self.assertEqual(candidate, root.observe_checkout_identity(target)[1])

    def test_restore_strict_ingress_terminal_effects_and_entered_cancellation(self) -> None:
        for invalid in (
            {"project_root": "", "work_root": "/board", "attempt_id": "a", "candidate": "c"},
            {"project_root": "/repo", "work_root": "/board", "attempt_id": "../a", "candidate": "c"},
            {"project_root": "/repo", "work_root": "/board", "attempt_id": "a", "candidate": ""},
        ):
            with self.subTest(invalid=invalid), patch.object(mcp_common, "resolve_mcp_roots") as roots:
                outcome = mcp_jobs._candidate_restore(invalid, mcp_execution.CancellationToken())
                self.assertEqual("CANDIDATE_RESTORE_INVALID", mcp_execution.wire_content(outcome.record)["code"])
                roots.assert_not_called()
        fixture = self.checkpoint_fixture()
        entered, release = threading.Event(), threading.Event()

        def mutation(*_args: object, **_kwargs: object) -> root.CandidateRestoreVerificationFailure:
            entered.set()
            if not release.wait(2):
                raise AssertionError("Restore was not released")
            return root.CandidateRestoreVerificationFailure(
                root.RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "changed"
            )

        async def scenario() -> None:
            executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
            try:
                execution = executor.submit(
                    lambda token: mcp_jobs._candidate_restore(
                        {
                            "project_root": str(fixture.project),
                            "work_root": str(fixture.work),
                            "attempt_id": "work-a-1",
                            "candidate": fixture.candidate_revision,
                        },
                        token,
                    )
                )
                assert not isinstance(execution, mcp_execution.ExecutorSaturated)
                waiting = asyncio.Event()

                async def result_after_entry() -> mcp_execution.TypedOperationResult[contracts.CandidateRestoreResult]:
                    waiting.set()
                    return await execution.result()

                waiter = asyncio.create_task(result_after_entry())
                await waiting.wait()
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                waiter.cancel()
                await asyncio.sleep(0)
                release.set()
                outcome = await waiter
                self.assertEqual("failed-after-mutation", mcp_execution.wire_content(outcome.record)["status"])
                self.assertEqual(["source-checkout"], mcp_execution.wire_content(outcome.record)["changed_surfaces"])
                self.assertEqual("do-not-retry", mcp_execution.wire_content(outcome.record)["retry"])
            finally:
                release.set()
                executor.shutdown()

        with patch.object(candidate_evidence.root, "restore_working_tree_candidate", side_effect=mutation):
            asyncio.run(scenario())

    def test_restore_cancellation_before_entry_and_exact_effect_correlation(self) -> None:
        fixture = self.checkpoint_fixture()
        for checkpoint in ("before-roots", "after-store"):
            token = mcp_execution.CancellationToken()
            if checkpoint == "before-roots":
                token.cancel()

            def store_then_cancel(_roots: object) -> SQLiteWorkStore:
                token.cancel()  # noqa: B023 - invoked synchronously within this subtest
                return SQLiteWorkStore(fixture.work / "state.sqlite3")

            with (
                self.subTest(checkpoint=checkpoint),
                patch.object(mcp_common, "compose_store", side_effect=store_then_cancel),
                patch.object(candidate_evidence, "restore_candidate") as restore,
                self.assertRaises(mcp_execution.OperationCancelled),
            ):
                mcp_jobs._candidate_restore(
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "attempt_id": "work-a-1",
                        "candidate": fixture.candidate_revision,
                    },
                    token,
                )
            restore.assert_not_called()
        valid = msgspec.to_builtins(
            contracts.CandidateRestoreUnchanged(
                "pinboard-mcp-candidate-restore-result/v1",
                "restored",
                "work-a-1",
                fixture.candidate_revision,
                str(fixture.project),
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            )
        )
        for change in (
            {"state_changed": True},
            {"effect": "committed"},
            {"retry": "do-not-retry"},
            {"changed_surfaces": ["source-checkout"]},
        ):
            with self.subTest(change=change), self.assertRaises(msgspec.ValidationError):
                msgspec.convert(valid | change, type=contracts.CandidateRestoreUnchanged, strict=True)

    def dispatch_fixture(self) -> tuple[Path, Path, dict[str, contracts.JsonValue]]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name).resolve()
        fixture = test_dispatch.DispatchTest()
        _, roots, _, brief, action, environment = fixture.initialized(project)
        fixture.run_git(project, "init", "-q")
        choice = msgspec.to_builtins(
            {
                "kind": "reviewed",
                "receipt": {
                    "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                    "subject_revision": action().capability.subject_revision,
                },
                "checkpoint_id": CHECKPOINT_ID,
                "environment": environment,
                "prompt": None,
                "brief_review": msgspec.json.decode(ready_review(brief)),
                "review_id": "ready-review",
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(choice, dict)
        return project, roots.work_root, choice

    def test_public_brief_status_supplies_review_bindings_for_ready_and_negative_consumers(self) -> None:  # noqa: PLR0915 - one public review-to-dispatch journey
        project, work, choice = self.dispatch_fixture()
        roots: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(work)}
        store = SQLiteWorkStore(work / "state.sqlite3")
        with native_tools() as native:
            inspected = native.call_advertised_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL, roots | {"attempt_id": "work-a-1", "reconciliation": None}
            )
            reference = self.json_object(inspected["accepted_brief"])
            request = roots | {"operation": "status", "brief_artifact_ref_id": reference["artifact_ref_id"]}
            before = store.validated_snapshot()
            status = native.call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
            self.assertEqual("pinboard-mcp-brief-review-result/v2", status["schema"])
            self.assertEqual("no-needs-correction-evidence", status["status"])
            self.assertNotIn("brief", status)
            self.assertNotIn("current_definition", status)
            self.assertNotIn("design_note", status)
            accepted_ref = self.json_object(status["accepted_brief"])
            brief_path = work / str(accepted_ref["selector"])
            brief = self.json_object(json.loads(brief_path.read_text(encoding="utf-8")))
            checkpoint = self.json_object(brief["checkpoint"])
            self.assertEqual(brief["item_id"], status["item_id"])
            accepted_scope = self.json_object(brief["accepted_scope"])
            self.assertEqual(accepted_scope["revision"], status["definition_revision"])
            self.assertEqual(accepted_scope["digest"], status["definition_digest"])
            bindings = {
                field: status[field]
                for field in ("accepted_brief_sha256", "checkpoint_sha256", "reviewed_authority_set_sha256")
            }
            self.assertEqual(reference["sha256"], bindings["accepted_brief_sha256"])
            for field, value in (
                ("checkpoint_sha256", checkpoint),
                ("reviewed_authority_set_sha256", checkpoint["reviewed_authorities"]),
            ):
                canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
                self.assertEqual(sha256(canonical).hexdigest(), bindings[field])
            self.assertEqual(before, store.validated_snapshot())
            self.assertEqual(
                (False, "unchanged", []), (status["state_changed"], status["effect"], status["changed_surfaces"])
            )
            ready: dict[str, contracts.JsonValue] = {
                "schema": "pinboard-work-brief-review/v3",
                "attempt_id": brief["attempt_id"],
                "checkpoint_id": checkpoint["checkpoint_id"],
                **bindings,
                "reviewer_task_id": "public-contract-reviewer",
                "status": "complete",
                "verdict": "ready",
                "coverage": [
                    {key: self.json_object(row)[key] for key in ("authority_id", "family", "owner")}
                    | {"verdict": "covered", "counterexample_result": "Selected counterexample rejected."}
                    for row in self.json_array(checkpoint["coverage"])
                ],
            }
            # Review conclusions are independently supplied; only subject bindings come from status.
            negative: dict[str, contracts.JsonValue] = {
                key: value for key, value in ready.items() if key != "coverage"
            } | {
                "schema": "pinboard-work-brief-review-needs-correction/v1",
                "artifact_revision": 1,
                "verdict": "needs-correction",
                "findings": [
                    {
                        "finding_id": "missing-owner",
                        "summary": "Owner is missing.",
                        "detail": "A selected effect has no owner.",
                        "correction": "Name the effect owner.",
                    }
                ],
            }
            for field, value in (
                ("accepted_brief_sha256", "f" * 64),
                ("checkpoint_sha256", "f" * 64),
                ("reviewed_authority_set_sha256", "f" * 64),
                ("reviewer_task_id", brief["owner_task_id"]),
            ):
                with self.subTest(field=field):
                    rejected = native.call_advertised_tool(
                        mcp_server.DISPATCH_TOOL,
                        roots | {"dispatch": choice | {"brief_review": ready | {field: value}}},
                    )
                    self.assertEqual(
                        "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT"
                        if field == "reviewer_task_id"
                        else "DISPATCH_BRIEF_REVIEW_STALE",
                        rejected["code"],
                        rejected,
                    )
                    rejected = native.call_advertised_tool(
                        mcp_server.BRIEF_REVIEW_TOOL,
                        {"request": request | {"operation": "publish", "review": negative | {field: value}}},
                    )
                    self.assertEqual(
                        "WORK_BRIEF_REVIEW_NOT_INDEPENDENT"
                        if field == "reviewer_task_id"
                        else "WORK_BRIEF_REVIEW_STALE",
                        rejected["code"],
                        rejected,
                    )
                    self.assertEqual(before, store.validated_snapshot())
            published = native.call_advertised_tool(
                mcp_server.BRIEF_REVIEW_TOOL, {"request": request | {"operation": "publish", "review": negative}}
            )
            self.assertEqual("committed", published["status"], published)
            status = native.call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
            self.assertEqual("needs-correction", status["status"])
            self.assertNotIn("design_note", status)
            self.assertEqual(bindings, {key: status[key] for key in bindings})
            self.assertEqual(negative, status["review"])
            dispatched = native.call_advertised_tool(
                mcp_server.DISPATCH_TOOL, roots | {"dispatch": choice | {"brief_review": ready}}
            )
            self.assertEqual("ready", dispatched["status"], dispatched)
            before = store.validated_snapshot()
            for selected in (reference, self.json_object(published["reference"])):
                path = work / str(selected["selector"])
                accepted_bytes = path.read_bytes()
                for damaged in (b"corrupt", None):
                    self.assertEqual(accepted_bytes, path.read_bytes())
                    try:
                        if damaged is None:
                            path.unlink()
                        else:
                            path.write_bytes(damaged)
                        rejected = native.call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
                        self.assertEqual("ARTIFACT_BYTES_INVALID", rejected["code"], rejected)
                        self.assertEqual(
                            (False, "unchanged", "do-not-retry", []),
                            (
                                rejected["state_changed"],
                                rejected["effect"],
                                rejected["retry"],
                                rejected["changed_surfaces"],
                            ),
                        )
                        self.assertIn(str(path), str(rejected["message"]))
                        self.assertNotIn("checkpoint_sha256", rejected)
                    finally:
                        path.write_bytes(accepted_bytes)
                    self.assertEqual(accepted_bytes, path.read_bytes())
                    self.assertEqual(before, store.validated_snapshot())

    def test_brief_status_separates_trace_preflight_and_capture_from_callback_effects(self) -> None:
        project, work, _ = self.dispatch_fixture()
        request: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(work),
            "operation": "status",
            "brief_artifact_ref_id": 1,
        }
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
            capture=mcp_execution.AutomaticCapture(mcp_common.select_capture_item),
        )
        native = NativeTools(server)
        self.addCleanup(native.close)
        with (project / ".git" / "info" / "exclude").open("a") as exclusions:
            exclusions.write("\n/.pinboard/\n")
        settings = work / "contributor-traces.config"
        settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\nmode = invalid\n')
        store = SQLiteWorkStore(work / "state.sqlite3")
        before = store.validated_snapshot()
        with patch.object(work_briefs, "read_brief_review_status", side_effect=AssertionError("callback ran")):
            rejected = native.call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
        self.assertEqual("TRACE_PREFLIGHT_FAILED", rejected["code"])
        self.assertFalse(rejected["target_ran"])
        self.assertEqual(before, store.validated_snapshot())
        settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\nmode = on\n')
        status = native.call_advertised_tool(mcp_server.BRIEF_REVIEW_TOOL, {"request": request})
        self.assertEqual("no-needs-correction-evidence", status["status"], status)
        self.assertEqual(
            (False, "unchanged", []), (status["state_changed"], status["effect"], status["changed_surfaces"])
        )
        self.assertTrue(tuple((work / "invocation-traces").glob("*.json")))
        self.assertEqual(before, store.validated_snapshot())

    def test_dispatch_rejects_sibling_options_before_roots_or_store(self) -> None:
        project, work, choice = self.dispatch_fixture()
        invalid_changes: tuple[dict[str, contracts.JsonValue], ...] = (
            {"actor_task_id": "coordinator"},
            {"actor_host_id": "local"},
            {"correction_history_id": 1},
            {"environment": {"schema": "unknown"}},
            {"receipt": {"action_id": {"kind": "submit", "subject": "work-a-1"}, "subject_revision": 1}},
            {"checkpoint_id": "checkpoint\n"},
            {"kind": "unsupported"},
        )
        for change in invalid_changes:
            invalid = choice | change
            with self.subTest(invalid=invalid), patch.object(mcp_common, "resolve_mcp_roots") as roots:
                outcome = mcp_jobs._dispatch_job(
                    {"project_root": str(project), "work_root": str(work), "dispatch": invalid},
                    mcp_execution.CancellationToken(),
                )
                self.assertEqual("DISPATCH_INVALID", mcp_execution.wire_content(outcome.record)["code"])
                self.assertFalse(mcp_execution.wire_content(outcome.record)["state_changed"])
                roots.assert_not_called()

    def test_dispatch_publication_reloads_and_repetition_is_unchanged(self) -> None:
        project, work, choice = self.dispatch_fixture()
        before = SQLiteWorkStore(work / "state.sqlite3").validated_snapshot()
        first = mcp_jobs._dispatch_job(
            {"project_root": str(project), "work_root": str(work), "dispatch": choice},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "ready", mcp_execution.wire_content(first.record)["status"], mcp_execution.wire_content(first.record)
        )
        self.assertEqual("committed", mcp_execution.wire_content(first.record)["effect"])
        ready = first.record
        self.assertIsInstance(ready, contracts.DispatchReady)
        assert isinstance(ready, contracts.DispatchReady)
        ready_content = mcp_execution.wire_content(ready)
        changes: tuple[dict[str, contracts.JsonValue], ...] = (
            {"state_changed": False},
            {"effect": "unchanged"},
            {"retry": "safe-to-repeat"},
            {"changed_surfaces": []},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(msgspec.ValidationError):
                msgspec.convert(ready_content | change, type=contracts.DispatchReady, strict=True)
        after = SQLiteWorkStore(work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
        self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
        self.assertEqual(before.authority, after.authority)
        reference = mcp_execution.wire_content(first.record)["prompt_reference"]
        assert isinstance(reference, dict)
        self.assertTrue(
            any(
                int(value.artifact_ref_id) == reference["accepted_artifact_reference_id"]
                for value in after.artifact_references
            )
        )
        # Publication changes the project revision, not this operation's subject receipt.
        ordinary = {key: value for key, value in choice.items() if key not in {"brief_review", "review_id"}}
        ordinary["kind"] = "ordinary"
        second = mcp_jobs._dispatch_job(
            {"project_root": str(project), "work_root": str(work), "dispatch": ordinary},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("unchanged", mcp_execution.wire_content(second.record)["effect"])
        self.assertEqual(
            reference["sha256"],
            self.json_object(mcp_execution.wire_content(second.record)["prompt_reference"])["sha256"],
        )

    def test_current_native_worker_launch_inputs_decode_exact_wrapped_leaves(self) -> None:
        project, work, choice = self.dispatch_fixture()
        outcome = mcp_jobs._dispatch_job(
            {"project_root": str(project), "work_root": str(work), "dispatch": choice},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("ready", mcp_execution.wire_content(outcome.record)["status"])
        launch = self.json_object(mcp_execution.wire_content(outcome.record)["native_launch"])
        self.assertEqual("pinboard-native-agent-launch/v3", launch["schema"])
        self.assert_startup_document(launch, "worker", "codex")
        self.assertEqual("codex", launch["runtime"])
        self.assertEqual("spawn_agent", launch["tool"])
        self.assertFalse(launch["background"])
        arguments = self.json_object(launch["arguments"])
        self.assertEqual({"task_name", "message", "fork_turns"}, set(arguments))
        self.assertEqual("none", arguments["fork_turns"])
        self.assertNotIn("isolation", arguments)
        message = arguments["message"]
        assert isinstance(message, str)
        reference = self.json_object(mcp_execution.wire_content(outcome.record)["prompt_reference"])
        published_prompt = (work / str(reference["selector"])).read_text(encoding="utf-8")
        self.assertNotIn("BEGIN ACCEPTED PINBOARD TASK", message)
        self.assertNotIn(published_prompt, message)
        self.assertIn(str(work / str(reference["selector"])), message)
        self.assertIn(str(reference["sha256"]), message)
        matched = re.search(
            r"call `pinboard_attempt_authority` with (.*?), then `pinboard_actions` with (.*?)\. ", message
        )
        assert matched is not None
        acquisition = json.loads(matched[1])
        acquisition["request"]["task_id"] = "native-worker"
        decoded = msgspec.convert(acquisition, type=contracts.AttemptAuthorityEnvelope, strict=True).request
        self.assertIsInstance(decoded, contracts.AttemptAuthorityAcquireRequest)
        self.assertEqual(str(project), decoded.project_root)
        self.assertEqual(str(work), decoded.work_root)
        continuation = json.loads(matched[2])
        continuation["request"]["lease_id"] = "returned-lease"
        continuation["request"]["generation"] = 1
        selected = msgspec.convert(continuation, type=contracts.ActionsEnvelope, strict=True).request
        self.assertIsInstance(selected, contracts.WorkerActionsRequest)
        self.assertEqual(str(project), selected.project_root)
        self.assertEqual(str(work), selected.work_root)

    def test_claude_worker_launch_is_complete_and_cannot_request_another_checkout(self) -> None:
        for background in (False, True):
            with self.subTest(background=background):
                project, work, choice = self.dispatch_fixture()
                environment = self.json_object(choice["environment"])
                choice["environment"] = environment | {"runtime": "claude-code", "background": background}
                outcome = mcp_jobs._dispatch_job(
                    {"project_root": str(project), "work_root": str(work), "dispatch": choice},
                    mcp_execution.CancellationToken(),
                )
                self.assertEqual("ready", mcp_execution.wire_content(outcome.record)["status"])
                launch = self.json_object(mcp_execution.wire_content(outcome.record)["native_launch"])
                self.assertEqual("pinboard-native-agent-launch/v3", launch["schema"])
                self.assert_startup_document(launch, "worker", "claude-code")
                self.assertEqual("claude-code", launch["runtime"])
                self.assertEqual("Agent", launch["tool"])
                self.assertEqual(background, launch["background"])
                arguments = self.json_object(launch["arguments"])
                self.assertEqual({"description", "prompt"}, set(arguments))
                self.assertNotIn("run_in_background", arguments)
                self.assertNotIn("isolation", arguments)
                prompt = arguments["prompt"]
                assert isinstance(prompt, str)
                reference = self.json_object(mcp_execution.wire_content(outcome.record)["prompt_reference"])
                published_prompt = (work / str(reference["selector"])).read_text(encoding="utf-8")
                self.assertNotIn("BEGIN ACCEPTED PINBOARD TASK", prompt)
                self.assertNotIn(published_prompt, prompt)
                self.assertIn(str(work / str(reference["selector"])), prompt)
                self.assertIn(str(reference["sha256"]), prompt)

    def test_antigravity_worker_launch_is_complete_fresh_context_and_cannot_request_another_checkout(self) -> None:
        for background in (False, True):
            with self.subTest(background=background):
                project, work, choice = self.dispatch_fixture()
                environment = self.json_object(choice["environment"])
                choice["environment"] = environment | {"runtime": "antigravity", "background": background}
                outcome = mcp_jobs._dispatch_job(
                    {"project_root": str(project), "work_root": str(work), "dispatch": choice},
                    mcp_execution.CancellationToken(),
                )
                self.assertEqual(
                    "ready",
                    mcp_execution.wire_content(outcome.record)["status"],
                    mcp_execution.wire_content(outcome.record),
                )
                launch = self.json_object(mcp_execution.wire_content(outcome.record)["native_launch"])
                self.assertEqual("pinboard-native-agent-launch/v3", launch["schema"])
                self.assert_startup_document(launch, "worker", "antigravity")
                self.assertEqual("antigravity", launch["runtime"])
                self.assertEqual("invoke_subagent", launch["tool"])
                self.assertEqual(background, launch["background"])
                arguments = self.json_object(launch["arguments"])
                self.assertEqual({"TypeName", "Role", "Prompt"}, set(arguments))
                self.assertEqual("self", arguments["TypeName"])
                prompt = arguments["Prompt"]
                assert isinstance(prompt, str)
                reference = self.json_object(mcp_execution.wire_content(outcome.record)["prompt_reference"])
                published_prompt = (work / str(reference["selector"])).read_text(encoding="utf-8")
                self.assertNotIn(published_prompt, prompt)
                self.assertIn(str(work / str(reference["selector"])), prompt)
                self.assertIn(str(reference["sha256"]), prompt)

    def test_antigravity_review_job_launches_fresh_self_subagent_with_shared_message(self) -> None:
        fixture, _package_id, _correction_id = self.review_job_fixture()
        outcome = mcp_jobs._review_job(
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "kind": "initial",
                    "attempt_id": "work-a-1",
                    "candidate_revision": "b" * 40,
                    "runtime": "antigravity",
                    "background": True,
                },
            },
            mcp_execution.CancellationToken(),
        )
        assert isinstance(outcome, mcp_execution.TypedOperationResult)
        ready = outcome.record
        assert isinstance(ready, contracts.ReviewJobReady)
        starter = ready.record_ready.arguments.review
        self.assertEqual(
            (
                ready.attempt_id,
                ready.candidate_revision,
                ready.candidate_recovery.sha256,
                ready.brief_sha256,
                ready.result_sha256,
                ready.prompt_reference.sha256,
            ),
            (
                starter.attempt_id,
                starter.candidate_revision,
                starter.candidate_snapshot_sha256,
                starter.accepted_brief_sha256,
                starter.result_sha256,
                starter.reviewer_prompt_sha256,
            ),
        )
        self.assertEqual(
            "ready", mcp_execution.wire_content(outcome.record)["status"], mcp_execution.wire_content(outcome.record)
        )
        launch = self.json_object(mcp_execution.wire_content(outcome.record)["native_launch"])
        self.assertEqual(
            ("antigravity", "invoke_subagent", True), (launch["runtime"], launch["tool"], launch["background"])
        )
        arguments = self.json_object(launch["arguments"])
        self.assertEqual({"TypeName", "Role", "Prompt"}, set(arguments))
        self.assertEqual("self", arguments["TypeName"])
        prompt = arguments["Prompt"]
        assert isinstance(prompt, str)
        reference = self.json_object(mcp_execution.wire_content(outcome.record)["prompt_reference"])
        self.assertIn(str(fixture.work / str(reference["selector"])), prompt)
        self.assertIn(str(reference["sha256"]), prompt)

    def test_review_jobs_select_four_rounds_and_keep_mutable_review_digest_separate(self) -> None:
        fixture, package_id, correction_id = self.review_job_fixture()
        before = fixture.store.validated_snapshot()
        native = self.enterContext(native_tools())
        inspected = native.call_advertised_tool(
            "pinboard_attempt_inspect",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        starters = self.json_object(inspected["review_launch"])
        rounds: tuple[tuple[str, dict[str, contracts.JsonValue]], ...] = (
            ("initial", {}),
            ("package-initial", {"checkpoint_history_id": package_id}),
            ("correction", {"correction_history_id": correction_id}),
            ("package-correction", {"checkpoint_history_id": package_id, "correction_history_id": correction_id}),
        )
        for kind, ids in rounds:
            with self.subTest(kind=kind):
                background = "correction" in kind
                invocation = self.json_object(starters[kind.replace("-", "_")])
                arguments = self.json_object(invocation["arguments"])
                choice = self.json_object(arguments["review"])
                self.assertEqual("b" * 40, choice["candidate_revision"])
                self.assertEqual(
                    {"runtime", "background", *ids}, {key for key, value in choice.items() if value is None}
                )
                choice.update(runtime="claude-code", background=background)
                if ids:
                    rejected = native.call_advertised_tool(str(invocation["tool"]), arguments)
                    self.assertEqual("rejected", rejected["status"])
                    self.assertEqual([], rejected["changed_surfaces"])
                choice.update(ids)
                outcome = native.call_advertised_tool(str(invocation["tool"]), arguments)
                self.assertEqual("ready", outcome["status"], outcome)
                launch = self.json_object(outcome["native_launch"])
                self.assertEqual("pinboard-native-agent-launch/v3", launch["schema"])
                self.assertEqual("claude-code", launch["runtime"])
                self.assertEqual("Agent", launch["tool"])
                self.assertEqual(background, launch["background"])
                arguments = self.json_object(launch["arguments"])
                self.assertEqual({"description", "prompt"}, set(arguments))
                self.assertNotIn("run_in_background", arguments)
                self.assertNotIn("isolation", arguments)
                prompt = arguments["prompt"]
                assert isinstance(prompt, str)
                reference = self.json_object(outcome["prompt_reference"])
                published_prompt = (fixture.work / str(reference["selector"])).read_text(encoding="utf-8")
                self.assertNotIn("BEGIN ACCEPTED PINBOARD TASK", prompt)
                self.assertNotIn(published_prompt, prompt)
                self.assertIn(str(fixture.work / str(reference["selector"])), prompt)
                self.assertIn(str(reference["sha256"]), prompt)
                self.assertIn(work_briefs.canonical_work_brief_bytes(fixture.brief).decode(), published_prompt)
                self.assertIn(
                    work_brief_views.brief_limits(fixture.brief),
                    published_prompt.split("----- END CANONICAL PINBOARD BRIEF -----")[1],
                )
                round_ = self.json_object(outcome["review_round"])
                if "correction" in kind:
                    self.assertEqual("candidate-a", round_["candidate_revision"])
                    self.assertNotEqual(outcome["result_sha256"], round_["review_sha256"])
                after = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
                self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
                self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
                self.assertEqual(before.authority, after.authority)

    def test_review_job_post_link_sync_reports_publication_phase(self) -> None:
        fixture, _, _ = self.review_job_fixture()
        before = fixture.store.validated_snapshot()
        original_fsync = os.fsync

        prior = set(fixture.work.rglob("1.txt"))

        def fail_after_link(descriptor: int) -> None:
            if any("-reviewer-prompt-" in path.parent.name for path in set(fixture.work.rglob("1.txt")) - prior):
                raise OSError("injected reviewer prompt sync failure")
            original_fsync(descriptor)

        with patch("pinboard.adapters.files.file_io.os.fsync", side_effect=fail_after_link):
            failed = mcp_jobs._review_job(
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "review": {
                        "kind": "initial",
                        "attempt_id": "work-a-1",
                        "candidate_revision": "b" * 40,
                        "runtime": "codex",
                        "background": False,
                    },
                },
                mcp_execution.CancellationToken(),
            )
        assert isinstance(failed, mcp_execution.TypedOperationResult)
        self.assertEqual("failed-after-publication", mcp_execution.wire_content(failed.record)["status"])
        self.assertEqual("ARTIFACT_PUBLICATION_FAILED", mcp_execution.wire_content(failed.record)["code"])
        self.assertEqual(["immutable-artifact"], mcp_execution.wire_content(failed.record)["changed_surfaces"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(failed.record)["retry"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_review_job_pre_effect_prompt_fault_retains_traceback(self) -> None:
        fixture, _, _ = self.review_job_fixture()
        before = fixture.store.validated_snapshot()
        failure = StorageError(StorageErrorCode.IO_ERROR, "prompt write failed")
        with (
            patch("pinboard.adapters.review_operations.dispatch_models.publish_agent_prompt", side_effect=failure),
            self.assertRaises(StorageError) as raised,
        ):
            mcp_jobs._review_job(
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "review": {
                        "kind": "initial",
                        "attempt_id": "work-a-1",
                        "candidate_revision": "b" * 40,
                        "runtime": "codex",
                        "background": False,
                    },
                },
                mcp_execution.CancellationToken(),
            )
        self.assertIs(failure, raised.exception)
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_review_job_invariant_prompt_fault_retains_traceback(self) -> None:
        fixture, _, _ = self.review_job_fixture()
        before = fixture.store.validated_snapshot()
        invariant = ArtifactError(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, "immutable prompt conflict")
        with (
            patch("pinboard.adapters.review_operations.dispatch_models.publish_agent_prompt", side_effect=invariant),
            self.assertRaises(ArtifactError) as raised,
        ):
            mcp_jobs._review_job(
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "review": {
                        "kind": "initial",
                        "attempt_id": "work-a-1",
                        "candidate_revision": "b" * 40,
                        "runtime": "codex",
                        "background": False,
                    },
                },
                mcp_execution.CancellationToken(),
            )
        self.assertIs(invariant, raised.exception)
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_reused_review_job_acceptance_fault_is_infrastructure_failure(self) -> None:
        fixture, _, _ = self.review_job_fixture()
        request: dict[str, contracts.JsonValue] = {
            "kind": "initial",
            "attempt_id": "work-a-1",
            "candidate_revision": "b" * 40,
            "runtime": "codex",
            "background": False,
        }
        ready = mcp_jobs._review_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "review": request},
            mcp_execution.CancellationToken(),
        )
        assert isinstance(ready, mcp_execution.TypedOperationResult)
        self.assertEqual("ready", mcp_execution.wire_content(ready.record)["status"])
        before = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        with patch.object(
            SQLiteWorkStore,
            "accept_artifact_reference",
            side_effect=StorageError(StorageErrorCode.BUSY, "database unavailable", retryable=True),
        ):
            failed = mcp_jobs._review_job(
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "review": request},
                mcp_execution.CancellationToken(),
            )
        assert isinstance(failed, mcp_execution.TypedOperationResult)
        self.assertEqual("infrastructure-failure", mcp_execution.wire_content(failed.record)["status"])
        self.assertEqual("ARTIFACT_ACCEPTANCE_FAILED", mcp_execution.wire_content(failed.record)["code"])
        self.assertEqual("unchanged", mcp_execution.wire_content(failed.record)["effect"])
        self.assertEqual("retry-same-input", mcp_execution.wire_content(failed.record)["retry"])
        self.assertEqual([], mcp_execution.wire_content(failed.record)["changed_surfaces"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_review_sibling_fields_are_rejected_before_state_access(self) -> None:
        with patch.object(mcp_common, "compose_store") as store:
            outcome = mcp_jobs._review_job(
                {
                    "project_root": "/not-a-repository",
                    "work_root": "/not-a-board",
                    "review": {
                        "kind": "initial",
                        "attempt_id": "work-a-1",
                        "candidate_revision": "a",
                        "runtime": "codex",
                        "background": False,
                        "correction_history_id": 1,
                    },
                },
                mcp_execution.CancellationToken(),
            )
            assert isinstance(outcome, mcp_execution.TypedOperationResult)
            self.assertEqual("REVIEW_JOB_INVALID", mcp_execution.wire_content(outcome.record)["code"])
            store.assert_not_called()

    def test_correction_dispatch_requires_current_return_and_fresh_independent_review(self) -> None:
        # The accepted base's reviewed source already differs from the brief's pin, so the change below is external
        # drift rather than the returned candidate's own edit and correction must bind refreshed digests.
        fixture = self.checkpoint_fixture(
            base_files=(("architecture.md", "# Architecture\n\n## Contract\n\nChanged outside the attempt.\n"),)
        )
        payload = fixture.project / "return.json"
        payload.write_text('{"reason":"Revalidate the changed authority."}', encoding="utf-8")
        receipt = self.transition_json(fixture, self.project_action(fixture, "return-for-correction:work-a-1"), payload)
        correction_history_id = receipt["history_id"]
        source = fixture.project / "architecture.md"
        source.write_text("# Architecture\n\n## Contract\n\nThe changed source remains exact.\n", encoding="utf-8")
        (fixture.project / "tests").mkdir()
        correction_history_id, actual_choice = (
            test_correction_source_review.CorrectionSourceReviewTest().submit_and_return(
                fixture, "actual-mcp-correction", committed=False
            )
        )
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        reviewed_authorities: list[work_brief_models.ReviewedAuthority] = []
        for authority in checkpoint.reviewed_authorities:
            selector = parse_authority_selector(authority.selector)
            assert not isinstance(selector, BriefSourceFailure)
            selected = select_checkout_brief_source(fixture.project, selector, True)
            assert not isinstance(selected, BriefSourceFailure)
            reviewed_authorities.append(
                msgspec.structs.replace(authority, reviewed_sha256=sha256(selected.content).hexdigest())
            )
        refreshed = msgspec.structs.replace(checkpoint, reviewed_authorities=tuple(reviewed_authorities))
        effective_brief = msgspec.structs.replace(fixture.brief, checkpoint=refreshed)
        self.assertEqual(
            sha256(work_briefs.canonical_checkpoint_bytes(effective_brief.checkpoint)).hexdigest(),
            self.json_object(self.json_object(actual_choice["brief_review"])["contract_review"])["checkpoint_sha256"],
        )
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project), starting_revision=fixture.brief.base_revision
        )
        choice = msgspec.to_builtins(
            {
                "kind": "correction",
                "receipt": {
                    "action_id": {"kind": "dispatch", "subject": "work-a-1"},
                    "subject_revision": action["subject_revision"],
                },
                "checkpoint_id": CHECKPOINT_ID,
                "environment": environment,
                "prompt": None,
                "brief_review": actual_choice["brief_review"],
                "review_id": "correction-review",
                "correction_history_id": correction_history_id,
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(choice, dict)
        stale_review = self.json_object(deepcopy(choice["brief_review"]))
        set_correction_contract_review(stale_review, ready_review(fixture.brief))
        stale_choice = choice | {"brief_review": stale_review}
        before = fixture.store.validated_snapshot()
        cross_review = self.json_object(actual_choice["brief_review"])
        local_shape = choice | {
            "kind": "local-correction",
            "brief_review": {
                "schema": "pinboard-local-correction-source-review/v1",
                "accepted_brief_sha256": sha256(work_briefs.canonical_work_brief_bytes(fixture.brief)).hexdigest(),
                "reviewer_task_id": "independent-local-reviewer",
                "starting_candidate": cross_review["starting_candidate"],
                "correction_input": cross_review["correction_input"],
                "assessment": "The exact accepted candidate has been independently assessed.",
            },
        }
        reused_shape = test_correction_source_review.CorrectionSourceReviewTest().reuse_choice(fixture, choice)
        invalid_assessments: tuple[contracts.JsonValue, ...] = (
            "",
            None,
            42,
            False,
            [],
            {"text": "An object is not prose."},
        )
        for selected in (choice, reused_shape, local_shape):
            with self.subTest(kind=selected["kind"]):
                decoded = msgspec.convert(
                    {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": selected},
                    type=contracts.DispatchRequest,
                    strict=True,
                    dec_hook=dispatch_models.dispatch_environment_dec_hook,
                )
                assert isinstance(
                    decoded.dispatch,
                    (
                        contracts.CorrectionDispatchChoice,
                        contracts.ReuseCorrectionDispatchChoice,
                        contracts.LocalCorrectionDispatchChoice,
                    ),
                )
                self.assertEqual(
                    self.json_object(selected["brief_review"])["assessment"], decoded.dispatch.brief_review.assessment
                )
            for invalid_assessment in invalid_assessments:
                invalid = deepcopy(selected)
                self.json_object(invalid["brief_review"])["assessment"] = invalid_assessment
                with (
                    self.subTest(kind=selected["kind"], assessment=invalid_assessment),
                    patch.object(
                        mcp_common,
                        "resolve_mcp_roots",
                        side_effect=AssertionError("Must reject before effects"),
                    ),
                ):
                    rejected = mcp_jobs._dispatch_job(
                        {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": invalid},
                        mcp_execution.CancellationToken(),
                    )
                    self.assertEqual("DISPATCH_INVALID", mcp_execution.wire_content(rejected.record)["code"])
                    self.assertIn(
                        "$.dispatch.brief_review.assessment",
                        str(mcp_execution.wire_content(rejected.record)["message"]),
                    )
        wrong_family = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": local_shape},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", mcp_execution.wire_content(wrong_family.record)["code"]
        )
        self.assertEqual(before, fixture.store.validated_snapshot())
        stale = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": stale_choice},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", mcp_execution.wire_content(stale.record)["code"])
        self.assertEqual(before, fixture.store.validated_snapshot())
        ready = mcp_jobs._dispatch_job(
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "ready", mcp_execution.wire_content(ready.record)["status"], mcp_execution.wire_content(ready.record)
        )

    def test_dispatch_failure_preserves_ready_review_publication(self) -> None:
        project, work, choice = self.dispatch_fixture()
        outcome = mcp_jobs._dispatch_job(
            {"project_root": str(project), "work_root": str(work), "dispatch": choice | {"prompt": "not canonical"}},
            mcp_execution.CancellationToken(),
        )
        self.assertEqual("failed-after-publication", mcp_execution.wire_content(outcome.record)["status"])
        self.assertEqual("DISPATCH_PROMPT_NOT_CANONICAL", mcp_execution.wire_content(outcome.record)["code"])
        self.assertEqual("committed", mcp_execution.wire_content(outcome.record)["effect"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(outcome.record)["retry"])
        self.assertEqual(
            ["immutable-artifact", "accepted-artifact-reference", "ledger"],
            mcp_execution.wire_content(outcome.record)["changed_surfaces"],
        )
        observations = self.json_array(mcp_execution.wire_content(outcome.record)["observed"])
        next_read = {self.json_object(value)["field"]: self.json_object(value)["value"] for value in observations}
        self.assertEqual("pinboard_attempt_inspect", next_read["inspection_tool"])
        arguments = msgspec.json.decode(str(next_read["inspection_input"]))
        inspected = mcp_reads._read_attempt_inspection(arguments, mcp_execution.CancellationToken())
        self.assertEqual("ok", mcp_execution.wire_content(inspected.record)["status"])
        self.assertEqual(
            "active", self.json_object(mcp_execution.wire_content(inspected.record)["continuation"])["state"]
        )
        review = msgspec.convert(choice["brief_review"], type=work_brief_models.WorkBriefReview, strict=True)
        review_sha256 = sha256(work_briefs.canonical_work_brief_review_bytes(review)).hexdigest()
        self.assertTrue(
            any(
                value.content_sha256 == review_sha256
                for value in SQLiteWorkStore(work / "state.sqlite3").validated_snapshot().artifact_references
            )
        )

    def test_entered_dispatch_finishes_publication_after_cancellation_and_response_loss(self) -> None:
        project, work, choice = self.dispatch_fixture()
        entered, release = threading.Event(), threading.Event()
        real_prepare = dispatch_operations.prepare_dispatch

        def block_at_publication[**Parameters, Result](
            operation: Callable[Parameters, Result],
        ) -> Callable[Parameters, Result]:
            def entering(*arguments: Parameters.args, **keywords: Parameters.kwargs) -> Result:
                entered.set()
                if not release.wait(2):
                    raise AssertionError("Publication was not released.")
                return operation(*arguments, **keywords)

            return entering

        async def scenario() -> None:
            executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
            try:
                execution = executor.submit(
                    lambda token: mcp_jobs._dispatch_job(
                        {"project_root": str(project), "work_root": str(work), "dispatch": choice}, token
                    )
                )
                assert not isinstance(execution, mcp_execution.ExecutorSaturated)
                waiting = asyncio.Event()

                async def result_after_entry() -> mcp_execution.TypedOperationResult[contracts.DispatchResult]:
                    waiting.set()
                    return await execution.result()

                waiter = asyncio.create_task(result_after_entry())
                await waiting.wait()
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                waiter.cancel()
                await asyncio.sleep(0)
                release.set()
                outcome = await waiter
                self.assertEqual(
                    "ready",
                    mcp_execution.wire_content(outcome.record)["status"],
                    mcp_execution.wire_content(outcome.record),
                )
                self.assertEqual("do-not-retry", mcp_execution.wire_content(outcome.record)["retry"])
                reference = self.json_object(mcp_execution.wire_content(outcome.record)["prompt_reference"])
                recovered = SQLiteWorkStore(work / "state.sqlite3").validated_snapshot()
                self.assertTrue(
                    any(
                        int(value.artifact_ref_id) == reference["accepted_artifact_reference_id"]
                        for value in recovered.artifact_references
                    )
                )
            finally:
                release.set()
                executor.shutdown()

        with patch.object(dispatch_operations, "prepare_dispatch", side_effect=block_at_publication(real_prepare)):
            asyncio.run(scenario())

    def test_public_inspection_and_launch_supply_record_ready_inputs(self) -> None:
        fixture = self.checkpoint_fixture()
        roots: dict[str, contracts.JsonValue] = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        with native_tools() as native:
            inspected = native.call_advertised_tool(
                "pinboard_attempt_inspect", roots | {"attempt_id": "work-a-1", "reconciliation": None}
            )
            self.assertEqual("review", self.json_object(inspected["continuation"])["state"])
            snapshot = self.json_object(inspected["candidate_recovery"])
            brief = self.json_object(inspected["accepted_brief"])
            for reference in (snapshot, brief):
                verified = native.call_advertised_tool(
                    "pinboard_artifact_verify",
                    roots | {key: reference[key] for key in ("artifact_ref_id", "selector", "sha256", "size_bytes")},
                )
                self.assertTrue(verified["verified"])
            invocation = self.json_object(self.json_object(inspected["review_launch"])["initial"])
            arguments = self.json_object(invocation["arguments"])
            choice = self.json_object(arguments["review"])
            self.assertEqual({"runtime", "background"}, {key for key, value in choice.items() if value is None})
            choice.update(runtime="codex", background=False)
            launched = native.call_advertised_tool(str(invocation["tool"]), arguments)
            self.assertEqual("ready", launched["status"], launched)
            invocation = self.json_object(launched["record_ready"])
            arguments = self.json_object(invocation["arguments"])
            choice = self.json_object(arguments["review"])
            self.assertEqual(launched["result_sha256"], choice["result_sha256"])
            self.assertEqual(
                {"review_sha256", "reviewer_task_id", "verdict", "acceptance_evidence"},
                {key for key, value in choice.items() if value is None},
            )
            # Deterministic judgments exercise bindings, not independent reviewer execution.
            choice.update(
                review_sha256=sha256((fixture.work / "attempts/work-a-1/review.md").read_bytes()).hexdigest(),
                reviewer_task_id="public-contract-reviewer",
                verdict="ready",
                acceptance_evidence="Fixture judgment covers the accepted criteria.",
            )
            before = fixture.store.validated_snapshot()
            invalid: tuple[tuple[str, contracts.JsonValue], ...] = (
                ("candidate_revision", "wrong-candidate"),
                ("candidate_snapshot_sha256", "0" * 64),
                ("accepted_brief_sha256", "0" * 64),
                ("result_sha256", "0" * 64),
                ("review_sha256", "0" * 64),
                ("reviewer_prompt_sha256", "0" * 64),
                ("reviewer_task_id", fixture.brief.owner_task_id),
            )
            for field, value in invalid:
                with self.subTest(field=field):
                    refused = native.call_advertised_tool(
                        str(invocation["tool"]), arguments | {"review": choice | {field: value}}
                    )
                    self.assertEqual("rejected", refused["status"], refused)
                    self.assertEqual([], refused["changed_surfaces"])
                    self.assertEqual(before, fixture.store.validated_snapshot())
            recorded = native.call_advertised_tool(str(invocation["tool"]), arguments)
            self.assertEqual(("recorded", "committed"), (recorded["status"], recorded["effect"]), recorded)
            reference = self.json_object(recorded["candidate_review"])
            verified = native.call_advertised_tool(
                "pinboard_artifact_verify",
                roots | {key: reference[key] for key in ("artifact_ref_id", "selector", "sha256", "size_bytes")},
            )
            self.assertTrue(verified["verified"])
            fresh = native.call_advertised_tool(
                "pinboard_attempt_inspect", roots | {"attempt_id": "work-a-1", "reconciliation": None}
            )
            self.assertEqual("present", self.json_object(fresh["candidate_review"])["kind"])
            self.assertEqual(reference["sha256"], self.json_object(fresh["candidate_review"])["sha256"])
            self.assertIsNone(fresh["review_launch"])

    def test_stdio_dispatch_and_historical_review_publish_verifiable_prompts(self) -> None:
        project, work, choice = self.dispatch_fixture()
        fixture, package_id, correction_id = self.review_job_fixture()

        async def scenario() -> None:
            parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"))
            async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                await session.initialize()
                for tool, roots, leaf in (
                    ("pinboard_dispatch", {"project_root": str(project), "work_root": str(work)}, {"dispatch": choice}),
                    (
                        "pinboard_review_job",
                        {"project_root": str(fixture.project), "work_root": str(fixture.work)},
                        {
                            "review": {
                                "kind": "package-correction",
                                "attempt_id": "work-a-1",
                                "candidate_revision": "b" * 40,
                                "runtime": "codex",
                                "background": False,
                                "checkpoint_history_id": package_id,
                                "correction_history_id": correction_id,
                            }
                        },
                    ),
                ):
                    result = await session.call_tool(tool, roots | leaf)
                    self.assertFalse(result.is_error, result.content)
                    assert isinstance(result.structured_content, dict)
                    self.assertEqual("ready", result.structured_content["status"], result.structured_content)
                    reference = result.structured_content["prompt_reference"]
                    assert isinstance(reference, dict)
                    verified = await session.call_tool(
                        "pinboard_artifact_verify",
                        roots
                        | {
                            "artifact_ref_id": reference["accepted_artifact_reference_id"],
                            "selector": reference["selector"],
                            "sha256": reference["sha256"],
                            "size_bytes": reference["size_bytes"],
                        },
                    )
                    self.assertFalse(verified.is_error)
                    assert isinstance(verified.structured_content, dict)
                    self.assertTrue(verified.structured_content["verified"])

        asyncio.run(scenario())

    def test_lost_correction_request_recovers_exact_exported_review_and_fresh_recipe(self) -> None:  # noqa: PLR0915 - one lost-request recovery through export, verification and native dispatch
        support = test_correction_source_review.CorrectionSourceReviewTest()
        self.addCleanup(support.doCleanups)
        fixture = support.correction_fixture()
        history_id, choice = support.submit_and_return(fixture, "lost-correction", committed=False)
        roots: dict[str, contracts.JsonValue] = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        # Drop both the successful response and all original request/assessment bytes.
        call_advertised_tool("pinboard_dispatch", roots | {"dispatch": choice})
        del choice
        before = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        before_bytes = {
            value.selector: (fixture.work / value.selector).read_bytes() for value in before.artifact_references
        }
        artifacts_before = tuple(sorted((fixture.work / "artifacts").rglob("*")))
        code, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, code, stderr)
        private_export = fixture.work / "recovery-export.json"
        private_export.write_text(stdout, encoding="utf-8")
        del stdout
        exported = msgspec.json.decode(private_export.read_bytes(), type=project_export.ProjectExportV11)
        json_ids = {
            value.artifact_ref_id for value in exported.artifact_references if value.media_type == "application/json"
        }
        assessments = tuple(
            value
            for value in exported.artifact_contents
            if value.encoding == project_export.ContentEncoding.UTF8
            and value.artifact_ref_id in json_ids
            and self.json_object(msgspec.json.decode(value.content))["schema"] == "pinboard-correction-source-review/v1"
        )
        self.assertEqual(1, len(assessments))
        assessment = assessments[0]
        reference = next(
            value for value in exported.artifact_references if value.artifact_ref_id == assessment.artifact_ref_id
        )
        review_bytes = assessment.content.encode()
        self.assertEqual(reference.size_bytes, len(review_bytes))
        self.assertEqual(reference.content_sha256, sha256(review_bytes).hexdigest())
        verified = call_advertised_tool(
            "pinboard_artifact_verify",
            roots
            | {
                "artifact_ref_id": reference.artifact_ref_id,
                "selector": reference.selector,
                "sha256": reference.content_sha256,
                "size_bytes": reference.size_bytes,
            },
        )
        self.assertTrue(verified["verified"])
        review = msgspec.json.decode(review_bytes, type=work_brief_models.CorrectionSourceReview)
        context = call_advertised_tool(
            "pinboard_correction_context",
            roots
            | {
                "attempt_id": "work-a-1",
                "correction_history_id": history_id,
            },
        )
        self.assertEqual(review.correction_input.reason, context["correction_reason"])
        self.assertEqual(msgspec.to_builtins(review.starting_candidate), context["starting_candidate"])
        action = self.project_action(fixture, "dispatch:work-a-1")
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project),
            branch=fixture.brief.branch,
            starting_revision=fixture.brief.base_revision,
        )
        recovered = msgspec.to_builtins(
            {
                "kind": "correction",
                "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                "environment": environment,
                "prompt": None,
                "brief_review": correction_dispatch_review(review),
                "review_id": "recovered-exact-review",
                "correction_history_id": history_id,
            },
            enc_hook=test_dispatch.dispatch_environment_enc_hook,
        )
        assert isinstance(recovered, dict)
        first = call_advertised_tool("pinboard_dispatch", roots | {"dispatch": recovered})
        second = call_advertised_tool("pinboard_dispatch", roots | {"dispatch": recovered})
        for result in (first, second):
            self.assertEqual("ready", result["status"], result)
            self.assertEqual("unchanged", result["effect"])
            self.assertFalse(result["state_changed"])
            self.assertEqual([], result["changed_surfaces"])
            self.assertEqual("safe-to-repeat", result["retry"])
        self.assertEqual(first["prompt_reference"], second["prompt_reference"])
        first_args = self.json_object(self.json_object(first["native_launch"])["arguments"])
        second_args = self.json_object(self.json_object(second["native_launch"])["arguments"])
        self.assertNotEqual(first_args["task_name"], second_args["task_name"])
        self.assertEqual(first_args["message"], second_args["message"])
        self.assertEqual("none", second_args["fork_turns"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        self.assertEqual(artifacts_before, tuple(sorted((fixture.work / "artifacts").rglob("*"))))
        for selector, value in before_bytes.items():
            self.assertEqual(value, (fixture.work / selector).read_bytes())
        stale = deepcopy(recovered)
        self.json_object(stale["receipt"])["subject_revision"] = "0"
        refused = call_advertised_tool("pinboard_dispatch", roots | {"dispatch": stale})
        self.assertEqual(("STALE_ACTION", "unchanged"), (refused["code"], refused["effect"]))
        message = str(refused["message"])
        self.assertLess(message.index("changed after this dispatch action"), message.index("discard this receipt"))
        self.assertIn("fresh receipt once", message)
        (fixture.project / "architecture.md").write_text(
            "# Architecture\n\n## Contract\nChanged contract\n", encoding="utf-8"
        )
        self.assertEqual(
            "DISPATCH_BRIEF_REVIEW_STALE",
            call_advertised_tool("pinboard_dispatch", roots | {"dispatch": recovered})["code"],
        )
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_dispatch_that_is_no_longer_legal_returns_the_same_action_recovery_unchanged(self) -> None:
        fixture = self.checkpoint_fixture()
        environment = msgspec.structs.replace(
            test_dispatch.DispatchTest().environment(fixture.project), branch=fixture.brief.branch
        )
        before = fixture.store.validated_snapshot()
        refused = call_advertised_tool(
            "pinboard_dispatch",
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "dispatch": {
                    "kind": "ordinary",
                    "receipt": {"action_id": {"kind": "dispatch", "subject": "work-a-1"}, "subject_revision": "1"},
                    "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                    "environment": msgspec.to_builtins(
                        environment, enc_hook=test_dispatch.dispatch_environment_enc_hook
                    ),
                    "prompt": None,
                },
            },
        )
        self.assertEqual(
            ("rejected", "ACTION_NOT_AVAILABLE", "unchanged"),
            (refused["status"], refused["code"], refused["effect"]),
            refused,
        )
        self.assertIn("Stop when the action is gone", str(refused["message"]))
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_lost_reviewer_reply_reuses_exact_evidence_with_a_fresh_codex_name(self) -> None:
        fixture = self.checkpoint_fixture()
        roots: dict[str, contracts.JsonValue] = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        choice: dict[str, contracts.JsonValue] = {
            "kind": "initial",
            "attempt_id": "work-a-1",
            "candidate_revision": fixture.candidate_revision,
            "runtime": "codex",
            "background": False,
        }
        call_advertised_tool("pinboard_review_job", roots | {"review": choice})
        before = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        before_bytes = {
            value.selector: (fixture.work / value.selector).read_bytes() for value in before.artifact_references
        }
        first = call_advertised_tool("pinboard_review_job", roots | {"review": choice})
        second = call_advertised_tool("pinboard_review_job", roots | {"review": choice})
        self.assertEqual(first["prompt_reference"], second["prompt_reference"])
        for result in (first, second):
            self.assertEqual("ready", result["status"], result)
            self.assertEqual("unchanged", result["effect"])
            self.assertFalse(result["state_changed"])
            self.assertEqual([], result["changed_surfaces"])
            self.assertEqual("safe-to-repeat", result["retry"])
        first_args = self.json_object(self.json_object(first["native_launch"])["arguments"])
        second_args = self.json_object(self.json_object(second["native_launch"])["arguments"])
        self.assertNotEqual(first_args["task_name"], second_args["task_name"])
        self.assertEqual(first_args["message"], second_args["message"])
        self.assertEqual("none", second_args["fork_turns"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        for selector, value in before_bytes.items():
            self.assertEqual(value, (fixture.work / selector).read_bytes())
        stale = choice | {"candidate_revision": "f" * 40}
        rejected = call_advertised_tool("pinboard_review_job", roots | {"review": stale})
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual("unchanged", rejected["effect"])
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_stdio_lost_dispatch_reply_recovers_accepted_prompt_without_replay(self) -> None:
        project, work, choice = self.dispatch_fixture()
        before = SQLiteWorkStore(work / "state.sqlite3").validated_snapshot()
        roots: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(work)}

        async def scenario() -> None:
            parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"))
            async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                await session.initialize()
                # Deliberately drop the completed reply at the caller boundary.
                # Recovery below receives no returned prompt identity or effect claim.
                await session.call_tool("pinboard_dispatch", roots | {"dispatch": choice})
            recovered = SQLiteWorkStore(work / "state.sqlite3").validated_snapshot()
            self.assertEqual(before.lifecycle.work_items, recovered.lifecycle.work_items)
            self.assertEqual(before.lifecycle.attempts, recovered.lifecycle.attempts)
            self.assertEqual(before.authority, recovered.authority)
            before_ids = {value.artifact_ref_id for value in before.artifact_references}
            prompts = tuple(
                value
                for value in recovered.artifact_references
                if value.artifact_ref_id not in before_ids and value.selector.endswith(".txt")
            )
            self.assertEqual(1, len(prompts))
            reference = prompts[0]
            async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                await session.initialize()
                verified = await session.call_tool(
                    "pinboard_artifact_verify",
                    roots
                    | {
                        "artifact_ref_id": int(reference.artifact_ref_id),
                        "selector": reference.selector,
                        "sha256": reference.content_sha256,
                        "size_bytes": reference.size_bytes,
                    },
                )
                self.assertFalse(verified.is_error)
                assert isinstance(verified.structured_content, dict)
                self.assertTrue(verified.structured_content["verified"])
            self.assertEqual(recovered, SQLiteWorkStore(work / "state.sqlite3").validated_snapshot())

        asyncio.run(scenario())
