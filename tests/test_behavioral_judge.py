"""Blind Codex judgments under a disposable fake login. No CLI process starts."""

import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import msgspec

from evals.behavioral import (
    cli,
    codex_driver,
    credentials,
    investigation_trials,
    oneshot,
    processes,
    scoring,
    spend,
    substance,
)
from evals.behavioral.layout import Layout
from evals.behavioral.records import AssessmentFailure, CodexAccounting, RunKey, ScoringFailure
from tests.test_behavioral_spend import record_run

CONTEXT = msgspec.json.encode(
    [
        {
            "type": "message",
            "content": [
                {"type": "input_text", "text": "`sandbox_mode` is `read-only`. Approval policy is currently never."}
            ],
        }
    ]
).decode()
USAGE = codex_driver.Usage(120, 50, 5, 20, 10)
EVENTS = "\n".join(
    msgspec.json.encode(row).decode()
    for row in [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "verdict"}},
        {"type": "turn.completed", "usage": USAGE},
    ]
)
ROLLOUT = "\n".join(
    msgspec.json.encode(row).decode()
    for row in [
        {"type": "turn_context", "payload": {"turn_id": "turn", "model": "gpt-6-sol"}},
        {
            "type": "token_usage_record",
            "payload": {"thread_id": "thread", "response_id": "reply", "turn_id": "turn", "thread_token_usage": USAGE},
        },
    ]
)


