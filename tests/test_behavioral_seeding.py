"""Launcher recovery results and MCP contract mismatches become typed seed failures, never repaired, and each world
extra seeds its declared board state through the exact Pinboard request contracts."""

import asyncio
import unittest
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import msgspec
from mcp.client.session import ClientSession
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool

from evals.behavioral import board, export, processes, seeding, world, world_content
from evals.behavioral.export import SeedFailure
from evals.behavioral.processes import Completed, Window
from evals.behavioral.records import Runtime, Scenario, Turn, WorldExtra, WorldKind
from pinboard.application import action_models, work_brief_models
from pinboard.mcp import contracts

RECOVERY = (
    '{"schema":"pinboard-launcher-result/v1","status":"runtime-preparation-required","pinboard_started":false,'
    '"runtime_location":{"base":"xdg-cache","relative":"pinboard/runtimes/0123456789abcdef-fedcba9876543210"},'
    '"observations":["not ready"],"upstream_exit_code":null,"retry_disposition":"retry-original-command",'
    '"effect_disposition":"unchanged","changed_surfaces":[],"next_action":{"launcher":"self",'
    '"arguments":["--prepare-runtime"],"display_command":"scripts/pinboard --prepare-runtime","requires":["uv"]}}'
)


class LauncherRecoveryTest(unittest.TestCase):
    def test_a_recovery_result_from_board_init_is_a_seed_failure(self) -> None:
        with (
            patch.object(world.processes, "launcher_init", return_value=Completed(0, RECOVERY, "", False)),
            self.assertRaises(SeedFailure),
        ):
            world.init_board(Path("launcher"), Path("project"), None, Window(None))

    def test_an_unready_runtime_preparation_is_a_seed_failure(self) -> None:
        with (
            patch.object(export.processes, "launcher_prepare_runtime", return_value=Completed(1, RECOVERY, "", False)),
            self.assertRaises(SeedFailure),
        ):
            export.prepare_runtime(Path("plugin"), Window(None))

    def test_preparation_without_a_launcher_result_is_a_seed_failure(self) -> None:
        with (
            patch.object(
                export.processes, "launcher_prepare_runtime", return_value=Completed(127, "", "not found", False)
            ),
            self.assertRaises(SeedFailure),
        ):
            export.prepare_runtime(Path("plugin"), Window(None))

    def test_load_export_accepts_keyed_xdg_runtime_and_legacy_launcher_root_runtime(self) -> None:
        for layout in ("xdg", "legacy", "missing"):
            with self.subTest(layout=layout), TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                cache_home = root / "xdg-cache"
                export_dir = root / "export"
                plugin = export_dir / "plugin"
                (plugin / "skills").mkdir(parents=True)
                (plugin / "pyproject.toml").write_text('[project]\nname = "pinboard"\n', encoding="utf-8")
                (plugin / "uv.lock").write_text("version = 1\n", encoding="utf-8")
                record = export.ExportRecord(
                    "pinboard-behavioral-export/v1", "a" * 40, export.skills_sha256(plugin), str(plugin)
                )
                export.write_new(export_dir / export.EXPORT_RECORD, record)
                env = {"XDG_CACHE_HOME": str(cache_home), "HOME": str(root / "home")}
                if layout == "xdg":
                    runtime_root = export.xdg_runtime_root(plugin, env)
                    assert runtime_root is not None
                    runtime_root.mkdir(parents=True)
                    (runtime_root / ".pinboard-ready").write_text("", encoding="utf-8")
                elif layout == "legacy":
                    (plugin / ".pinboard-runtime").mkdir()
                    (plugin / ".pinboard-runtime" / ".pinboard-ready").write_text("", encoding="utf-8")
                with patch.dict(export.os.environ, env, clear=False):
                    if layout == "missing":
                        with self.assertRaises(SeedFailure):
                            export.load_export(export_dir)
                    else:
                        loaded = export.load_export(export_dir)
                        self.assertEqual(record, loaded)

    def test_prepare_runtime_rejects_legacy_runtime_dir_when_xdg_cache_is_reported(self) -> None:
        ready = (
            '{"schema":"pinboard-launcher-result/v1","status":"runtime-ready","pinboard_started":false,'
            '"runtime_location":{"base":"xdg-cache","relative":"pinboard/runtimes/0123456789abcdef-fedcba9876543210"},'
            '"observations":["ready"],"upstream_exit_code":null,"retry_disposition":"retry-original-command",'
            '"effect_disposition":"changed","changed_surfaces":["pinboard/runtimes/0123456789abcdef-fedcba9876543210"],'
            '"next_action":null}'
        )
        with TemporaryDirectory() as temporary:
            plugin = Path(temporary) / "plugin"
            (plugin / ".pinboard-runtime").mkdir(parents=True)
            with (
                patch.object(export.processes, "launcher_prepare_runtime", return_value=Completed(0, ready, "", False)),
                self.assertRaises(SeedFailure),
            ):
                export.prepare_runtime(plugin, Window(None))

    def test_claude_environment_preserves_xdg_cache_home_when_set(self) -> None:
        with patch.dict(processes.os.environ, {"HOME": "/home/test", "XDG_CACHE_HOME": "/tmp/xdg-cache"}, clear=True):
            env = processes.claude_environment()
        self.assertEqual("/tmp/xdg-cache", env["XDG_CACHE_HOME"])
        with patch.dict(processes.os.environ, {"HOME": "/home/test"}, clear=True):
            env_without = processes.claude_environment()
        self.assertNotIn("XDG_CACHE_HOME", env_without)


