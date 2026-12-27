import asyncio
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from copy import deepcopy
from functools import partial
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp import Client
from mcp_types import CallToolResult

from pinboard.adapters.files.brief_sources import select_checkout_brief_source
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.application import brief_sources
from pinboard.application.brief_source_models import (
    AuthoritySelector,
    BriefSourceErrorCode,
    BriefSourceFailure,
    BriefSourceManifest,
    BriefSourcePlanView,
    BriefSourceRequest,
    BriefSourceResult,
    SelectedBriefSource,
)
from pinboard.application.brief_sources import (
    BriefSourceSelector,
    plan_brief_sources,
    render_brief_source_batch,
    select_brief_source_bytes,
)
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import read_operations, server
from tests.native_support import call_native_tool, native_tools
from tests.support import JsonObject, JsonValue

DELIVERY = brief_sources.BriefSourceDelivery(32_000, read_operations._measure_brief_source_batch)


def expect_brief_source_success[T](result: BriefSourceResult[T]) -> T:
    if isinstance(result, BriefSourceFailure):
        raise AssertionError(str(result))
    return result


def expect_brief_source_failure[T](result: BriefSourceResult[T], code: BriefSourceErrorCode) -> BriefSourceFailure:
    if not isinstance(result, BriefSourceFailure):
        raise AssertionError(f"Expected {code.value}, received success: {result!r}")
    if result.code != code:
        raise AssertionError(f"Expected {code.value}, received {result.code.value}: {result.message}")
    return result


def source_selector(project: Path) -> BriefSourceSelector:
    return partial(select_checkout_brief_source, project)