class CodexJudgeTests(unittest.TestCase):
    def test_judges_share_a_priced_keyless_route_and_settle_the_login(self) -> None:
        for verb in ("score", "assess"):
            command = cli.decode([verb, "--out", "out", "--cap-usd", "10", "--model", "gpt-6-sol"])
            assert isinstance(command, cli.Score | cli.Assess)
            with tempfile.TemporaryDirectory() as root:
                login = Path(root) / "auth.json"
                login.write_text('{"token":"private-value-never-in-evidence"}')
                with (
                    patch.object(credentials, "default_source", return_value=login),
                    patch.object(tempfile, "gettempdir", return_value=root),
                    patch.dict(os.environ, {"OPENAI_API_KEY": "fake", "CODEX_API_KEY": "fake"}),
                    patch.object(
                        processes,
                        "run_tool",
                        side_effect=[
                            processes.Completed(0, CONTEXT, "", False),
                            processes.Completed(0, "[]", "", False),
                            processes.Completed(0, EVENTS, "", False),
                        ],
                    ) as run,
                    patch.object(codex_driver, "rollout_text", return_value=ROLLOUT),
                ):
                    answer = oneshot.ask("blind input", command.model, processes.Window(None))
                self.assertEqual("verdict", answer.text, answer.problem)
                self.assertEqual(codex_driver.turn_cost(command.model, USAGE), answer.cost_usd)
                self.assertEqual(3, run.call_count)
                for call in run.call_args_list:
                    self.assertIs(processes.Tool.CODEX, call.args[0])
                    env = call.kwargs["environment"]
                    self.assertFalse({"OPENAI_API_KEY", "CODEX_API_KEY"} & env.keys())
                    self.assertFalse(Path(env["CODEX_HOME"]).exists())
                    self.assertFalse(call.kwargs["cwd"].exists())
                self.assertEqual("blind input", run.call_args.kwargs["stdin"])
                self.assertNotIn("private-value", answer.stdout)

    def test_visible_instructions_servers_or_nested_file_tools_fail_preflight(self) -> None:
        for context, servers in (
            (CONTEXT, '[{"name":"pinboard"}]'),
            (CONTEXT.replace("Approval", "# AGENTS.md instructions for /tmp\\nApproval"), "[]"),
            (
                CONTEXT[:-1]
                + ',{"type":"additional_tools","tools":[{"name":"functions","tools":[{"name":"exec","description":"declare const tools: {view_image}"}]}]}]',
                "[]",
            ),
        ):
            self.assertFalse(oneshot.isolated_context(context, servers))

    def test_any_tool_attempt_invalidates_the_verdict_but_preserves_usage(self) -> None:
        for stream, rollout in (
            ('{"type":"item.started","item":{"type":"command_execution"}}\n' + EVENTS, ROLLOUT),
            (EVENTS, ROLLOUT + '\n{"type":"response_item","payload":{"type":"custom_tool_call"}}'),
            (EVENTS, ROLLOUT + '\n{"type":"event_msg","payload":{"type":"mcp_tool_call_begin"}}'),
        ):
            answer = oneshot.codex_answer(
                oneshot.CodexEvidence("", CONTEXT, "[]", stream, rollout), processes.Completed(0, stream, "", False)
            )
            self.assertIsNone(answer.text)
            self.assertIsNotNone(answer.problem)
            self.assertEqual(codex_driver.turn_cost("gpt-6-sol", USAGE), answer.cost_usd)

    def test_partial_tool_invocation_keeps_known_cost_and_blocks_more_spending(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            layout = Layout(Path(root))
            directory = layout.score_directory("label")
            directory.mkdir(parents=True)
            partial = (
                ROLLOUT + '\n{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"McpToolCall"}}}'
            )
            self.assertFalse(oneshot.tool_free(EVENTS, partial))
            answer = oneshot.codex_answer(
                oneshot.CodexEvidence("", CONTEXT, "[]", "", partial), processes.Completed(1, "", "", True)
            )
            self.assertIsNone(answer.cost_usd)
            self.assertIsNone(answer.text)
            oneshot.record_partial(directory, answer.stdout)
            self.assertTrue(spend.main_usage_unknown(layout))
            self.assertEqual(codex_driver.turn_cost("gpt-6-sol", USAGE), spend.total(spend.items(layout)))

    def test_interruption_captures_the_rollout_before_disposal(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "login"
            source.write_text("{}")
            with (
                patch.object(tempfile, "gettempdir", return_value=root),
                patch.object(credentials, "default_source", return_value=source),
                patch.object(
                    processes,
                    "run_tool",
                    side_effect=[
                        processes.Completed(0, CONTEXT, "", False),
                        processes.Completed(0, "[]", "", False),
                        processes.ProcessIncomplete(b"", b"", RuntimeError("interrupted")),
                    ],
                ),
                patch.object(codex_driver, "rollout_text", return_value=ROLLOUT),
                self.assertRaises(processes.ProcessIncomplete) as caught,
            ):
                oneshot.ask("prompt", "gpt-6-sol", processes.Window(None))
            self.assertEqual(ROLLOUT, msgspec.json.decode(caught.exception.stdout, type=oneshot.CodexEvidence).rollout)

    def test_post_process_failures_preserve_sanitized_usage_and_stop_both_judges(self) -> None:
        secret = "private-value-never-in-evidence"
        model = oneshot.CODEX_JUDGE
        cases = (
            ("scorer", "settle", False),
            ("assessor", "settle", False),
            ("scorer", "settle", True),
            ("scorer", "login", False),
            ("assessor", "rollout", False),
            ("assessor", "login", True),
            ("scorer", "raw", False),
            ("assessor", "raw", False),
            ("scorer", "rollout-only", True),
            ("assessor", "rollout-only", True),
        )
        read_bytes = Path.read_bytes
        write_text = Path.write_text

        def unwritable_raw(path: Path, text: str) -> int:
            if path.name == "raw.json":
                raise OSError("raw evidence unavailable")
            return write_text(path, text)

        def unreadable_login(path: Path) -> bytes:
            if path.name == credentials.AUTH_FILE:
                raise OSError(secret)
            return read_bytes(path)

        for owner, failure, interrupted in cases:
            with (
                self.subTest(owner=owner, failure=failure, interrupted=interrupted),
                tempfile.TemporaryDirectory() as root,
            ):
                login = Path(root) / "login"
                login.write_bytes(msgspec.json.encode({"token": secret}))
                layout = Layout(Path(root) / "output")
                key = RunKey(scenario_id="s14-motivating-replay", variant="candidate", index=1)
                record_run(layout, key, [0.0])
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                events = "" if failure == "rollout-only" else EVENTS.replace("verdict", secret)
                rollout = ROLLOUT.replace('"thread"', f'"{secret}"')
                with (
                    patch.object(tempfile, "gettempdir", return_value=root),
                    patch.object(credentials, "default_source", return_value=login),
                    patch.object(
                        Path, "read_bytes", unreadable_login if failure in ("login", "rollout-only") else read_bytes
                    ),
                    patch.object(Path, "write_text", unwritable_raw if failure == "raw" else write_text),
                    patch.object(
                        credentials,
                        "settle",
                        side_effect=OSError(secret) if failure in ("settle", "raw") else credentials.settle,
                    ),
                    patch.object(
                        processes,
                        "run_tool",
                        side_effect=[
                            processes.Completed(0, CONTEXT, "", False),
                            processes.Completed(0, "[]", "", False),
                            processes.ProcessIncomplete(events.encode(), b"", RuntimeError("interrupted"))
                            if interrupted
                            else processes.Completed(0, events, "", False),
                        ],
                    ),
                    patch.object(
                        codex_driver,
                        "rollout_text",
                        return_value=rollout,
                        side_effect=OSError(secret) if failure == "rollout" else None,
                    ),
                    self.assertRaises(processes.ProcessIncomplete) as caught,
                ):
                    if owner == "scorer":
                        scoring.ScoringRun(layout, budget, model).score(next(layout.scorer_inputs()))
                    else:
                        substance.assess_run(
                            next(layout.run_records()), layout.assessment_directory(key), budget.window, model
                        )
                self.assertNotIn(secret, str(caught.exception))
                saved = Layout(layout.root)
                if owner == "scorer":
                    self.assertIsInstance(next(saved.scorer_sessions()).outcome, ScoringFailure)
                    self.assertFalse(list(saved.root.rglob("score.json")))
                else:
                    self.assertIsInstance(next(saved.assessments()).outcome, AssessmentFailure)
                self.assertNotIn(secret, caught.exception.stdout)
                if failure == "raw":
                    self.assertFalse(list(saved.root.rglob("raw.json")))
                    raw = caught.exception.stdout
                else:
                    raw = next(saved.root.rglob("raw.json")).read_text()
                self.assertNotIn(secret, raw)
                if failure in ("settle", "raw"):
                    self.assertIn(credentials.LOGIN_PLACEHOLDER, raw)
                else:
                    evidence = msgspec.json.decode(raw, type=CodexAccounting)
                    self.assertFalse(evidence.main_usage_complete)
                    self.assertEqual([], evidence.reviewer_usage)
                    self.assertNotIn("agent_message", raw)
                    self.assertNotIn("rollout", raw)
                self.assertEqual(codex_driver.turn_cost(model, USAGE), spend.total(spend.items(saved)))
                self.assertTrue(spend.main_usage_unknown(saved))
                self.assertIsNone(budget.reserve(spend.Category.SCORER))

    def test_missing_final_judge_record_stops_admission_after_restart(self) -> None:
        for owner in ("scorer", "assessor"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as root:
                layout = Layout(Path(root))
                key = RunKey("s14-motivating-replay", "candidate", 1)
                record_run(layout, key, [0.0])
                budget = spend.Budget(layout, 120, processes.Window(None), True)
                with (
                    patch.object(oneshot, "ask", side_effect=processes.ProcessIncomplete(b"", b"", OSError())),
                    patch.object(
                        scoring if owner == "scorer" else substance, "write_new", side_effect=OSError("disk full")
                    ),
                    self.assertRaisesRegex(OSError, "disk full"),
                ):
                    if owner == "scorer":
                        scoring.ScoringRun(layout, budget, oneshot.CODEX_JUDGE).score(next(layout.scorer_inputs()))
                    else:
                        substance.assess_run(
                            next(layout.run_records()),
                            layout.assessment_directory(key),
                            budget.window,
                            oneshot.CODEX_JUDGE,
                        )
                fresh = spend.Budget(Layout(layout.root), 120, processes.Window(None), True)
                self.assertTrue(spend.main_usage_unknown(fresh.layout))
                self.assertIsNone(fresh.reserve(spend.Category.SCORER))

    def test_missing_usage_is_never_free_or_scored(self) -> None:
        answer = oneshot.codex_answer(
            oneshot.CodexEvidence("", CONTEXT, "[]", EVENTS, ""), processes.Completed(0, EVENTS, "", False)
        )
        self.assertIsNone(answer.text)
        self.assertIsNone(answer.cost_usd)
        self.assertIsNotNone(answer.problem)

    def test_cli_scorer_model_reuses_canonical_check_and_assessors_default_to_opus_5_6(self) -> None:
        self.assertEqual("claude-opus-5-6", substance.ASSESSOR_MODEL)
        self.assertEqual("claude-opus-5-6", investigation_trials.ASSESSOR_MODEL)
        for allowed in ("claude-opus-5-6", "claude-opus-5-5", oneshot.CODEX_JUDGE):
            self.assertEqual(allowed, cli.scorer_model(allowed))
        with (
            patch.object(scoring, "judge_model_error", return_value="blocked by canonical check") as check,
            self.assertRaisesRegex(argparse.ArgumentTypeError, "blocked by canonical check"),
        ):
            cli.scorer_model("claude-haiku-4-5")
        check.assert_called_once_with("claude-haiku-4-5")
