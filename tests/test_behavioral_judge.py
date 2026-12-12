"""Blind Codex judgments under a disposable fake login. No CLI process starts."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import msgspec

from evals.behavioral import cli, codex_driver, credentials, oneshot, processes, spend
from evals.behavioral.layout import Layout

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

    def test_missing_usage_is_never_free_or_scored(self) -> None:
        answer = oneshot.codex_answer(
            oneshot.CodexEvidence("", CONTEXT, "[]", EVENTS, ""), processes.Completed(0, EVENTS, "", False)
        )
        self.assertIsNone(answer.text)
        self.assertIsNone(answer.cost_usd)
        self.assertIsNotNone(answer.problem)