class BriefSourcesTest(unittest.TestCase):
    def sources(self, project: Path, operation: str, **fields: JsonValue) -> JsonObject:
        return call_native_tool(
            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL if operation == "plan-to-file" else server.BRIEF_SOURCES_TOOL,
            {
                "request": {
                    "project_root": str(project.resolve()),
                    "work_root": str(project.resolve() / "absent-state"),
                    "operation": operation,
                    **fields,
                }
            },
        )

    def manifest_value(self, *sources: BriefSourceRequest) -> JsonObject:
        return {
            "schema": "pinboard-brief-sources/v1",
            "sources": [
                {"authority_id": source.authority_id, "selector": source.selector, "families": list(source.families)}
                for source in sources
            ],
        }

    def manifest(self, *sources: BriefSourceRequest) -> BriefSourceManifest:
        return BriefSourceManifest(schema="pinboard-brief-sources/v1", sources=sources)

    def run_git(self, cwd: Path, *arguments: str) -> None:
        subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True)

    def test_application_plans_from_an_injected_byte_capability(self) -> None:
        selections: list[tuple[AuthoritySelector, bool]] = []

        def select_source(selector: AuthoritySelector, require_utf8: bool) -> BriefSourceResult[SelectedBriefSource]:
            selections.append((selector, require_utf8))
            return select_brief_source_bytes(selector, b"# Authority\n\nReviewed.\n", require_utf8)

        plan = expect_brief_source_success(
            plan_brief_sources(
                None,
                select_source,
                self.manifest(BriefSourceRequest("authority", "authority.md", ("contract",))),
                500,
                delivery=DELIVERY,
            )
        )

        rendered = expect_brief_source_success(
            render_brief_source_batch(
                select_source,
                plan,
                0,
                delivery=DELIVERY,
            )
        )

        self.assertEqual(2, len(selections))
        self.assertTrue(selections[0][1])
        self.assertEqual("authority.md", str(selections[0][0].relative_path))
        self.assertIn(b"# Authority\n\nReviewed.\n", rendered)

    def test_manifest_boundary_rejects_unknown_fields_duplicates_and_unsafe_selectors(self) -> None:
        cases = (
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a","selector":"a.md","families":["contract"],"extra":true}]}',
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a","selector":"a.md","families":["contract"]},{"authority_id":"a","selector":"b.md","families":["acceptance"]}]}',
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a","selector":"../a.md","families":["contract"]}]}',
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a","selector":"a.md","families":[]}]}',
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a\\n","selector":"a.md","families":["contract"]}]}',
            b'{"schema":"pinboard-brief-sources/v1","sources":[{"authority_id":"a","selector":"a.md\\n","families":["contract"]}]}',
        )

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            for raw in cases:
                with self.subTest(raw=raw):
                    manifest: JsonObject = json.loads(raw)
                    rejected = self.sources(
                        project,
                        "plan",
                        manifest=manifest,
                        max_batch_bytes=128,
                    )
                    self.assertEqual("BRIEF_SOURCES_REQUEST_INVALID", rejected["code"])
                    self.assertFalse(rejected["state_changed"])

    def test_plan_normalizes_heading_bytes_and_batches_every_selected_byte_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "architecture.md").write_bytes(
                b"# Architecture\r\n\r\n## Contract\r\n\r\nSelected.\r\n\r\n## Sibling\r\nExcluded.\r\n"
            )
            (project / "acceptance.txt").write_bytes(b"first line\nsecond line\n")
            plan = expect_brief_source_success(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    self.manifest(
                        BriefSourceRequest("architecture", "architecture.md#Contract", ("contract",)),
                        BriefSourceRequest("acceptance", "acceptance.txt", ("acceptance",)),
                    ),
                    max_batch_bytes=400,
                    delivery=DELIVERY,
                )
            )

            rendered_batches = tuple(
                (
                    batch,
                    expect_brief_source_success(
                        render_brief_source_batch(
                            source_selector(project),
                            plan,
                            batch.index,
                            delivery=DELIVERY,
                        )
                    ),
                )
                for batch in plan.batches
            )
            rendered = b"".join(content for _batch, content in rendered_batches)

        selected = b"## Contract\n\nSelected.\n\n"
        self.assertIn(selected, rendered)
        self.assertEqual(hashlib.sha256(selected).hexdigest(), plan.sources[0].selected_sha256)
        self.assertEqual((3, 6), (plan.sources[0].start_line, plan.sources[0].end_line))
        self.assertIn(b"first line\nsecond line\n", rendered)
        self.assertFalse(hasattr(plan.sources[0].segments[0], "content"))
        self.assertTrue(all(batch.content_byte_count <= 400 for batch in plan.batches))
        self.assertTrue(
            all(
                len(
                    msgspec.json.encode(
                        brief_sources.brief_source_batch_payload(batch.index, batch.content_byte_count, content)
                    )
                )
                <= 400
                for batch, content in rendered_batches
            )
        )
        self.assertTrue(all(len(content) == batch.estimated_rendered_byte_count for batch, content in rendered_batches))
        self.assertEqual(tuple(range(len(plan.batches))), tuple(batch.index for batch in plan.batches))

    def test_native_decimal_batch_indexes_preserve_all_content_within_the_exact_ceiling(self) -> None:  # noqa: PLR0915 - one SDK paging journey across two isolated source cases
        async def call(client: Client, tool: str, arguments: JsonObject) -> JsonObject:
            result = await client.call_tool(tool, arguments)
            assert isinstance(result.structured_content, dict)
            assert not result.is_error
            content: JsonObject = result.structured_content
            return content

        async def check_paging() -> None:  # noqa: PLR0915 - retain the complete paging and rejection checks per session
            for label, contents in (
                ("observed", (b"x" * 100 + b"\n",) * 120),
                (
                    "mixed",
                    (
                        b"x" * 206 + b"\n",
                        (b"x" * 100 + b"\n") * 120,
                        ('quote=" slash=\\ tab=\t control=\x01 音🎛é\n' * 4).encode() * 10,
                        b"final without newline",
                        b"",
                    ),
                ),
            ):
                with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                    project = Path(directory)
                    self.run_git(project, "init", "--quiet")
                    # Keep the reproduced source framing; the mixed case adds later independent sources.
                    selected = (b"".join(contents),) if label == "observed" else contents
                    requests: list[BriefSourceRequest] = []
                    for index, content in enumerate(selected):
                        name = ("source", "second", "third0", "fourth", "empty0")[index]
                        (project / f"{name}.md").write_bytes(content)
                        requests.append(BriefSourceRequest(name, f"{name}.md", ("contract",)))
                    roots: JsonObject = {
                        "project_root": str(project.resolve()),
                        "work_root": str(project / "absent-state"),
                    }
                    plan_path = project / "plan.json"
                    executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
                    transport = server.create_server(
                        executor, mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256)
                    )

                    try:
                        async with Client(transport) as client:
                            receipt = await call(
                                client,
                                server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
                                {
                                    "request": {
                                        **roots,
                                        "operation": "plan-to-file",
                                        "manifest": self.manifest_value(*requests),
                                        "max_batch_bytes": 500,
                                        "destination": str(plan_path),
                                    }
                                },
                            )
                            self.assertEqual("pinboard-brief-source-plan-output/v1", receipt["schema"])
                            plan = msgspec.json.decode(plan_path.read_bytes(), type=BriefSourcePlanView)
                            self.assertGreater(len(plan.batches), 100)
                            reconstructed = {request.authority_id: bytearray() for request in requests}
                            seen_segments: list[tuple[str, int]] = []
                            for batch in plan.batches:
                                emitted = await call(
                                    client,
                                    server.BRIEF_SOURCES_TOOL,
                                    {
                                        "request": {
                                            **roots,
                                            "operation": "emit-file",
                                            "plan_path": str(plan_path),
                                            "batch_index": batch.index,
                                        }
                                    },
                                )
                                payload_size = len(msgspec.json.encode(emitted))
                                self.assertEqual(payload_size, emitted["presented_byte_count"])
                                self.assertLessEqual(payload_size, 500)
                                if label == "mixed" and batch.index == 0:
                                    self.assertEqual(500, payload_size)
                                rendered = emitted["text"]
                                assert isinstance(rendered, str)
                                remaining = rendered.encode()
                                for segment in batch.segments:
                                    header, remaining = remaining.split(b"\n", 1)
                                    self.assertIn(f"authority={segment.authority_id} ".encode(), header)
                                    content = remaining[: segment.content_byte_count]
                                    reconstructed[segment.authority_id].extend(content)
                                    seen_segments.append((segment.authority_id, segment.index))
                                    remaining = remaining[segment.content_byte_count :]
                                    if content and not segment.ends_with_newline:
                                        self.assertTrue(remaining.startswith(b"\n"))
                                        remaining = remaining[1:]
                                    footer, remaining = remaining.split(b"\n", 1)
                                    self.assertEqual(
                                        f"===== END BRIEF SOURCE authority={segment.authority_id} segment={segment.index} =====".encode(),
                                        footer,
                                    )
                                self.assertEqual(b"", remaining)
                            self.assertEqual(
                                [
                                    (source.authority_id, segment.index)
                                    for source in plan.sources
                                    for segment in source.segments
                                ],
                                seen_segments,
                            )
                            self.assertEqual(
                                list(selected), [bytes(reconstructed[request.authority_id]) for request in requests]
                            )
                            (project / "source.md").write_bytes(b"x" * 207 + b"\n")
                            oversized = await call(
                                client,
                                server.BRIEF_SOURCES_TOOL,
                                {
                                    "request": {
                                        **roots,
                                        "operation": "plan",
                                        "manifest": self.manifest_value(requests[0]),
                                        "max_batch_bytes": 500,
                                    }
                                },
                            )
                            self.assertEqual(BriefSourceErrorCode.LINE_TOO_LARGE.value, oversized["code"])
                            self.assertIn("501 payload bytes; max_batch_bytes is 500", str(oversized["message"]))
                            changed = await call(
                                client,
                                server.BRIEF_SOURCES_TOOL,
                                {
                                    "request": {
                                        **roots,
                                        "operation": "emit-file",
                                        "plan_path": str(plan_path),
                                        "batch_index": 0,
                                    }
                                },
                            )
                            self.assertEqual(BriefSourceErrorCode.SOURCE_CHANGED.value, changed["code"])
                            self.assertFalse((project / "absent-state").exists())

                    finally:
                        executor.shutdown()

        asyncio.run(check_paging())

    def test_plan_rejects_overlap_non_utf8_oversized_lines_and_unknown_batches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "source.md").write_text("# Source\n\n## Contract\n\nSelected.\n", encoding="utf-8")
            overlapping = self.manifest(
                BriefSourceRequest("whole", "source.md", ("contract",)),
                BriefSourceRequest("section", "source.md#Contract", ("acceptance",)),
            )
            expect_brief_source_failure(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    overlapping,
                    max_batch_bytes=500,
                    delivery=DELIVERY,
                ),
                BriefSourceErrorCode.SELECTOR_OVERLAP,
            )

            (project / "binary.dat").write_bytes(b"\xff\xfe")
            expect_brief_source_failure(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    self.manifest(BriefSourceRequest("binary", "binary.dat", ("contract",))),
                    max_batch_bytes=500,
                    delivery=DELIVERY,
                ),
                BriefSourceErrorCode.SOURCE_NOT_UTF8,
            )

            expect_brief_source_failure(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    self.manifest(BriefSourceRequest("source", "source.md", ("contract",))),
                    max_batch_bytes=8,
                    delivery=DELIVERY,
                ),
                BriefSourceErrorCode.LINE_TOO_LARGE,
            )

            plan = expect_brief_source_success(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    self.manifest(BriefSourceRequest("source", "source.md", ("contract",))),
                    max_batch_bytes=500,
                    delivery=DELIVERY,
                )
            )
            expect_brief_source_failure(
                render_brief_source_batch(
                    source_selector(project),
                    plan,
                    1,
                    delivery=DELIVERY,
                ),
                BriefSourceErrorCode.BATCH_NOT_FOUND,
            )

            (project / "source.md").write_text("# Source\n\nChanged.\n", encoding="utf-8")
            expect_brief_source_failure(
                render_brief_source_batch(
                    source_selector(project),
                    plan,
                    0,
                    delivery=DELIVERY,
                ),
                BriefSourceErrorCode.SOURCE_CHANGED,
            )

    def test_line_interval_uses_heading_coordinates_and_original_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            source = project / "source.md"
            source.write_bytes("# A\r\nfirst\u2028# B\r\nfinal".encode())
            request = BriefSourceRequest("selected", "/lines/3-4:source.md", ("contract",))
            manifest = self.manifest_value(request)
            plan = self.sources(project, "plan", manifest=manifest, max_batch_bytes="host-profile")
            view = msgspec.convert(plan, type=BriefSourcePlanView, strict=True)
            selected = view.sources[0]
            raw = b"# B\r\nfinal"
            self.assertEqual((3, 4), (selected.start_line, selected.end_line))
            self.assertEqual(
                (len(raw), hashlib.sha256(raw).hexdigest()), (selected.selected_byte_count, selected.selected_sha256)
            )
            self.assertFalse(selected.segments[-1].ends_with_newline)
            emitted = self.sources(project, "emit", plan=plan, batch_index=0)
            self.assertIn(raw.decode(), str(emitted["text"]))

            for other, expected_range in (
                ("source.md", "1-3"),
                ("source.md#B", "3-4"),
                ("/lines/2-3:source.md", "2-3"),
            ):
                with self.subTest(other=other):
                    result = self.sources(
                        project,
                        "plan",
                        manifest=self.manifest_value(request, BriefSourceRequest("other", other, ("contract",))),
                        max_batch_bytes="host-profile",
                    )
                    self.assertEqual("BRIEF_SOURCE_SELECTOR_OVERLAP", result["code"], result)
                    self.assertIn("'selected' (lines 3-4)", str(result["message"]))
                    self.assertIn(f"'other' (lines {expected_range})", str(result["message"]))
            adjacent = self.sources(
                project,
                "plan",
                manifest=self.manifest_value(request, BriefSourceRequest("above", "source.md#A", ("contract",))),
                max_batch_bytes="host-profile",
            )
            self.assertIn("batches", adjacent)
            for interval in ("0-3", "3-2", "4-5"):
                with self.subTest(interval=interval):
                    rejected_manifest: JsonObject = {
                        "schema": "pinboard-brief-sources/v1",
                        "sources": [
                            {
                                "authority_id": "invalid",
                                "selector": f"/lines/{interval}:source.md",
                                "families": ["contract"],
                            }
                        ],
                    }
                    result = self.sources(project, "plan", manifest=rejected_manifest, max_batch_bytes="host-profile")
                    self.assertIn(interval, str(result["message"]))
                    self.assertEqual("unchanged", result["effect"])
            source.write_bytes("# A\r\nfirst\u2028# B\r\nother".encode())
            changed = self.sources(project, "emit", plan=plan, batch_index=0)
            self.assertEqual("BRIEF_SOURCE_CHANGED", changed["code"])

    def test_missing_heading_suggests_only_bounded_literal_titles_from_the_selected_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            source = project / "source.md"
            manifest = self.manifest_value(BriefSourceRequest("selected", "source.md#Deploymnt", ("contract",)))
            with native_tools() as native:
                arguments: JsonObject = {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(project / "absent-state"),
                        "operation": "plan",
                        "manifest": manifest,
                        "max_batch_bytes": "host-profile",
                    }
                }
                source.write_text("# Overview\n## Deployment\nBody text is private.\n", encoding="utf-8")
                available = native.call_advertised_tool(server.BRIEF_SOURCES_TOOL, arguments)
                self.assertEqual("BRIEF_SOURCE_SELECTOR_INVALID", available["code"])
                self.assertEqual("unchanged", available["effect"])
                self.assertIn("'Overview', 'Deployment'", str(available["message"]))
                self.assertNotIn("Body text is private.", str(available["message"]))

                headings = ["Deployment", *[f"Deployment {index} " + "界" * 100 for index in range(25)]]
                source.write_text("".join(f"## {heading}\n" for heading in headings), encoding="utf-8")
                closest = native.call_advertised_tool(server.BRIEF_SOURCES_TOOL, arguments)
                message = str(closest["message"])
                self.assertEqual("BRIEF_SOURCE_SELECTOR_INVALID", closest["code"])
                self.assertIn("Closest headings: 'Deployment',", message)
                self.assertLessEqual(message.count("'Deployment "), 4)
                self.assertLess(len(message.encode()), 500)

    def test_native_plans_and_emits_an_empty_selected_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            (project / "empty.md").write_bytes(b"")
            plan = self.sources(
                project,
                "plan",
                manifest=self.manifest_value(BriefSourceRequest("empty", "empty.md", ("contract",))),
                max_batch_bytes=24_000,
            )
            sources = plan["sources"]
            assert isinstance(sources, list) and isinstance(sources[0], dict)
            self.assertEqual((0, 0), (sources[0]["start_line"], sources[0]["end_line"]))
            emitted = self.sources(project, "emit", plan=plan, batch_index=0)
            self.assertIn("authority=empty selector=empty.md lines=0-0 segment=0", str(emitted["text"]))
            self.assertFalse((project / "absent-state").exists())

    def test_native_plan_to_file_preserves_canonical_bytes_compact_receipt_and_emission(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            requests: list[BriefSourceRequest] = []
            for index in range(16):
                name = f"source-{index:02}.md"
                size = 8_000 if index < 15 else 11_985
                full, last = divmod(size, 500)
                (project / name).write_bytes((b"x" * 499 + b"\n") * full + b"x" * last)
                requests.append(BriefSourceRequest(f"source-{index:02}", name, ("contract",)))
            manifest = self.manifest_value(*requests)
            rejected = self.sources(project, "plan", manifest=manifest, max_batch_bytes=24_000)
            self.assertEqual("BRIEF_SOURCE_PLAN_INVALID", rejected["code"])
            plan_path = project / "plan.json"
            receipt = self.sources(
                project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=str(plan_path)
            )
            saved_bytes = plan_path.read_bytes()
            plan: JsonObject = msgspec.json.decode(saved_bytes)
            valid = msgspec.json.decode(saved_bytes, type=BriefSourcePlanView, strict=True)
            canonical = msgspec.json.format(msgspec.json.encode(valid, order="sorted"), indent=2) + b"\n"
            self.assertEqual(canonical, saved_bytes)
            self.assertGreater(len(canonical), 512)
            self.assertLess(len(msgspec.json.encode(receipt)), 512)
            self.assertEqual("pinboard-brief-source-plan-output/v1", receipt["schema"])
            self.assertEqual(str(plan_path), receipt["destination"])
            self.assertTrue(receipt["created"])
            self.assertEqual(len(canonical), receipt["plan_byte_count"])
            self.assertEqual(hashlib.sha256(canonical).hexdigest(), receipt["plan_sha256"])
            sources, batches = plan["sources"], plan["batches"]
            assert isinstance(sources, list) and isinstance(batches, list)
            self.assertEqual(16, len(sources))
            self.assertGreater(len(batches), 6)
            self.assertEqual(
                131_985,
                sum(
                    source["selected_byte_count"]
                    for source in sources
                    if isinstance(source, dict) and isinstance(source["selected_byte_count"], int)
                ),
            )
            reused = self.sources(
                project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=str(plan_path)
            )
            self.assertEqual((False, "unchanged"), (reused["created"], reused["effect"]))
            emitted = self.sources(project, "emit-file", plan_path=str(plan_path), batch_index=0)
            self.assertIn("authority=source-00", str(emitted["text"]))
            (project / "source-00.md").write_bytes(b"changed\n")
            changed = self.sources(project, "emit-file", plan_path=str(plan_path), batch_index=0)
            self.assertEqual(BriefSourceErrorCode.SOURCE_CHANGED.value, changed["code"])
            self.assertFalse((project / "absent-state").exists())

    def test_plan_output_aftermath_follows_its_created_disposition(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            (project / "source.md").write_bytes(b"source\n")
            manifest = self.manifest_value(BriefSourceRequest("source", "source.md", ("contract",)))
            destination = str(project / "plan.json")
            created = self.sources(
                project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=destination
            )
            repeated = self.sources(
                project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=destination
            )
            self.assertEqual((True, "committed"), (created["created"], created["effect"]))
            self.assertEqual((False, "unchanged"), (repeated["created"], repeated["effect"]))

            async def advertised_plan_output() -> None:
                async with Client(native.server) as client:
                    for emitted in (created, repeated):
                        await client.session.validate_tool_result(
                            server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL, CallToolResult(content=[], structured_content=emitted)
                        )
                    for drift in (created | {"created": False}, repeated | {"created": True}):
                        with self.subTest(drift=drift), self.assertRaises(RuntimeError):
                            await client.session.validate_tool_result(
                                server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
                                CallToolResult(content=[], structured_content=drift),
                            )

            with native_tools() as native:
                asyncio.run(advertised_plan_output())

    def test_native_selected_output_collision_and_post_visibility_sync_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            (project / "source.md").write_bytes(b"source\n")
            manifest = self.manifest_value(BriefSourceRequest("source", "source.md", ("contract",)))
            occupied = project / "occupied.json"
            occupied.write_bytes(b"existing\n")
            collision = self.sources(
                project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=str(occupied)
            )
            self.assertEqual(
                ("FILE_ALREADY_EXISTS", "rejected", "correct-input", False, []),
                (
                    collision["code"],
                    collision["status"],
                    collision["retry"],
                    collision["state_changed"],
                    collision["changed_surfaces"],
                ),
            )
            self.assertEqual(b"existing\n", occupied.read_bytes())
            visible = project / "visible.json"
            with patch(
                "pinboard.adapters.files.file_io._sync_directory",
                side_effect=FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "controlled sync failure"),
            ):
                failure = self.sources(
                    project, "plan-to-file", manifest=manifest, max_batch_bytes=24_000, destination=str(visible)
                )
            self.assertTrue(visible.is_file())
            self.assertEqual(
                ("DIRECTORY_SYNC_FAILED", "committed-effect", "do-not-retry", True, ["selected-output"], str(visible)),
                (
                    failure["code"],
                    failure["status"],
                    failure["retry"],
                    failure["state_changed"],
                    failure["changed_surfaces"],
                    failure["destination"],
                ),
            )
            self.assertFalse((project / "absent-state").exists())

    def test_render_reads_only_sources_represented_in_the_selected_batch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            first = project / "first.md"
            second = project / "second.md"
            first.write_bytes(b"first\n")
            second.write_bytes(b"second\n")
            plan = expect_brief_source_success(
                plan_brief_sources(
                    None,
                    source_selector(project),
                    self.manifest(
                        BriefSourceRequest("first", first.name, ("contract",)),
                        BriefSourceRequest("second", second.name, ("acceptance",)),
                    ),
                    max_batch_bytes=350,
                    delivery=DELIVERY,
                )
            )
            read_paths: list[Path] = []
            original_read_bytes = Path.read_bytes

            def tracked_read_bytes(path: Path) -> bytes:
                read_paths.append(path)
                return original_read_bytes(path)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=tracked_read_bytes):
                rendered = expect_brief_source_success(
                    render_brief_source_batch(
                        source_selector(project),
                        plan,
                        0,
                        delivery=DELIVERY,
                    )
                )

        self.assertIn(b"authority=first", rendered)
        self.assertNotIn(b"authority=second", rendered)
        self.assertEqual([first], read_paths)

    def test_native_saved_emit_reads_only_the_plan_and_selected_batch_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            first, second = project / "first.md", project / "second.md"
            first.write_bytes(b"first\n")
            second.write_bytes(b"second\n")
            plan = self.sources(
                project,
                "plan",
                manifest=self.manifest_value(
                    BriefSourceRequest("first", first.name, ("contract",)),
                    BriefSourceRequest("second", second.name, ("acceptance",)),
                ),
                max_batch_bytes=350,
            )
            plan_path = project / "plan.json"
            plan_path.write_bytes(msgspec.json.encode(plan))
            before = {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
            paths: list[Path] = []
            original_read = Path.read_bytes

            def tracked(path: Path) -> bytes:
                paths.append(path)
                return original_read(path)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=tracked):
                emitted = self.sources(project, "emit-file", plan_path=str(plan_path), batch_index=0)
            self.assertIn("authority=first", str(emitted["text"]))
            self.assertNotIn("authority=second", str(emitted["text"]))
            self.assertEqual([plan_path, first.resolve()], paths)
            missing = self.sources(project, "emit-file", plan_path=str(plan_path), batch_index=100)
            self.assertEqual(BriefSourceErrorCode.BATCH_NOT_FOUND.value, missing["code"])
            after = {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
            self.assertEqual(before, after)
            self.assertFalse((project / "absent-state").exists())

    def test_native_saved_plan_rejects_inconsistent_segments_flags_and_rendered_sizes(self) -> None:  # noqa: PLR0915 - one independent native plan-integrity matrix
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            self.run_git(project, "init", "--quiet")
            (project / "source.md").write_bytes(b"first" * 20 + b"\n" + b"other" * 20 + b"\n" + b"third" * 20 + b"\n")
            original = self.sources(
                project,
                "plan",
                manifest=self.manifest_value(BriefSourceRequest("source", "source.md", ("contract",))),
                max_batch_bytes=450,
            )
            cases: list[tuple[str, JsonObject]] = []
            selector = deepcopy(original)
            batches = selector["batches"]
            assert isinstance(batches, list) and isinstance(batches[0], dict)
            segments = batches[0]["segments"]
            assert isinstance(segments, list) and isinstance(segments[0], dict)
            segments[0]["selector"] = "other.md"
            cases.append(("source-batch-disagreement", selector))
            for name, target_index, copied_index in (
                ("duplicate-and-gap", 1, 2),
                ("reordered", 0, 1),
                ("before-source", 0, None),
            ):
                plan = deepcopy(original)
                sources, batches = plan["sources"], plan["batches"]
                assert isinstance(sources, list) and isinstance(sources[0], dict) and isinstance(batches, list)
                source_segments = sources[0]["segments"]
                batch = batches[target_index]
                assert isinstance(source_segments, list) and isinstance(batch, dict)
                batch_segments = batch["segments"]
                assert isinstance(batch_segments, list)
                target, batch_target = source_segments[target_index], batch_segments[0]
                assert isinstance(target, dict) and isinstance(batch_target, dict)
                if copied_index is None:
                    target["start_line"] = target["end_line"] = 0
                    batch_target["start_line"] = batch_target["end_line"] = 0
                else:
                    copied = source_segments[copied_index]
                    assert isinstance(copied, dict)
                    for field in (
                        "start_line",
                        "end_line",
                        "content_byte_count",
                        "content_sha256",
                        "ends_with_newline",
                    ):
                        target[field] = batch_target[field] = copied[field]
                cases.append((name, plan))
            size = deepcopy(original)
            batches = size["batches"]
            assert isinstance(batches, list) and isinstance(batches[0], dict)
            count = batches[0]["estimated_rendered_byte_count"]
            assert isinstance(count, int)
            batches[0]["estimated_rendered_byte_count"] = count + 1
            cases.append(("false-rendered-size", size))
            (project / "heading.md").write_bytes(b"# Source\n\n## Contract\n\nBody.\n")
            for name, selector, whole_file in (
                ("heading-marked-whole", "heading.md#Contract", True),
                ("file-marked-section", "heading.md", False),
            ):
                plan = self.sources(
                    project,
                    "plan",
                    manifest=self.manifest_value(BriefSourceRequest("source", selector, ("contract",))),
                    max_batch_bytes=24_000,
                )
                sources = plan["sources"]
                assert isinstance(sources, list) and isinstance(sources[0], dict)
                sources[0]["whole_file"] = whole_file
                cases.append((name, plan))
            for name, plan in cases:
                with self.subTest(name=name):
                    path = project / f"invalid-{name}.json"
                    path.write_bytes(msgspec.json.encode(plan))
                    failure = self.sources(project, "emit-file", plan_path=str(path), batch_index=0)
                    self.assertEqual(BriefSourceErrorCode.PLAN_INVALID.value, failure["code"])
                    self.assertEqual(
                        ("rejected", False, []),
                        (failure["status"], failure["state_changed"], failure["changed_surfaces"]),
                    )
            self.assertFalse((project / "absent-state").exists())

    def test_native_reads_authority_bytes_from_the_selected_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, linked = root / "repository", root / "linked"
            repository.mkdir()
            self.run_git(repository, "init", "-b", "main")
            (repository / "authority.md").write_bytes(b"linked authority\n")
            self.run_git(repository, "add", "authority.md")
            self.run_git(
                repository, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "initial"
            )
            self.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
            (repository / "authority.md").write_bytes(b"dirty primary authority\n")
            plan = self.sources(
                linked,
                "plan",
                manifest=self.manifest_value(BriefSourceRequest("authority", "authority.md", ("contract",))),
                max_batch_bytes=24_000,
            )
            sources = plan["sources"]
            assert isinstance(sources, list) and isinstance(sources[0], dict)
            self.assertEqual(hashlib.sha256(b"linked authority\n").hexdigest(), sources[0]["selected_sha256"])
            emitted = self.sources(linked, "emit", plan=plan, batch_index=0)
            self.assertIn("linked authority", str(emitted["text"]))
            self.assertNotIn("dirty primary", str(emitted["text"]))


if __name__ == "__main__":
    unittest.main()
