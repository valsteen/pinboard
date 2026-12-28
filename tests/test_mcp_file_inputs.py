import hashlib
import io
import json
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters.files import file_io
from pinboard.adapters.files.errors import ArtifactError, FileIOError, FileIOErrorCode, ImmutableFilePublishedError
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.mcp import (
    common,
    contracts,
    execution,
    host_profiles,
    job_operations,
    mutation_operations,
    pr_review_operations,
    read_operations,
    server,
)
from pinboard.mcp.contracts import JsonValue
from tests import test_correction_source_review, test_dispatch, test_pr_reviews
from tests.checkpoint_support import CheckpointPackageSupport
from tests.native_support import NativeTools, call_advertised_tool, native_tools
from tests.support import JsonObject
from tests.work_brief_support import needs_correction_review, ready_review


class McpFileInputsTest(CheckpointPackageSupport):
    def test_brief_file_capture_preserves_item_overrides_and_single_read(self) -> None:
        for project_mode, item_mode in (("on", "off"), ("off", "on")):
            with self.subTest(project_mode=project_mode, item_mode=item_mode):
                fixture = self.checkpoint_fixture()
                selected = fixture.work / "selected-brief.json"
                raw = msgspec.json.encode(fixture.brief)
                selected.write_bytes(raw)
                (fixture.work / "contributor-traces.config").write_text(
                    '[pinboard "unsafe_persist_exact_pinboard_traces"]\n'
                    f'mode = {project_mode}\n[item "{fixture.brief.item_id}"]\nmode = {item_mode}\n'
                )
                executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
                self.addCleanup(executor.shutdown)
                native = NativeTools(
                    server.create_server(
                        executor,
                        execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
                        execution.AutomaticCapture(common.select_capture_item),
                    )
                )
                self.addCleanup(native.close)
                roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
                traces = fixture.work / "invocation-traces"
                for tool, fields in (
                    (server.BRIEF_PUBLISH_TOOL, {"brief": msgspec.to_builtins(fixture.brief)}),
                    (
                        server.BRIEF_PUBLISH_FILE_TOOL,
                        {"brief_path": str(selected), "brief_sha256": hashlib.sha256(raw).hexdigest()},
                    ),
                ):
                    before = set(traces.rglob("*.json"))
                    with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
                        result = native.call_advertised_tool(tool, roots | fields)
                    self.assertEqual("unchanged", result["status"], result)
                    self.assertEqual(item_mode == "on", bool(set(traces.rglob("*.json")) - before))
                    if tool == server.BRIEF_PUBLISH_FILE_TOOL:
                        self.assertEqual(1, sum(call.args[0] == selected for call in read.call_args_list))

    def test_large_pretty_brief_file_publishes_same_canonical_bytes_and_reloads(self) -> None:
        fixture = self.checkpoint_fixture()
        disposition = fixture.brief.checkpoint.disposition
        assert isinstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            product_decision_and_provenance="Exact complete selected input. " * 6000,
            edit_boundaries=(
                work_brief_models.EditBoundary("storage", "Existing events may suffice.", "bounded-read-only"),
            ),
            obligation_correspondence=(
                msgspec.structs.replace(
                    fixture.brief.obligation_correspondence[0],
                    target=work_brief_models.CheckpointPhasingObligationTarget(disposition.remaining_work),
                ),
            ),
        )
        selected = fixture.work / "selected-brief.json"
        raw = json.dumps(msgspec.to_builtins(brief), indent=4).encode()
        selected.write_bytes(raw)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        arguments: JsonObject = roots | {"brief_path": str(selected), "brief_sha256": hashlib.sha256(raw).hexdigest()}
        with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
            published = call_advertised_tool("pinboard_brief_publish_file", arguments)
        self.assertEqual(1, sum(call.args[0] == selected for call in read.call_args_list))
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        canonical = work_briefs.canonical_work_brief_bytes(brief)
        self.assertGreater(len(canonical), 125 * 1024)
        self.assertGreater(len(raw), 125 * 1024)
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), reference["sha256"])
        self.assertNotEqual(hashlib.sha256(raw).hexdigest(), reference["sha256"])
        selector = reference["selector"]
        assert isinstance(selector, str)
        self.assertEqual(canonical, (fixture.work / selector).read_bytes())
        self.assertEqual(raw, selected.read_bytes())
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        accepted = fresh.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, brief.attempt_id, brief.artifact_revision
        )
        assert accepted is not None
        self.assertEqual(reference["artifact_ref_id"], accepted.artifact_ref_id)
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), accepted.content_sha256)
        self.assertEqual(len(canonical), accepted.size_bytes)
        inline = call_advertised_tool(server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(brief)})
        self.assertEqual("unchanged", inline["status"])
        self.assertEqual(reference, inline["reference"])
        draft = fixture.work / "next-draft.json"
        export = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": reference["artifact_ref_id"],
                    "destination": str(draft),
                    "base_revision": None,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("exported", export["status"], export)
        next_raw = draft.read_bytes()
        self.assertEqual(
            brief.obligation_correspondence,
            msgspec.json.decode(next_raw, type=work_brief_models.WorkBrief).obligation_correspondence,
        )
        republished = call_advertised_tool(
            server.BRIEF_PUBLISH_FILE_TOOL,
            roots
            | {
                "brief_path": str(draft),
                "brief_sha256": hashlib.sha256(next_raw).hexdigest(),
            },
        )
        self.assertEqual("committed", republished["status"], republished)
        self.assertLess(
            len(msgspec.json.encode(arguments)),
            len(msgspec.json.encode(roots | {"brief": msgspec.to_builtins(brief)})) // 20,
        )

    def test_v5_file_publication_and_draft_export_require_a_fresh_current_brief(self) -> None:
        fixture = self.checkpoint_fixture()
        reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert reference is not None
        source = fixture.work / reference.selector
        legacy = source.read_bytes().replace(b'"schema":"pinboard-work-brief/v6"', b'"schema":"pinboard-work-brief/v5"')
        self.replace_artifact_bytes(fixture, reference, legacy)
        before = fixture.store.validated_snapshot()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        draft = fixture.work / "draft.json"
        requests: tuple[tuple[str, JsonObject], ...] = (
            (
                server.BRIEF_PUBLISH_FILE_TOOL,
                roots
                | {
                    "brief_path": str(source),
                    "brief_sha256": hashlib.sha256(legacy).hexdigest(),
                },
            ),
            (
                server.BRIEF_DRAFT_EXPORT_TOOL,
                {
                    "request": roots
                    | {
                        "brief_artifact_ref_id": int(reference.artifact_ref_id),
                        "destination": str(draft),
                        "base_revision": None,
                        "source_plan": None,
                    }
                },
            ),
        )
        for tool, arguments in requests:
            refused = call_advertised_tool(tool, arguments)
            self.assertEqual(("WORK_BRIEF_INVALID", "unchanged"), (refused["code"], refused["effect"]), refused)
            self.assertIn("pinboard-work-brief/v6 starter", str(refused["message"]))
        self.assertFalse(draft.exists())
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_brief_selected_input_rejects_before_publication(self) -> None:
        fixture = self.checkpoint_fixture()
        selected = fixture.work / "rejected-brief.json"
        arguments: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "brief_path": str(selected),
            "brief_sha256": "f" * 64,
        }
        before = fixture.store.validated_snapshot()
        for raw, digest, code in (
            (None, "f" * 64, "INPUT_FILE_UNREADABLE"),
            (b"{}", "f" * 64, "INPUT_FILE_DIGEST_MISMATCH"),
            (b"{", hashlib.sha256(b"{").hexdigest(), "WORK_BRIEF_INVALID"),
            (b'{"schema":"wrong"}', hashlib.sha256(b'{"schema":"wrong"}').hexdigest(), "WORK_BRIEF_INVALID"),
        ):
            with self.subTest(code=code):
                if raw is not None:
                    selected.write_bytes(raw)
                rejected = call_advertised_tool("pinboard_brief_publish_file", arguments | {"brief_sha256": digest})
                self.assertEqual(code, rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual("correct-input", rejected["retry"])
                self.assertIn(str(selected), str(rejected["message"]))
                if code in {"INPUT_FILE_UNREADABLE", "INPUT_FILE_DIGEST_MISMATCH"}:
                    self.assertIn(digest, str(rejected["message"]))
                    self.assertIn(
                        "unavailable" if raw is None else hashlib.sha256(raw).hexdigest(), str(rejected["message"])
                    )
                self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        with patch.object(file_io, "read_verified_input", side_effect=AssertionError("Invalid controls must not read")):
            changes: tuple[JsonObject, ...] = ({"brief_sha256": "bad"}, {"brief": {}}, {"brief_path": ""})
            for change in changes:
                rejected = mutation_operations._read_brief_file(arguments | change)
                assert isinstance(rejected, execution.TypedOperationResult)
                self.assertEqual("WORK_BRIEF_INVALID", execution.wire_content(rejected.record)["code"])

    def test_verified_brief_and_source_plan_rejections_explain_invalid_fields(self) -> None:
        fixture = self.checkpoint_fixture()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        plan = fixture.work / "selected-source-plan.json"
        plan_result = call_advertised_tool(
            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
            {
                "request": roots
                | {
                    "operation": "plan-revision-to-file",
                    "revision": fixture.brief.base_revision,
                    "manifest": {
                        "schema": "pinboard-brief-sources/v1",
                        "sources": [{"authority_id": "tracked", "selector": "tracked.txt", "families": ["contract"]}],
                    },
                    "max_batch_bytes": 16_000,
                    "destination": str(plan),
                }
            },
        )
        self.assertTrue(plan_result["created"], plan_result)
        valid_plan: JsonObject = {"path": str(plan), "sha256": plan_result["plan_sha256"]}
        invalid_plan = fixture.work / "invalid-source-plan.json"
        invalid_plan_bytes = msgspec.json.encode(
            self.json_object(msgspec.json.decode(plan.read_bytes())) | {"revision": "bad"}
        )
        invalid_plan.write_bytes(invalid_plan_bytes)
        invalid_plan_sha256 = hashlib.sha256(invalid_plan_bytes).hexdigest()

        brief = fixture.work / "invalid-brief.json"
        brief_bytes = msgspec.json.encode(
            self.json_object(msgspec.to_builtins(fixture.brief)) | {"attempt_id": "INVALID ID"}
        )
        brief.write_bytes(brief_bytes)
        brief_sha256 = hashlib.sha256(brief_bytes).hexdigest()
        arguments = roots | {"brief_path": str(brief), "brief_sha256": brief_sha256}
        invalid_plan_input: JsonObject = {"path": str(invalid_plan), "sha256": invalid_plan_sha256}
        brief_reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert brief_reference is not None
        draft = fixture.work / "draft.json"
        draft_request = roots | {
            "brief_artifact_ref_id": int(brief_reference.artifact_ref_id),
            "destination": str(draft),
            "base_revision": None,
            "source_plan": invalid_plan_input,
        }
        plan_constraint = "full Git commit ID of 40 or 64 lowercase hexadecimal characters"
        plan_evidence = (str(invalid_plan), invalid_plan_sha256)
        before = fixture.store.validated_snapshot()
        cases: tuple[tuple[str, JsonObject, str, str, str, tuple[str, ...]], ...] = (
            (
                server.BRIEF_PUBLISH_FILE_TOOL,
                arguments,
                "WORK_BRIEF_INVALID",
                "$.attempt_id",
                "lowercase ASCII letters or digits",
                (str(brief), brief_sha256),
            ),
            (
                server.BRIEF_PUBLISH_FILE_TOOL,
                arguments | {"source_plan": valid_plan},
                "WORK_BRIEF_INVALID",
                "$.attempt_id",
                "lowercase ASCII letters or digits",
                (str(brief), brief_sha256, str(plan), str(valid_plan["sha256"])),
            ),
            (
                server.BRIEF_PUBLISH_FILE_TOOL,
                arguments | {"source_plan": invalid_plan_input},
                "BRIEF_SOURCE_PLAN_INVALID",
                "$.revision",
                plan_constraint,
                plan_evidence,
            ),
            (
                server.BRIEF_DRAFT_EXPORT_TOOL,
                {"request": draft_request},
                "BRIEF_SOURCE_PLAN_INVALID",
                "$.revision",
                plan_constraint,
                plan_evidence,
            ),
            (
                server.BRIEF_SOURCES_TOOL,
                {"request": roots | {"operation": "emit-file", "plan_path": str(invalid_plan), "batch_index": 0}},
                "BRIEF_SOURCE_PLAN_INVALID",
                "$.revision",
                plan_constraint,
                (str(invalid_plan), "fresh explicit destination"),
            ),
        )
        for tool, request, code, field, constraint, evidence in cases:
            with self.subTest(tool=tool, request=request):
                result = call_advertised_tool(tool, request)
                self.assertEqual("rejected", result["status"])
                self.assertEqual(code, result["code"])
                self.assertEqual("unchanged", result["effect"])
                self.assertEqual("correct-input", result["retry"])
                self.assertIs(False, result["state_changed"])
                self.assertEqual([], result["changed_surfaces"])
                message = str(result["message"])
                for detail in (field, constraint, *evidence):
                    self.assertIn(detail, message)
                self.assertNotIn("matching regex", message)
                self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertFalse(draft.exists())
        self.assertEqual(invalid_plan_bytes, invalid_plan.read_bytes())

    def test_negative_review_file_preserves_identity_collision_and_independence(self) -> None:
        fixture = self.checkpoint_fixture()
        review = msgspec.json.decode(
            needs_correction_review(fixture.brief), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )
        selected = fixture.work / "negative-review.json"
        raw = json.dumps(msgspec.to_builtins(review), indent=4).encode()
        selected.write_bytes(raw)
        brief_reference = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert brief_reference is not None
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "operation": "publish-file",
            "brief_artifact_ref_id": brief_reference.artifact_ref_id,
            "review_path": str(selected),
            "review_sha256": hashlib.sha256(raw).hexdigest(),
        }
        published = call_advertised_tool(server.BRIEF_REVIEW_TOOL, {"request": request})
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        selector = reference["selector"]
        assert isinstance(selector, str)
        self.assertEqual(
            work_briefs.canonical_work_brief_review_needs_correction_bytes(review),
            (fixture.work / selector).read_bytes(),
        )
        inline = request.copy()
        inline.update(operation="publish", review=msgspec.to_builtins(review))
        del inline["review_path"], inline["review_sha256"]
        self.assertEqual(reference, call_advertised_tool(server.BRIEF_REVIEW_TOOL, {"request": inline})["reference"])
        before = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        for changed, code in (
            (
                msgspec.structs.replace(review, reviewer_task_id=fixture.brief.owner_task_id),
                "WORK_BRIEF_REVIEW_NOT_INDEPENDENT",
            ),
            (msgspec.structs.replace(review, accepted_brief_sha256="f" * 64), "WORK_BRIEF_REVIEW_STALE"),
        ):
            raw = msgspec.json.encode(changed)
            selected.write_bytes(raw)
            rejected = call_advertised_tool(
                server.BRIEF_REVIEW_TOOL, {"request": request | {"review_sha256": hashlib.sha256(raw).hexdigest()}}
            )
            self.assertEqual(code, rejected["code"], rejected)
            self.assertEqual([], rejected["changed_surfaces"])
            self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

        different = msgspec.structs.replace(review, reviewer_task_id="different-independent-reviewer")
        raw = msgspec.json.encode(different)
        selected.write_bytes(raw)
        with self.assertRaises(ArtifactError):
            read_operations._brief_review(
                {"request": request | {"review_sha256": hashlib.sha256(raw).hexdigest()}}, execution.CancellationToken()
            )
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_negative_review_file_rejects_input_without_publication(self) -> None:
        fixture = self.checkpoint_fixture()
        accepted = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert accepted is not None
        selected = fixture.work / "invalid-negative-review.json"
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "operation": "publish-file",
            "brief_artifact_ref_id": accepted.artifact_ref_id,
            "review_path": str(selected),
            "review_sha256": "f" * 64,
        }
        before = fixture.store.validated_snapshot()
        negative = self.json_object(msgspec.json.decode(needs_correction_review(fixture.brief)))
        cases = (
            (None, "f" * 64, "INPUT_FILE_UNREADABLE"),
            (b"{}", "f" * 64, "INPUT_FILE_DIGEST_MISMATCH"),
            (b"{", None, "BRIEF_REVIEW_REQUEST_INVALID"),
            (msgspec.json.encode(negative | {"unknown": True}), None, "BRIEF_REVIEW_REQUEST_INVALID"),
            (ready_review(fixture.brief), None, "BRIEF_REVIEW_REQUEST_INVALID"),
        )
        for raw, supplied_digest, code in cases:
            with self.subTest(code=code):
                if raw is not None:
                    selected.write_bytes(raw)
                digest = supplied_digest if supplied_digest is not None else hashlib.sha256(raw or b"").hexdigest()
                rejected = call_advertised_tool(
                    server.BRIEF_REVIEW_TOOL, {"request": request | {"review_sha256": digest}}
                )
                self.assertEqual(code, rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual("correct-input", rejected["retry"])
                self.assertIn(str(selected), str(rejected["message"]))
                self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        with patch.object(file_io, "read_verified_input", side_effect=AssertionError("Invalid controls must not read")):
            for change in ({"review_sha256": "bad"}, {"review": negative}, {"review_path": ""}):
                rejected = read_operations._brief_review({"request": request | change}, execution.CancellationToken())
                assert isinstance(rejected.record, contracts.BriefReviewRejected)
                self.assertEqual("BRIEF_REVIEW_REQUEST_INVALID", rejected.record.code)

    def test_large_ready_review_file_preserves_canonical_bytes_and_inline_identity(self) -> None:
        owner = test_dispatch.DispatchTest()
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project, roots, _store, brief, action, environment = owner.initialized(project=project)
        canonical = ready_review(brief, result="Exact independent review evidence. " * 2000)
        review = msgspec.json.decode(canonical, type=work_brief_models.WorkBriefReview)
        inline = owner.dispatch_choice(action(), environment, canonical, "file-ready-review", None)
        selected = roots.work_root / "ready-input.json"
        raw = json.dumps(msgspec.to_builtins(review), indent=4).encode()
        selected.write_bytes(raw)
        choice = inline.copy()
        del choice["brief_review"]
        choice.update(
            kind="reviewed-file", brief_review_path=str(selected), brief_review_sha256=hashlib.sha256(raw).hexdigest()
        )
        arguments: JsonObject = {"project_root": str(project), "work_root": str(roots.work_root), "dispatch": choice}
        published = call_advertised_tool(server.DISPATCH_TOOL, arguments)
        self.assertEqual("ready", published["status"], published)
        fresh = SQLiteWorkStore(roots.database_path)
        reference = fresh.read_artifact_reference(
            work_models.ArtifactKind.EVIDENCE,
            f"{brief.attempt_id}-brief-review-{work_briefs.ready_review_key_sha256(brief)}",
            1,
        )
        assert reference is not None
        self.assertEqual(canonical, (roots.work_root / reference.selector).read_bytes())
        reused = call_advertised_tool(server.DISPATCH_TOOL, arguments | {"dispatch": inline})
        self.assertEqual(
            {
                key: value
                for key, value in self.json_object(published["prompt_reference"]).items()
                if key not in {"artifact_created", "ledger_changed"}
            },
            {
                key: value
                for key, value in self.json_object(reused["prompt_reference"]).items()
                if key not in {"artifact_created", "ledger_changed"}
            },
        )
        self.assertEqual([], reused["changed_surfaces"])
        self.assertLess(
            len(msgspec.json.encode(arguments)), len(msgspec.json.encode(arguments | {"dispatch": inline})) // 20
        )
        before = fresh.validated_snapshot()
        for changed, code in (
            (
                msgspec.structs.replace(review, reviewer_task_id=brief.owner_task_id),
                "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT",
            ),
            (msgspec.structs.replace(review, accepted_brief_sha256="f" * 64), "DISPATCH_BRIEF_REVIEW_STALE"),
        ):
            raw = msgspec.json.encode(changed)
            selected.write_bytes(raw)
            rejected = call_advertised_tool(
                server.DISPATCH_TOOL,
                arguments | {"dispatch": choice | {"brief_review_sha256": hashlib.sha256(raw).hexdigest()}},
            )
            self.assertEqual(code, rejected["code"], rejected)
            self.assertEqual(before, fresh.validated_snapshot())
        raw = msgspec.json.encode(review)
        selected.write_bytes(raw)
        stale_receipt = self.json_object(choice["receipt"]) | {"subject_revision": "0"}
        rejected = call_advertised_tool(
            server.DISPATCH_TOOL,
            arguments
            | {"dispatch": choice | {"brief_review_sha256": hashlib.sha256(raw).hexdigest(), "receipt": stale_receipt}},
        )
        self.assertEqual("STALE_ACTION", rejected["code"], rejected)
        self.assertEqual(before, fresh.validated_snapshot())

    def test_review_file_rejections_remain_inside_negotiated_contract(self) -> None:
        owner = test_dispatch.DispatchTest()
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project, roots, store, brief, action, environment = owner.initialized(project=project)
        inline = owner.dispatch_choice(action(), environment, ready_review(brief), "file-rejections", None)
        choice = inline.copy()
        del choice["brief_review"]
        selected = roots.work_root / "invalid-review.json"
        choice.update(kind="reviewed-file", brief_review_path=str(selected), brief_review_sha256="f" * 64)
        arguments: JsonObject = {"project_root": str(project), "work_root": str(roots.work_root), "dispatch": choice}
        before = store.validated_snapshot()
        review = self.json_object(inline["brief_review"])
        cases: tuple[tuple[JsonObject | None, str, str | None], ...] = (
            (None, "INPUT_FILE_UNREADABLE", None),
            ({}, "INPUT_FILE_DIGEST_MISMATCH", None),
            (review | {"unknown": True}, "DISPATCH_INVALID", None),
            (review | {"verdict": "needs-correction"}, "DISPATCH_INVALID", None),
            (self.json_object(msgspec.json.decode(needs_correction_review(brief))), "DISPATCH_INVALID", None),
            (review | {"attempt_id": "INVALID ID"}, "DISPATCH_INVALID", "$.attempt_id"),
        )
        for value, code, field in cases:
            with self.subTest(code=code, field=field):
                digest = "f" * 64
                if value is not None:
                    raw = msgspec.json.encode(value)
                    selected.write_bytes(raw)
                    if code != "INPUT_FILE_DIGEST_MISMATCH":
                        digest = hashlib.sha256(raw).hexdigest()
                rejected = call_advertised_tool(
                    server.DISPATCH_TOOL, arguments | {"dispatch": choice | {"brief_review_sha256": digest}}
                )
                self.assertEqual(code, rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual("correct-input", rejected["retry"])
                self.assertIs(False, rejected["state_changed"])
                self.assertEqual([], rejected["changed_surfaces"])
                message = str(rejected["message"])
                self.assertIn(str(selected), message)
                if field is not None:
                    self.assertIn(digest, message)
                    self.assertIn(field, message)
                    self.assertIn("lowercase ASCII letters or digits", message)
                    self.assertNotIn("matching regex", message)
                self.assertEqual(before, store.validated_snapshot())
        denied = PermissionError("Selected file access denied")
        with patch.object(Path, "read_bytes", side_effect=denied):
            result = file_io.read_verified_input(selected, "f" * 64)
        assert isinstance(result, file_io.SelectedInputFailure)
        self.assertEqual("INPUT_FILE_UNREADABLE", result.code)

    def test_all_correction_file_leaves_preserve_existing_recovery_journeys(self) -> None:
        observed: set[str] = set()
        candidate_boundaries: set[str] = set()
        original = job_operations._dispatch_job

        def from_file(
            arguments: Mapping[str, JsonValue], token: execution.CancellationToken
        ) -> execution.TypedOperationResult[contracts.DispatchResult]:
            dispatch = self.json_object(arguments["dispatch"])
            choice = dict(dispatch)
            work_root = str(arguments["work_root"])
            kind = choice["kind"]
            if kind in (
                "correction",
                "reuse-correction",
                "local-correction",
                "candidate-correction",
                "replacement-readiness",
            ):
                assert isinstance(kind, str)
                selected = Path(work_root) / f"selected-{kind}.json"
                raw = json.dumps(choice.pop("brief_review"), indent=4).encode()
                selected.write_bytes(raw)
                choice.update(
                    kind=kind + "-file",
                    brief_review_path=str(selected),
                    brief_review_sha256=hashlib.sha256(raw).hexdigest(),
                )
                with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
                    outcome = original(dict(arguments) | {"dispatch": choice}, token)
                self.assertEqual(1, sum(call.args[0] == selected for call in read.call_args_list))
                if outcome.record.status in ("ready", "replacement-ready"):
                    observed.add(kind)
                    if kind == "candidate-correction":
                        candidate_boundaries.add(str(self.json_object(dispatch["brief_review"])["boundary"]))
                return outcome
            return original(dict(arguments) | {"dispatch": choice}, token)

        for journey in ("pause-resume", "reuse", "local", "replacement", "candidate", "candidate-rejections"):
            owner = test_correction_source_review.CorrectionSourceReviewTest()
            try:
                with (
                    patch.object(job_operations, "_dispatch_job", side_effect=from_file),
                    patch.object(server, "DISPATCH", replace(server.DISPATCH, operate=from_file)),
                ):
                    match journey:
                        case "pause-resume":
                            owner.test_native_correction_survives_same_brief_pause_resume_with_fresh_dispatch_receipt()
                        case "reuse":
                            owner.test_reuse_correction_requires_fresh_independent_candidate_assessment()
                        case "local":
                            owner.test_local_return_dispatches_and_corrected_commit_reaches_disposition()
                        case "replacement":
                            owner.replacement_brief_recovery(True, "base-read")
                        case "candidate":
                            owner.test_advertised_candidate_correction_accepts_tracked_and_untracked_drift()
                        case "candidate-rejections":
                            owner.test_current_candidate_binding_and_independent_source_gates_reject_before_effects()
            finally:
                owner.doCleanups()
        self.assertEqual(
            {"correction", "reuse-correction", "local-correction", "candidate-correction", "replacement-readiness"},
            observed,
        )
        self.assertEqual({"local", "cross-boundary"}, candidate_boundaries)

    def test_file_publishers_report_committed_artifact_sync_failure(self) -> None:
        fixture = self.checkpoint_fixture()
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        brief = msgspec.structs.replace(fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1)
        review = msgspec.json.decode(
            needs_correction_review(fixture.brief), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )
        accepted = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert accepted is not None
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        selected = fixture.work / "post-publication-input.json"
        synchronize = file_io._sync_directory
        before = fixture.store.validated_snapshot()
        cases: tuple[tuple[str, JsonObject, str, bytes], ...] = (
            (
                server.BRIEF_PUBLISH_FILE_TOOL,
                roots | {"brief_path": str(selected)},
                brief.attempt_id,
                work_briefs.canonical_work_brief_bytes(brief),
            ),
            (
                server.BRIEF_REVIEW_TOOL,
                {
                    "request": roots
                    | {
                        "operation": "publish-file",
                        "brief_artifact_ref_id": accepted.artifact_ref_id,
                        "review_path": str(selected),
                    }
                },
                work_briefs.needs_correction_review_key(fixture.brief, checkpoint),
                work_briefs.canonical_work_brief_review_needs_correction_bytes(review),
            ),
        )

        def fail_artifact_sync(selected_key: str, path: Path) -> None:
            if path.name == selected_key:
                raise FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "Selected artifact sync failed")
            synchronize(path)

        for tool, arguments, key, raw in cases:
            with self.subTest(tool=tool):
                selected.write_bytes(raw)
                if tool == server.BRIEF_PUBLISH_FILE_TOOL:
                    arguments["brief_sha256"] = hashlib.sha256(raw).hexdigest()
                else:
                    self.json_object(arguments["request"])["review_sha256"] = hashlib.sha256(raw).hexdigest()

                with patch.object(file_io, "_sync_directory", side_effect=partial(fail_artifact_sync, key)):
                    failed = call_advertised_tool(tool, arguments)
                self.assertEqual("failed-after-publication", failed["status"], failed)
                self.assertEqual("committed", failed["effect"])
                self.assertEqual("do-not-retry", failed["retry"])
                self.assertEqual(["immutable-artifact"], failed["changed_surfaces"])
                selector = failed["published_selector"]
                assert isinstance(selector, str)
                self.assertEqual(raw, (fixture.work / selector).read_bytes())
                self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_pr_record_files_preserve_two_head_review_and_rejection_contracts(self) -> None:  # noqa: PLR0915 - one persisted PR journey
        native = self.enterContext(native_tools())
        observed: set[str] = set()
        exercised_failures: set[str] = set()

        def from_file(tool: str, arguments: JsonObject) -> JsonObject:
            request = self.json_object(arguments["request"]).copy()
            operation = request["operation"]
            if operation not in ("start", "review-brief", "round"):
                return native.call_advertised_tool(tool, arguments)
            assert isinstance(operation, str)
            field = "brief" if operation == "start" else "brief_review" if operation == "review-brief" else "round"
            record = self.json_object(request.pop(field))
            selected = Path(str(request["work_root"])) / f"selected-{operation}.json"
            raw = json.dumps(record, indent=4).encode()
            record = self.json_object(msgspec.json.decode(raw))
            selected.write_bytes(raw)
            request.update(operation=operation + "-file")
            request[field + "_path"] = str(selected)
            request[field + "_sha256"] = hashlib.sha256(raw).hexdigest()
            store = SQLiteWorkStore(Path(str(request["work_root"])) / "state.sqlite3")
            before = store.validated_snapshot()
            if operation not in exercised_failures:
                for invalid in (b"{", msgspec.json.encode(record | {"unknown": True})):
                    selected.write_bytes(invalid)
                    rejected = native.call_advertised_tool(
                        tool, {"request": request | {field + "_sha256": hashlib.sha256(invalid).hexdigest()}}
                    )
                    self.assertEqual("PR_REVIEW_INVALID", rejected["code"], rejected)
                    self.assertEqual("unchanged", rejected["effect"])
                    self.assertIn(str(selected), str(rejected["message"]))
                    self.assertEqual(before, store.validated_snapshot())
                selected.write_bytes(raw)
                token = execution.CancellationToken()
                read = file_io.read_verified_input

                def cancel_after_read(path: Path, sha256: str) -> bytes | file_io.SelectedInputFailure:
                    content = read(path, sha256)
                    token.cancel()
                    return content

                cancellation_request = request | {
                    "actor_task_id": record["prepared_by_task_id" if operation == "start" else "reviewer_task_id"]
                }
                with (
                    patch.object(file_io, "read_verified_input", side_effect=cancel_after_read),
                    self.assertRaises(execution.OperationCancelled),
                ):
                    pr_review_operations.execute(
                        {"request": cancellation_request}, token, host_profiles.HostProfile.UNMEASURED
                    )
                self.assertEqual(before, store.validated_snapshot())
                exercised_failures.add(operation)
            response = native.call_advertised_tool(tool, {"request": request})
            if response["status"] == "committed":
                observed.add(operation)
                if operation == "round":
                    rounds = response["rounds"]
                    assert isinstance(rounds, list)
                    self.assertEqual(record, self.json_object(rounds[-1])["round"])
                else:
                    self.assertEqual(record, response["brief" if operation == "start" else "brief_review"])
                committed = store.validated_snapshot()
                stale = native.call_advertised_tool(tool, {"request": request})
                self.assertEqual("rejected", stale["status"], stale)
                self.assertEqual("unchanged", stale["effect"])
                self.assertEqual(committed, store.validated_snapshot())
            else:
                self.assertEqual(before, store.validated_snapshot())
            return response

        owner = test_pr_reviews.HumanOwnedPrReviewTest()
        try:
            with patch.object(test_pr_reviews, "call_native_tool", side_effect=from_file):
                owner.test_two_heads_and_human_stop_survive_fresh_store()
        finally:
            owner.doCleanups()
        self.assertEqual({"start", "review-brief", "round"}, observed)
        self.assertEqual(observed, exercised_failures)

    def test_brief_file_preflight_refuses_before_reading_selected_bytes(self) -> None:
        fixture = self.checkpoint_fixture()
        settings = fixture.work / "contributor-traces.config"
        settings.write_text('[pinboard "unsafe_persist_exact_pinboard_traces"]\nmode = invalid\n')
        executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        transport = server.create_server(
            executor,
            execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
            execution.AutomaticCapture(common.select_capture_item),
        )
        before = fixture.store.validated_snapshot()
        native = NativeTools(transport)
        self.addCleanup(native.close)
        with patch.object(file_io, "read_verified_input", side_effect=AssertionError("Target read ran")):
            refused = native.call_advertised_tool(
                server.BRIEF_PUBLISH_FILE_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "brief_path": str(fixture.work / "not-read.json"),
                    "brief_sha256": "f" * 64,
                },
            )
        self.assertEqual("TRACE_PREFLIGHT_FAILED", refused["code"], refused)
        self.assertFalse(refused["target_ran"])
        self.assertEqual("unchanged", refused["effect"])
        self.assertEqual(str(settings), refused["resource"])
        self.assertEqual(before, fixture.store.validated_snapshot())

    def test_revision_plan_rejects_directory_without_publishing_a_plan(self) -> None:
        fixture = self.checkpoint_fixture(base_files=(("docs/authority.md", "Reviewed.\n"),))
        destination = fixture.work / "directory-plan.json"
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "manifest": {
                "schema": "pinboard-brief-sources/v1",
                "sources": [{"authority_id": "docs", "selector": "docs", "families": ["contract"]}],
            },
            "max_batch_bytes": 1000,
            "revision": fixture.brief.base_revision,
        }
        for tool, options in (
            (server.BRIEF_SOURCES_TOOL, {"operation": "plan-revision"}),
            (
                server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
                {"operation": "plan-revision-to-file", "destination": str(destination)},
            ),
        ):
            with self.subTest(tool=tool):
                refused = call_advertised_tool(tool, {"request": request | options})
                self.assertEqual("BRIEF_SOURCE_UNREADABLE", refused["code"], refused)
                self.assertEqual("unchanged", refused["effect"])
                self.assertFalse(destination.exists())

    def test_revision_plan_reads_commit_and_binds_only_the_effective_base(self) -> None:  # noqa: PLR0915 - one verified plan and brief publication journey
        fixture = self.checkpoint_fixture()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        accepted = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert accepted is not None
        base = fixture.brief.base_revision
        source = fixture.project / "architecture.md"
        source.write_bytes(b"# Architecture\r\n\r\n## Contract\r\n\r\nNew base.")
        revision = self.commit_all(fixture.project, "change authority")
        source.write_text("# Architecture\n\n## Contract\n\nLive candidate.\n")
        plan_path = fixture.work / "revision-plan.json"
        draft = fixture.work / "revision-draft.json"
        selection: JsonObject = roots | {
            "manifest": {
                "schema": "pinboard-brief-sources/v1",
                "sources": [
                    {"authority_id": "architecture", "selector": "/lines/3-5:architecture.md", "families": ["contract"]}
                ],
            },
            "max_batch_bytes": 1000,
        }

        def sources(request: JsonObject) -> JsonObject:
            return call_advertised_tool(server.BRIEF_SOURCES_TOOL, {"request": roots | request})

        checkout = sources(selection | {"operation": "plan"})
        self.assertIn(
            "Live candidate.", str(sources({"operation": "emit", "plan": checkout, "batch_index": 0})["text"])
        )
        committed = selection | {"operation": "plan-revision", "revision": revision}
        self.assertEqual("BRIEF_SOURCE_PLAN_INVALID", sources(committed | {"revision": "f" * 40})["code"])
        plan = sources(committed)
        self.assertEqual(revision, plan["revision"], plan)
        inline = sources({"operation": "emit", "plan": plan, "batch_index": 0})
        self.assertIn("## Contract\r\n\r\nNew base.", str(inline["text"]))
        selected = self.json_object(self.json_array(plan["sources"])[0])
        self.assertEqual(hashlib.sha256(b"## Contract\r\n\r\nNew base.").hexdigest(), selected["selected_sha256"])
        receipt = call_advertised_tool(
            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
            {"request": committed | {"operation": "plan-revision-to-file", "destination": str(plan_path)}},
        )
        self.assertEqual(plan, json.loads(plan_path.read_bytes()))
        for malformed in ({k: v for k, v in plan.items() if k != "revision"}, checkout | {"revision": revision}):
            with self.subTest(schema=malformed["schema"]):
                invalid = fixture.work / "invalid-plan.json"
                invalid.write_text(json.dumps(malformed))
                refused = sources({"operation": "emit-file", "plan_path": str(invalid), "batch_index": 0})
                self.assertEqual("BRIEF_SOURCE_PLAN_INVALID", refused["code"], refused)
        saved = sources({"operation": "emit-file", "plan_path": str(plan_path), "batch_index": 0})
        self.assertEqual(inline, saved)
        verified: JsonObject = {"path": str(plan_path), "sha256": receipt["plan_sha256"]}
        export: JsonObject = roots | {
            "brief_artifact_ref_id": int(accepted.artifact_ref_id),
            "destination": str(draft),
            "source_plan": verified,
            "base_revision": None,
        }
        before = fixture.store.validated_snapshot()
        for override in (None, base):
            with self.subTest(override=override):
                failure = call_advertised_tool(
                    server.BRIEF_DRAFT_EXPORT_TOOL, {"request": export | {"base_revision": override}}
                )
                self.assertIn(revision, str(failure["message"]))
                self.assertIn(base, str(failure["message"]))
                self.assertFalse(draft.exists())
        exported = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL, {"request": export | {"base_revision": revision}}
        )
        self.assertEqual("exported", exported["status"], exported)

        def publish() -> JsonObject:
            return call_advertised_tool(
                server.BRIEF_PUBLISH_FILE_TOOL,
                roots
                | {
                    "brief_path": str(draft),
                    "brief_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
                    "source_plan": verified,
                },
            )

        original = draft.read_bytes()
        draft.write_bytes(original.replace(revision.encode(), base.encode()))
        rejected = publish()
        self.assertIn(revision, str(rejected["message"]))
        self.assertFalse(rejected["state_changed"])
        self.assertEqual(before, fixture.store.validated_snapshot())
        draft.write_bytes(original)
        published = publish()
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        published_brief = work_briefs.decode_accepted_brief((fixture.work / str(reference["selector"])).read_bytes())
        assert isinstance(published_brief, work_brief_models.WorkBrief)
        checkpoint = published_brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        for revision_under_review, expected in (
            (revision, type(None)),
            (base, work_brief_models.ReviewedAuthorityDigestMismatch),
        ):
            reader = partial(read_operations.select_base_brief_source, fixture.project, revision_under_review)
            self.assertIsInstance(
                work_briefs.validate_reviewed_authority_digests(reader, checkpoint.reviewed_authorities), expected
            )

    def test_brief_publish_file_binds_verified_source_plan_and_rejects_invalid_cases(  # noqa: PLR0915 - end-to-end hydration and rejection matrix
        self,
    ) -> None:
        fixture = self.checkpoint_fixture()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        assert isinstance(fixture.brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        manifest: JsonObject = {
            "schema": "pinboard-brief-sources/v1",
            "sources": [
                {
                    "authority_id": authority.authority_id,
                    "selector": authority.selector,
                    "families": list[JsonValue](authority.families),
                }
                for authority in fixture.brief.checkpoint.reviewed_authorities
            ],
        }
        plan_path = fixture.work / "source-plan.json"
        plan_receipt = call_advertised_tool(
            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
            {
                "request": roots
                | {
                    "operation": "plan-to-file",
                    "manifest": manifest,
                    "max_batch_bytes": 16_000,
                    "destination": str(plan_path),
                }
            },
        )
        self.assertTrue(plan_receipt["created"], plan_receipt)
        plan_sha256 = str(plan_receipt["plan_sha256"])

        # Publish indented, unsorted-key JSON with empty reviewed_authorities hydrated from verified source_plan.
        next_brief = msgspec.structs.replace(fixture.brief, artifact_revision=fixture.brief.artifact_revision + 1)
        payload = self.json_object(msgspec.to_builtins(next_brief))
        checkpoint = self.json_object(payload["checkpoint"])
        checkpoint["reviewed_authorities"] = list[JsonValue]()
        draft_path = fixture.work / "hydrated-brief.json"
        raw = json.dumps(payload, indent=2, sort_keys=False).encode()
        draft_path.write_bytes(raw)
        published = call_advertised_tool(
            server.BRIEF_PUBLISH_FILE_TOOL,
            roots
            | {
                "brief_path": str(draft_path),
                "brief_sha256": hashlib.sha256(raw).hexdigest(),
                "source_plan": {"path": str(plan_path), "sha256": plan_sha256},
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        expected_canonical = work_briefs.canonical_work_brief_bytes(next_brief)
        self.assertEqual(hashlib.sha256(expected_canonical).hexdigest(), reference["sha256"])
        self.assertEqual(expected_canonical, (fixture.work / str(reference["selector"])).read_bytes())

        # Also replace stale reviewed_authorities digests cleanly on rev + 2.
        rev2_brief = msgspec.structs.replace(fixture.brief, artifact_revision=fixture.brief.artifact_revision + 2)
        stale_payload = self.json_object(msgspec.json.decode(msgspec.json.encode(rev2_brief)))
        stale_checkpoint = self.json_object(stale_payload["checkpoint"])
        stale_authorities = self.json_array(stale_checkpoint["reviewed_authorities"])
        first_authority = self.json_object(stale_authorities[0])
        first_authority["reviewed_sha256"] = "0" * 64
        stale_path = fixture.work / "stale-brief.json"
        stale_raw = json.dumps(stale_payload, indent=2, sort_keys=False).encode()
        stale_path.write_bytes(stale_raw)
        published_stale = call_advertised_tool(
            server.BRIEF_PUBLISH_FILE_TOOL,
            roots
            | {
                "brief_path": str(stale_path),
                "brief_sha256": hashlib.sha256(stale_raw).hexdigest(),
                "source_plan": {"path": str(plan_path), "sha256": plan_sha256},
            },
        )
        self.assertEqual("committed", published_stale["status"], published_stale)
        self.assertEqual(
            hashlib.sha256(work_briefs.canonical_work_brief_bytes(rev2_brief)).hexdigest(),
            self.json_object(published_stale["reference"])["sha256"],
        )

        # Rejection cases: unreadable plan, digest mismatch, invalid plan JSON, local brief, small brief, coverage mismatch.
        bad_plan_path = fixture.work / "bad-plan.json"
        bad_plan_raw = b'{"schema":"not-a-plan"}'
        bad_plan_path.write_bytes(bad_plan_raw)
        local_payload = self.json_object(msgspec.to_builtins(next_brief))
        local_payload["checkpoint"] = {
            "boundary": "local",
            "checkpoint_id": "local-check",
            "title": "Local checkpoint",
            "architecture_impact": {"kind": "none", "reason": "Local only."},
            "outcome_description": "Local change.",
            "disposition": {"kind": "terminal"},
            "acceptance_criteria": [{"number": 1, "requirement": "Done."}],
            "verification": [
                {
                    "authorization_basis": {
                        "kind": "accepted-scope",
                        "item_id": next_brief.item_id,
                        "scope_revision": next_brief.accepted_scope.revision,
                    },
                    "obligation": "Run tests.",
                }
            ],
            "deferrals": list[JsonValue](),
        }
        local_path = fixture.work / "local-brief.json"
        local_raw = json.dumps(local_payload, indent=2).encode()
        local_path.write_bytes(local_raw)

        small_payload: JsonObject = {
            "schema": "pinboard-small-work-brief/v1",
            "artifact_revision": 1,
            "attempt_id": next_brief.attempt_id,
            "item_id": next_brief.item_id,
            "branch": next_brief.branch,
            "base_revision": next_brief.base_revision,
            "owner_task_id": next_brief.owner_task_id,
            "accepted_scope": {
                "revision": next_brief.accepted_scope.revision,
                "digest": next_brief.accepted_scope.digest,
            },
            "checkout_selection": next_brief.checkout_selection.value,
            "title": "Small brief",
            "outcome": "Small outcome.",
            "scope": [{"statement": "Small scope.", "obligations": ["ob-1"]}],
            "exclusions": [],
            "check": "Run unit test.",
            "architecture_impact": {"kind": "none", "reason": "No change."},
        }
        small_path = fixture.work / "small-brief.json"
        small_raw = json.dumps(small_payload, indent=2).encode()
        small_path.write_bytes(small_raw)

        mismatch_payload = self.json_object(msgspec.to_builtins(next_brief))
        mismatch_checkpoint = self.json_object(mismatch_payload["checkpoint"])
        mismatch_checkpoint["coverage"] = list[JsonValue]()
        mismatch_path = fixture.work / "mismatch-brief.json"
        mismatch_raw = json.dumps(mismatch_payload, indent=2).encode()
        mismatch_path.write_bytes(mismatch_raw)

        before = fixture.store.validated_snapshot()
        cases: tuple[tuple[str, Path, bytes, JsonObject, str], ...] = (
            (
                "unreadable-plan",
                draft_path,
                raw,
                {"path": str(fixture.work / "missing-plan.json"), "sha256": "a" * 64},
                "INPUT_FILE_UNREADABLE",
            ),
            (
                "plan-digest-mismatch",
                draft_path,
                raw,
                {"path": str(plan_path), "sha256": "b" * 64},
                "INPUT_FILE_DIGEST_MISMATCH",
            ),
            (
                "invalid-plan-json",
                draft_path,
                raw,
                {"path": str(bad_plan_path), "sha256": hashlib.sha256(bad_plan_raw).hexdigest()},
                "BRIEF_SOURCE_PLAN_INVALID",
            ),
            (
                "local-brief-with-plan",
                local_path,
                local_raw,
                {"path": str(plan_path), "sha256": plan_sha256},
                "WORK_BRIEF_INVALID",
            ),
            (
                "small-brief-with-plan",
                small_path,
                small_raw,
                {"path": str(plan_path), "sha256": plan_sha256},
                "WORK_BRIEF_INVALID",
            ),
            (
                "coverage-mismatch",
                mismatch_path,
                mismatch_raw,
                {"path": str(plan_path), "sha256": plan_sha256},
                "WORK_BRIEF_INVALID",
            ),
        )
        for label, brief_file, brief_bytes, plan_arg, expected_code in cases:
            with self.subTest(case=label):
                rejected = call_advertised_tool(
                    server.BRIEF_PUBLISH_FILE_TOOL,
                    roots
                    | {
                        "brief_path": str(brief_file),
                        "brief_sha256": hashlib.sha256(brief_bytes).hexdigest(),
                        "source_plan": plan_arg,
                    },
                )
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual(expected_code, rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_brief_draft_export_projects_editable_rev_next_and_reports_authority_changes(  # noqa: PLR0915 - end-to-end draft export, authority diff, round-trip, and failure matrix
        self,
    ) -> None:
        fixture = self.checkpoint_fixture()
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        accepted_ref = fixture.store.read_artifact_reference(
            work_models.ArtifactKind.BRIEF, fixture.brief.attempt_id, fixture.brief.artifact_revision
        )
        assert accepted_ref is not None
        assert isinstance(fixture.brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)

        # 1. Plain export (no base_revision, no source_plan): indented sorted rev N+1, idempotent reuse, non-overwrite.
        plain_dest = fixture.work / "draft-plain.json"
        exported = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": int(accepted_ref.artifact_ref_id),
                    "destination": str(plain_dest),
                    "base_revision": None,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("pinboard-brief-draft-export-result/v1", exported["schema"])
        self.assertEqual("exported", exported["status"], exported)
        self.assertTrue(exported["created"])
        self.assertTrue(exported["state_changed"])
        self.assertEqual(["selected-output"], exported["changed_surfaces"])
        self.assertEqual(fixture.brief.artifact_revision, exported["previous_artifact_revision"])
        self.assertEqual(fixture.brief.artifact_revision + 1, exported["draft_artifact_revision"])
        self.assertEqual(fixture.brief.base_revision, exported["base_revision"])
        self.assertEqual([], exported["changed_authorities"])
        draft_bytes = plain_dest.read_bytes()
        self.assertTrue(draft_bytes.endswith(b"\n"))
        self.assertIn(b"\n  ", draft_bytes)
        self.assertEqual(hashlib.sha256(draft_bytes).hexdigest(), exported["draft_sha256"])

        # Idempotent repeat to same destination returns unchanged.
        repeated = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": int(accepted_ref.artifact_ref_id),
                    "destination": str(plain_dest),
                    "base_revision": None,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("unchanged", repeated["status"], repeated)
        self.assertFalse(repeated["created"])
        self.assertFalse(repeated["state_changed"])
        self.assertEqual([], repeated["changed_surfaces"])

        # Differing bytes at destination are never overwritten.
        new_base = "a" * 40
        collision = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": int(accepted_ref.artifact_ref_id),
                    "destination": str(plain_dest),
                    "base_revision": new_base,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("rejected", collision["status"], collision)
        self.assertEqual("FILE_ALREADY_EXISTS", collision["code"], collision)
        self.assertEqual(draft_bytes, plain_dest.read_bytes())

        # 2. Export with base_revision update AND verified source_plan exercising all 4 change kinds:
        #    digest-changed, metadata-changed, added, removed — without crashing WorkBrief.__post_init__!
        authorities = fixture.brief.checkpoint.reviewed_authorities
        first = authorities[0]
        # Mutate first authority's file content to trigger digest-changed, add a new authority file,
        # keep a second authority (or add one via a second brief) to test metadata-changed and removed.
        extra_file = fixture.project / "extra-authority.md"
        extra_file.write_text("# Extra\n\nNew authority content.\n", encoding="utf-8")
        meta_file = fixture.project / "meta-authority.md"
        meta_file.write_text("# Meta\n\nStable content.\n", encoding="utf-8")
        removed_file = fixture.project / "removed-authority.md"
        removed_file.write_text("# Removed\n\nOld content.\n", encoding="utf-8")
        meta_sha = hashlib.sha256(meta_file.read_bytes()).hexdigest()
        removed_sha = hashlib.sha256(removed_file.read_bytes()).hexdigest()

        rich_brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 1,
            checkpoint=msgspec.structs.replace(
                fixture.brief.checkpoint,
                reviewed_authorities=(
                    first,
                    work_brief_models.ReviewedAuthority("meta-auth", "meta-authority.md", meta_sha, ("fam-a",)),
                    work_brief_models.ReviewedAuthority(
                        "removed-auth", "removed-authority.md", removed_sha, ("fam-r",)
                    ),
                ),
                coverage=(
                    *fixture.brief.checkpoint.coverage,
                    work_brief_models.CoverageRecord(
                        "meta-auth",
                        "fam-a",
                        "Meta distinction.",
                        "Consumer.",
                        work_brief_models.ContractRefCoverageOwner(1),
                        "Counterexample.",
                    ),
                    work_brief_models.CoverageRecord(
                        "removed-auth",
                        "fam-r",
                        "Removed distinction.",
                        "Consumer.",
                        work_brief_models.ContractRefCoverageOwner(1),
                        "Counterexample.",
                    ),
                ),
            ),
        )
        rich_pub = call_advertised_tool(server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(rich_brief)})
        self.assertEqual("committed", rich_pub["status"], rich_pub)
        rich_ref_id = self.json_object(rich_pub["reference"])["artifact_ref_id"]
        assert isinstance(rich_ref_id, int)

        # Modify first authority's file on disk so its digest changes.
        first_path = fixture.project / first.selector.partition("#")[0]
        first_path.write_text(first_path.read_text(encoding="utf-8") + "\nupdated\n", encoding="utf-8")

        refreshed_plan_path = fixture.work / "refreshed-plan.json"
        refreshed_plan_receipt = call_advertised_tool(
            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
            {
                "request": roots
                | {
                    "operation": "plan-to-file",
                    "manifest": {
                        "schema": "pinboard-brief-sources/v1",
                        "sources": [
                            {
                                "authority_id": first.authority_id,
                                "selector": first.selector,
                                "families": list(first.families),
                            },
                            {
                                "authority_id": "meta-auth",
                                "selector": "meta-authority.md",
                                "families": ["fam-a", "fam-b"],
                            },
                            {
                                "authority_id": "added-auth",
                                "selector": "extra-authority.md",
                                "families": ["fam-new"],
                            },
                        ],
                    },
                    "max_batch_bytes": 16_000,
                    "destination": str(refreshed_plan_path),
                }
            },
        )
        self.assertTrue(refreshed_plan_receipt["created"], refreshed_plan_receipt)
        refreshed_dest = fixture.work / "draft-refreshed.json"
        refreshed = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": rich_ref_id,
                    "destination": str(refreshed_dest),
                    "base_revision": new_base,
                    "source_plan": {
                        "path": str(refreshed_plan_path),
                        "sha256": str(refreshed_plan_receipt["plan_sha256"]),
                    },
                }
            },
        )
        self.assertEqual("exported", refreshed["status"], refreshed)
        self.assertEqual(new_base, refreshed["base_revision"])
        self.assertEqual(rich_brief.artifact_revision + 1, refreshed["draft_artifact_revision"])
        changes_by_id = {
            str(self.json_object(row)["authority_id"]): self.json_object(row)
            for row in self.json_array(refreshed["changed_authorities"])
        }
        self.assertEqual(
            {
                first.authority_id: "digest-changed",
                "meta-auth": "metadata-changed",
                "added-auth": "added",
                "removed-auth": "removed",
            },
            {key: value["change"] for key, value in changes_by_id.items()},
        )
        self.assertIsNone(changes_by_id["added-auth"]["previous_sha256"])
        self.assertIsNotNone(changes_by_id["added-auth"]["current_sha256"])
        self.assertIsNotNone(changes_by_id["removed-auth"]["previous_sha256"])
        self.assertIsNone(changes_by_id["removed-auth"]["current_sha256"])

        # Round-trip: edit coverage on the exported draft and publish via pinboard_brief_publish_file.
        edited = self.json_object(json.loads(refreshed_dest.read_text(encoding="utf-8")))
        edited_checkpoint = self.json_object(edited["checkpoint"])
        edited_checkpoint["coverage"] = [
            *self.json_array(msgspec.json.decode(msgspec.json.encode(fixture.brief.checkpoint.coverage))),
            {
                "authority_id": "meta-auth",
                "family": "fam-a",
                "distinction": "Meta distinction.",
                "consumer": "Consumer.",
                "owner": {"disposition": "contract-ref", "contract": 1},
                "counterexample": "Counterexample.",
            },
            {
                "authority_id": "meta-auth",
                "family": "fam-b",
                "distinction": "Meta b distinction.",
                "consumer": "Consumer.",
                "owner": {"disposition": "contract-ref", "contract": 1},
                "counterexample": "Counterexample.",
            },
            {
                "authority_id": "added-auth",
                "family": "fam-new",
                "distinction": "Added distinction.",
                "consumer": "Consumer.",
                "owner": {"disposition": "contract-ref", "contract": 1},
                "counterexample": "Counterexample.",
            },
        ]
        edited_bytes = (json.dumps(edited, indent=2) + "\n").encode()
        refreshed_dest.write_bytes(edited_bytes)
        round_tripped = call_advertised_tool(
            server.BRIEF_PUBLISH_FILE_TOOL,
            roots
            | {
                "brief_path": str(refreshed_dest),
                "brief_sha256": hashlib.sha256(edited_bytes).hexdigest(),
            },
        )
        self.assertEqual("committed", round_tripped["status"], round_tripped)

        # 3. Local brief export succeeds with source_plan:null and rejects with non-null source_plan.
        local_brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=fixture.brief.artifact_revision + 10,
            checkpoint=work_brief_models.LocalCheckpoint(
                "local-check",
                "Local checkpoint",
                work_brief_models.NoArchitectureImpact("Local only."),
                "Local change.",
                work_brief_models.TerminalCheckpointDisposition(),
                (work_brief_models.AcceptanceCriterion(1, "Done."),),
                (
                    work_brief_models.VerificationRecord(
                        work_brief_models.AcceptedScopeAuthorization(
                            fixture.brief.item_id, fixture.brief.accepted_scope.revision
                        ),
                        "Run tests.",
                    ),
                ),
                (),
            ),
            obligation_correspondence=tuple(
                work_brief_models.CurrentObligationCorrespondence(
                    row.obligation_id, work_brief_models.CriterionObligationTarget(1)
                )
                for row in fixture.brief.obligation_correspondence
            ),
        )
        local_pub = call_advertised_tool(server.BRIEF_PUBLISH_TOOL, roots | {"brief": msgspec.to_builtins(local_brief)})
        self.assertEqual("committed", local_pub["status"], local_pub)
        local_ref_id = self.json_object(local_pub["reference"])["artifact_ref_id"]
        assert isinstance(local_ref_id, int)
        local_dest = fixture.work / "draft-local.json"
        local_exported = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": local_ref_id,
                    "destination": str(local_dest),
                    "base_revision": None,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("exported", local_exported["status"], local_exported)
        local_rejected = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": local_ref_id,
                    "destination": str(fixture.work / "draft-local-bad.json"),
                    "base_revision": None,
                    "source_plan": {
                        "path": str(refreshed_plan_path),
                        "sha256": str(refreshed_plan_receipt["plan_sha256"]),
                    },
                }
            },
        )
        self.assertEqual("rejected", local_rejected["status"], local_rejected)
        self.assertEqual("WORK_BRIEF_INVALID", local_rejected["code"], local_rejected)

        # 4. Post-link directory sync failure reports committed-effect truthfully.
        sync_dest = fixture.work / "draft-sync-fail.json"
        with patch.object(
            read_operations,
            "create_immutable",
            side_effect=ImmutableFilePublishedError(
                sync_dest, FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "Directory sync failed.")
            ),
        ):
            sync_failed = call_advertised_tool(
                server.BRIEF_DRAFT_EXPORT_TOOL,
                {
                    "request": roots
                    | {
                        "brief_artifact_ref_id": int(accepted_ref.artifact_ref_id),
                        "destination": str(sync_dest),
                        "base_revision": None,
                        "source_plan": None,
                    }
                },
            )
        self.assertEqual("committed-effect", sync_failed["status"], sync_failed)
        self.assertEqual("DIRECTORY_SYNC_FAILED", sync_failed["code"], sync_failed)
        self.assertTrue(sync_failed["state_changed"])
        self.assertEqual(["selected-output"], sync_failed["changed_surfaces"])

        # 5. Corrupt accepted brief bytes reject with ARTIFACT_BYTES_INVALID and do-not-retry.
        (fixture.work / accepted_ref.selector).write_bytes(b"corrupt")
        corrupt = call_advertised_tool(
            server.BRIEF_DRAFT_EXPORT_TOOL,
            {
                "request": roots
                | {
                    "brief_artifact_ref_id": int(accepted_ref.artifact_ref_id),
                    "destination": str(fixture.work / "draft-corrupt.json"),
                    "base_revision": None,
                    "source_plan": None,
                }
            },
        )
        self.assertEqual("rejected", corrupt["status"], corrupt)
        self.assertEqual("ARTIFACT_BYTES_INVALID", corrupt["code"], corrupt)
        self.assertEqual("do-not-retry", corrupt["retry"])