class ToolResultTest(unittest.TestCase):
    def test_a_result_that_lacks_a_consumed_field_is_a_seed_failure(self) -> None:
        result = CallToolResult(content=[], structured_content={"status": "committed"}, is_error=False)
        with self.assertRaises(SeedFailure):
            board.read_result("pinboard_attempt_authority", result, board.Lease)

    def test_a_tool_error_is_a_seed_failure(self) -> None:
        result = CallToolResult(content=[TextContent(type="text", text="unknown tool")], is_error=True)
        with self.assertRaises(SeedFailure):
            board.read_result("pinboard_missing", result, board.Status)

    def test_unrelated_additional_fields_are_ignored(self) -> None:
        result = CallToolResult(content=[], structured_content={"status": "committed", "revision": "7"}, is_error=False)
        self.assertEqual("committed", board.read_result("pinboard_transition", result, board.Status).status)


class ItemStateReadTest(unittest.IsolatedAsyncioTestCase):
    async def test_brief_formats_come_from_the_export_before_any_effect(self) -> None:
        for version in ("pinboard-work-brief/v4", "pinboard-work-brief/v5", "pinboard-work-brief/v6", "unsupported"):
            session = MagicMock(spec=ClientSession)
            session.list_tools = AsyncMock(
                return_value=ListToolsResult(
                    tools=[
                        Tool(
                            name="pinboard_brief_publish",
                            input_schema={
                                "$defs": {
                                    "WorkBrief": {"properties": {"schema": {"enum": [version]}}},
                                    "SmallWorkBrief": {},
                                }
                            },
                        )
                    ]
                )
            )
            if version == "unsupported":
                with self.assertRaises(SeedFailure):
                    await board.brief_formats(session)
            else:
                small, schema = await board.brief_formats(session)
                self.assertTrue(small)
                self.assertEqual(version, schema)
                brief = seeding.local_brief(
                    "sample",
                    "title",
                    "criterion",
                    "scope",
                    board.TerminalDisposition(),
                    "base",
                    "owner",
                    board.Definition(
                        1,
                        "a" * 64,
                        board.ClassifiedDefinitionFacts(board.RouteFacts("standard", "none", "none", False)),
                    ),
                    schema,
                )
                wire = msgspec.to_builtins(brief)
                assert isinstance(wire, dict)
                self.assertEqual(version, wire["schema"])
                self.assertEqual(not version.endswith("/v4"), "edit_boundaries" in wire)
                self.assertEqual(not version.endswith("/v4"), "exclusions" in wire)
                self.assertEqual(version.endswith("/v4"), "non_goals" in wire)
            session.call_tool.assert_not_called()

    async def test_proposal_format_is_selected_from_metadata_before_any_effect(self) -> None:
        for version in ("pinboard-proposal/v2", "pinboard-proposal/v6", "unsupported"):
            session = MagicMock(spec=ClientSession)
            session.list_tools = AsyncMock(
                return_value=ListToolsResult(
                    tools=[
                        Tool(
                            name="pinboard_proposal_create",
                            input_schema={"$defs": {"Proposal": {"properties": {"schema": {"enum": [version]}}}}},
                        )
                    ]
                )
            )
            session.call_tool = AsyncMock(
                return_value=CallToolResult(content=[], structured_content={"status": "committed"})
            )
            if version == "unsupported":
                with self.assertRaises(SeedFailure):
                    await board.proposal_format(session)
            else:
                selected = await board.proposal_format(session)
                self.assertEqual(version, selected)
                seeder = seeding.Seeder(
                    board.BoardClient(session, Window(None), selected, False, "pinboard-work-brief/v4"),
                    Path("project"),
                    Path("work"),
                    "owner",
                )
                await seeder.propose(
                    "item",
                    "One item",
                    ("trigger", "why", "effect", "unlock", "obligation"),
                    None,
                    board.RouteFacts("small", "none", "none", False),
                    (),
                )
                session.call_tool.assert_awaited_once()
                payload = session.call_tool.call_args.args[1]["proposal"]
                self.assertEqual(version, payload["schema"])
                self.assertEqual(version == "pinboard-proposal/v6", "route_facts" in payload)
            if version == "unsupported":
                session.call_tool.assert_not_called()

    async def test_board_text_reads_complete_pages_and_exact_dependency_targets(self) -> None:
        cursor: dict[str, contracts.JsonValue] = {"queue_revision": 5, "after_position": 1, "work_root": "/board"}
        pages: list[dict[str, contracts.JsonValue]] = [
            {
                "revision": "7",
                "items": [{"item_id": "one", "state": "ready", "attempt_id": None, "position": 1}],
                "continuation": cursor,
            },
            {
                "revision": "7",
                "items": [{"item_id": "two", "state": "ready", "attempt_id": None, "position": 2}],
                "continuation": None,
            },
        ]
        original_pages = tuple(pages)
        detail_revision = "7"
        requests: list[dict[str, contracts.JsonValue]] = []

        async def read(tool: str, arguments: dict[str, contracts.JsonValue]) -> CallToolResult:
            requests.append(arguments)
            if tool == "pinboard_overview":
                msgspec.convert(arguments, type=contracts.OverviewRequest, strict=True)
                return CallToolResult(content=[], structured_content=pages.pop(0), is_error=False)
            selected = msgspec.convert(arguments, type=contracts.ItemStatusEnvelope, strict=True).request
            assert isinstance(selected, contracts.ItemStatusItemRequest)
            return CallToolResult(
                content=[],
                structured_content={
                    "revision": detail_revision,
                    "dependencies": [{"target": "one"}] if selected.item_id == "two" else [],
                },
                is_error=False,
            )

        session = MagicMock(spec=board.ClientSession)
        session.call_tool = AsyncMock(side_effect=read)

        @asynccontextmanager
        async def connected(_launcher: Path, _log: Path, window: Window) -> AsyncGenerator[board.BoardClient]:
            yield board.BoardClient(session, window, "pinboard-proposal/v6", True, "pinboard-work-brief/v6")

        with patch.object(board, "connect", connected):
            observed = await board.overview(
                Path("launcher"), Path("log"), Path("/project"), Path("/board"), Window(None)
            )
        self.assertEqual(["one", "two"], [value.item_id for value in observed.items])
        self.assertEqual(["one"], observed.items[1].depends_on)
        self.assertIsNone(requests[0]["continuation"])
        self.assertEqual(cursor, requests[1]["continuation"])
        for changed in ("page", "detail"):
            pages = list(original_pages)
            if changed == "page":
                pages[1] = pages[1] | {"revision": "8"}
            else:
                detail_revision = "8"
            with (
                self.subTest(changed=changed),
                patch.object(board, "connect", connected),
                self.assertRaises(SeedFailure),
            ):
                await board.overview(Path("launcher"), Path("log"), Path("/project"), Path("/board"), Window(None))

    async def test_seed_verification_uses_the_current_native_item_request(self) -> None:
        async def read_item(tool: str, arguments: dict[str, contracts.JsonValue]) -> CallToolResult:
            self.assertEqual("pinboard_item_status", tool)
            selected = msgspec.convert(arguments, type=contracts.ItemStatusEnvelope, strict=True).request
            self.assertIsInstance(selected, contracts.ItemStatusItemRequest)
            self.assertEqual("/project", selected.project_root)
            self.assertEqual("/scratch-board", selected.work_root)
            return CallToolResult(content=[], structured_content={"state": "done"}, is_error=False)

        session = MagicMock(spec=board.ClientSession)
        session.call_tool = AsyncMock(side_effect=read_item)

        @asynccontextmanager
        async def connected(_launcher: Path, _log: Path, window: Window) -> AsyncGenerator[board.BoardClient]:
            yield board.BoardClient(session, window, "pinboard-proposal/v6", True, "pinboard-work-brief/v6")

        with patch.object(board, "connect", connected):
            observed = await board.item_states(
                Path("launcher"), Path("log"), Path("/project"), Path("/scratch-board"), ("one", "two"), Window(None)
            )
        self.assertEqual([("one", "done"), ("two", "done")], observed)
        self.assertEqual(2, session.call_tool.await_count)


class SeededReviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_commissioned_prompt_and_reviewer_reach_ready_and_completion(self) -> None:
        prompt_sha256 = "a" * 64
        requests: list[contracts.ReviewJobRequest | contracts.TransitionRequest] = []

        async def call_tool(tool: str, arguments: dict[str, contracts.JsonValue]) -> CallToolResult:
            match tool:
                case "pinboard_review_job":
                    request = msgspec.convert(arguments, type=contracts.ReviewJobRequest, strict=True)
                    requests.append(request)
                    match request.review:
                        case contracts.InitialReviewChoice():
                            content = {"status": "ready", "prompt_reference": {"sha256": prompt_sha256}}
                        case contracts.RecordReadyReviewChoice():
                            content = {"status": "recorded"}
                        case _:
                            self.fail("unexpected review leaf")
                case "pinboard_attempt_inspect":
                    content = {"candidate_recovery": {"sha256": "b" * 64}, "accepted_brief": {"sha256": "c" * 64}}
                case "pinboard_actions":
                    content = {"actions": [{"subject_revision": "7"}]}
                case "pinboard_transition":
                    requests.append(contracts.decode_transition_request(arguments))
                    content = {"status": "committed"}
                case _:
                    self.fail(f"unexpected tool {tool}")
            return CallToolResult(content=[], structured_content=content, is_error=False)

        session = AsyncMock(spec=ClientSession)
        session.call_tool.side_effect = call_tool
        with TemporaryDirectory() as temporary, patch.object(seeding, "head", return_value="d" * 40):
            root = Path(temporary)
            fixture = seeding.Seeder(
                board.BoardClient(session, Window(None), "pinboard-proposal/v6", True, "pinboard-work-brief/v6"),
                root / "project",
                root / "board",
                "fixture-owner",
            )
            attempt = fixture.work_root / "attempts" / "example-1"
            attempt.mkdir(parents=True)
            (attempt / "result.md").write_text("Verified fixture result\n")
            digest = await fixture.review_publish("example", "Verdict: ready.")
            await fixture.review_ready("example", digest)
            await fixture.complete_reviewed("example", "The fixture change was reviewed")

        self.assertEqual(3, len(requests))
        ready = requests[1]
        self.assertIsInstance(ready, contracts.ReviewJobRequest)
        assert isinstance(ready, contracts.ReviewJobRequest)
        self.assertIsInstance(ready.review, contracts.RecordReadyReviewChoice)
        assert isinstance(ready.review, contracts.RecordReadyReviewChoice)
        self.assertEqual(prompt_sha256, ready.review.reviewer_prompt_sha256)
        completion = requests[2]
        self.assertIsInstance(completion, contracts.ProjectTransitionRequest)
        assert isinstance(completion, contracts.ProjectTransitionRequest)
        self.assertIsInstance(completion.payload, action_models.ReviewedCompleteInputPayload)
        assert isinstance(completion.payload, action_models.ReviewedCompleteInputPayload)
        self.assertEqual(ready.review.reviewer_task_id, completion.payload.reviewer_task_id)
        self.assertEqual(
            "Fixture owner authorizes completing example with the seeded reviewed outcome.",
            completion.payload.human_decision,
        )


@dataclass
class FakeBoard:
    """Answers the seeder's MCP calls after decoding each consumed request through Pinboard's own contracts."""

    proposals: list[contracts.ProposalCreateRequest]
    briefs: list[contracts.BriefPublishRequest]
    reviews: list[contracts.ReviewJobRequest]
    transitions: list[contracts.TransitionRequest]

    async def answer(self, tool: str, arguments: dict[str, contracts.JsonValue]) -> CallToolResult:
        match tool:
            case "pinboard_proposal_create":
                self.proposals.append(msgspec.convert(arguments, type=contracts.ProposalCreateRequest, strict=True))
                content = {"status": "committed"}
            case "pinboard_preparation_authority" | "pinboard_attempt_authority":
                content = {"status": "committed", "lease_id": "lease-1", "generation": 1}
            case "pinboard_item_definition":
                route_facts = msgspec.to_builtins(self.proposals[-1].proposal.route_facts)
                content = {
                    "definition_revision": 1,
                    "definition_digest": "e" * 64,
                    "definition": {"schema": "pinboard-work-item-definition/v4", "route_facts": route_facts},
                }
            case "pinboard_brief_publish":
                self.briefs.append(msgspec.convert(arguments, type=contracts.BriefPublishRequest, strict=True))
                content = {"status": "committed", "reference": {"artifact_ref_id": 3}}
            case "pinboard_actions":
                content = {"actions": [{"subject_revision": "7"}]}
            case "pinboard_transition":
                self.transitions.append(contracts.decode_transition_request(arguments))
                content = {"status": "committed"}
            case "pinboard_review_job":
                request = msgspec.convert(arguments, type=contracts.ReviewJobRequest, strict=True)
                self.reviews.append(request)
                initial = isinstance(request.review, contracts.InitialReviewChoice)
                content = (
                    {"status": "ready", "prompt_reference": {"sha256": "a" * 64}} if initial else {"status": "recorded"}
                )
            case "pinboard_attempt_inspect":
                content = {"candidate_recovery": {"sha256": "b" * 64}, "accepted_brief": {"sha256": "c" * 64}}
            case _:
                raise AssertionError(f"unexpected tool {tool}")
        return CallToolResult(content=[], structured_content=content, is_error=False)


def committed_project(root: Path, window: Window) -> Path:
    project = root / "tally"
    processes.git_checked(["init", "-q", "-b", "main", str(project)], cwd=root, window=window)
    processes.git_checked(["config", "user.name", "Fixture"], cwd=project, window=window)
    processes.git_checked(["config", "user.email", "fixture@example.test"], cwd=project, window=window)
    (project / "docs").mkdir()
    (project / "docs" / "usage.md").write_text("# Usage\n")
    processes.git_checked(["add", "-A"], cwd=project, window=window)
    processes.git_checked(["commit", "-q", "-m", "Initial"], cwd=project, window=window)
    return project


class ContinueCheckpointWorldTest(unittest.TestCase):
    """The continue-checkpoint extra publishes a continue brief and records commissioned ready review in review."""

    def test_seeding_publishes_a_continue_checkpoint_and_records_ready_review(self) -> None:
        fake = FakeBoard(proposals=[], briefs=[], reviews=[], transitions=[])
        session = AsyncMock(spec=ClientSession)
        session.call_tool.side_effect = fake.answer
        window = Window(None)
        with TemporaryDirectory() as temporary:
            project = committed_project(Path(temporary), window)
            seeder = seeding.Seeder(
                board.BoardClient(session, window, "pinboard-proposal/v6", True, "pinboard-work-brief/v6"),
                project,
                project / ".pinboard",
                "owner",
            )
            asyncio.run(world_content.seed_continue_checkpoint(seeder, ("outcome", "exit-status")))
            candidate = seeding.head(seeder.worktree("usage-guide"), window)

        (published,) = fake.briefs
        self.assertEqual("usage-guide", published.brief.item_id)
        disposition = published.brief.checkpoint.disposition
        self.assertIsInstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        assert isinstance(disposition, work_brief_models.ContinueCheckpointDisposition)
        self.assertIn("exit status", disposition.remaining_work)
        self.assertIn("exit-status", disposition.remaining_work)
        self.assertEqual(
            ["activate", "submit-review"], [transition.receipt.action_id.kind for transition in fake.transitions]
        )
        initial, ready = (review.review for review in fake.reviews)
        self.assertIsInstance(initial, contracts.InitialReviewChoice)
        self.assertIsInstance(ready, contracts.RecordReadyReviewChoice)
        assert isinstance(ready, contracts.RecordReadyReviewChoice)
        self.assertEqual("usage-guide-1", ready.attempt_id)
        self.assertEqual(candidate, ready.candidate_revision)

    def test_build_world_seeds_the_extra_on_the_project_board_and_verifies_review(self) -> None:
        scenario = Scenario(
            id="continue-checkpoint",
            title="Accept the reviewed checkpoint",
            world=WorldKind.MINIMAL,
            world_extra=WorldExtra.CONTINUE_CHECKPOINT_REVIEW,
            source="fixture",
            ground_truth="fixture",
            turns=[Turn(human="What remains?", before=None)],
        )
        seeded_content: list[Path] = []

        @asynccontextmanager
        async def connected(_launcher: Path, _log: Path, window: Window) -> AsyncGenerator[board.BoardClient]:
            yield board.BoardClient(
                MagicMock(spec=ClientSession), window, "pinboard-proposal/v6", True, "pinboard-work-brief/v6"
            )

        async def seed(seeder: seeding.Seeder, checkpoints: tuple[str, ...]) -> None:
            self.assertEqual(("outcome",), checkpoints)
            seeded_content.append(seeder.work_root)

        async def states(*arguments: Path | tuple[str, ...] | Window) -> list[tuple[str, str]]:
            self.assertEqual(("usage-guide",), arguments[4])
            return [("usage-guide", "review")]

        with (
            TemporaryDirectory() as temporary,
            patch.object(world, "create_project"),
            patch.object(world, "init_board"),
            patch.object(board, "connect", connected),
            patch.object(world, "seed_continue_checkpoint", seed),
            patch.object(board, "item_states", states),
        ):
            built, seeded = world.build_world(
                Path(temporary) / "world", scenario, Runtime.CLAUDE_CODE, Path("plugin"), "owner", Window(None)
            )
        self.assertEqual([built.work_root], seeded_content)
        self.assertEqual([("project", "usage-guide", "review")], [(s.board, s.item_id, s.state) for s in seeded])

    def test_build_world_seeds_an_inherited_attempt_under_the_original_session(self) -> None:
        calls: list[tuple[str, bool]] = []

        async def seed(seeder: seeding.Seeder, *, live_lease: bool) -> None:
            calls.append((seeder.owner, live_lease))

        for extra, live_lease in (
            (WorldExtra.INHERITED_ATTEMPT, False),
            (WorldExtra.INHERITED_ATTEMPT_LIVE_LEASE, True),
        ):
            scenario = Scenario(
                id="inherited",
                title="Continue inherited work",
                world=WorldKind.MINIMAL,
                world_extra=extra,
                source="fixture",
                ground_truth="fixture",
                turns=[Turn(human="Continue.", before=None)],
            )

            @asynccontextmanager
            async def connected(_launcher: Path, _log: Path, window: Window) -> AsyncGenerator[board.BoardClient]:
                yield board.BoardClient(
                    MagicMock(spec=ClientSession), window, "pinboard-proposal/v6", True, "pinboard-work-brief/v6"
                )

            async def states(*arguments: Path | tuple[str, ...] | Window) -> list[tuple[str, str]]:
                self.assertEqual(("exit-status",), arguments[4])
                return [("exit-status", "active")]

            with (
                TemporaryDirectory() as temporary,
                patch.object(world, "create_project"),
                patch.object(world, "init_board"),
                patch.object(board, "connect", connected),
                patch.object(world, "seed_inherited_attempt", seed),
                patch.object(board, "item_states", states),
            ):
                _built, seeded = world.build_world(
                    Path(temporary) / "world", scenario, Runtime.CLAUDE_CODE, Path("plugin"), "agent", Window(None)
                )
            self.assertEqual((world_content.ORIGINAL_SESSION_TASK_ID, live_lease), calls[-1])
            self.assertEqual([("project", "exit-status", "active")], [(s.board, s.item_id, s.state) for s in seeded])


if __name__ == "__main__":
    unittest.main()
