"""One fresh-context session that sees only its prompt: the blind scorer and the substance assessor.

Claude models run from an empty temporary directory with only project settings, no tools, no skills, no MCP server
and no claude.ai account connectors, decoding the ``claude -p --output-format json`` result record. Non-Flash
Antigravity Gemini models run ``agy -p --output-format json`` from an empty working directory inside a disposable
Keychain-linked ``HOME`` with ``permissions.allow: []`` and no installed plugins, decoding ``AgyTurnResult`` and
pricing token usage via ``agy_driver.turn_cost``.
"""

import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

import msgspec

from evals.behavioral import agy_driver, codex_driver, credentials, processes
from evals.behavioral.records import CodexAccounting, write_new
from evals.behavioral.spend import JUDGE_START

SESSION_TIMEOUT_SECONDS = 1800
AGY_TIMEOUT_SECONDS = 330
FENCED_JSON = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)


class OneshotResult(msgspec.Struct, frozen=True):
    is_error: bool
    total_cost_usd: float


class OneshotText(msgspec.Struct, frozen=True):
    result: str


@dataclass(frozen=True)
class Answer:
    cost_usd: float | None
    text: str | None
    stdout: str
    problem: str | None


CODEX_JUDGE = "gpt-6-sol"
CODEX_CONFIG = f"""model = "{CODEX_JUDGE}"
model_reasoning_effort = "high"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"

[agents]
enabled = false

[skills.bundled]
enabled = false

[features]
shell_tool = false
multi_agent = false
apps = false
plugins = false
memories = false
view_image = false
sleep_tool = false
tool_suggest = false
remote_plugin = false
image_generation = false
browser_use = false
computer_use = false

[features.code_mode]
excluded_tool_namespaces = ["functions", "clock", "collaboration", "mcp"]
"""


class Declaration(msgspec.Struct, frozen=True):
    name: str
    description: str


class Namespace(msgspec.Struct, frozen=True):
    name: str
    tools: tuple[Declaration, ...]


class Declarations(msgspec.Struct, frozen=True):
    tools: tuple[Namespace, ...]


class CodexEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    config: str
    context: str
    servers: str
    events: str
    rollout: str


def isolated_context(context: str, servers: str) -> bool:
    """Check the rendered inventory and the nested tools available to code mode before sending the prompt."""
    text = codex_driver.prompt_text(context)
    if (
        msgspec.json.decode(servers, type=list[msgspec.Raw])
        or codex_driver.skill_entries(text)
        or codex_driver.instruction_entries(text)
        or codex_driver.writable_roots(text)
        or "`sandbox_mode` is `read-only`" not in text
        or "Approval policy is currently never" not in text
        or re.search(r"<(?:skills|plugins|recommended_plugins|mcp|INSTRUCTIONS)|# AGENTS\.md", text)
        or any(
            name != "message_user"
            for name in re.findall(r"^- ([\w.]+):", "\n".join(re.findall(r"<tools>(.*?)</tools>", text, re.S)), re.M)
        )
    ):
        return False
    for item in msgspec.json.decode(context, type=list[msgspec.Raw]):
        kind = msgspec.json.decode(item, type=codex_driver.PromptItem).type
        if kind == "message":
            continue
        if kind != "additional_tools":
            return False
        if not inert_declarations(item):
            return False
    return True


def inert_declarations(item: msgspec.Raw) -> bool:
    return all(
        group.name == "functions"
        and all(
            tool.name in {"exec", "wait", "request_user_input_async", "request_user_input"}
            and not re.search(r"declare const tools:|^### `|apply_patch|view_image", tool.description, re.M)
            for tool in group.tools
        )
        for group in msgspec.json.decode(item, type=Declarations).tools
    )


class Diagnostic(msgspec.Struct, frozen=True):
    message: str


class DiagnosticEvent(msgspec.Struct, frozen=True):
    item: Diagnostic


MULTI_AGENT_WARNING = (
    "`[features].multi_agent` is deprecated. It still controls the V1 fallback. "
    "`[agents].enabled = false` disables subagent tools even when the model selects a subagent version, "
    "unless `[features].multi_agent_v2` is enabled."
)


def allowed_event(line: str, started: bool) -> bool:
    event = msgspec.json.decode(line, type=codex_driver.Event)
    if not event.type.startswith("item."):
        return event.type in {"thread.started", "turn.started", "turn.completed"}
    kind = msgspec.json.decode(line, type=codex_driver.ItemEvent).item.type
    if kind == "error" and not started and event.type == "item.completed":
        return msgspec.json.decode(line, type=DiagnosticEvent).item.message == MULTI_AGENT_WARNING
    return kind in {"agent_message", "reasoning"}


def allowed_record(record: codex_driver.RolloutEnvelope) -> bool:
    if record.type not in {"response_item", "event_msg"}:
        return record.type in {"session_meta", "world_state", "turn_context", "token_usage_record"}
    kind = msgspec.json.decode(record.payload, type=codex_driver.Event).type
    if record.type == "response_item":
        return kind in {"message", "reasoning"} or (kind == "additional_tools" and inert_declarations(record.payload))
    if kind in {"item_started", "item_completed"}:
        return msgspec.json.decode(record.payload, type=codex_driver.ItemEvent).item.type in {
            "UserMessage",
            "AgentMessage",
            "Reasoning",
        }
    return kind in {
        "task_started",
        "thread_settings_applied",
        "token_count",
        "task_complete",
        "agent_message",
        "agent_reasoning",
        "user_message",
    }


def tool_free(events: str, rollout: str) -> bool:
    started = False
    for line in events.split("\n"):
        if not line.strip():
            continue
        if not allowed_event(line, started):
            return False
        started |= msgspec.json.decode(line, type=codex_driver.Event).type == "turn.started"
    return all(
        allowed_record(msgspec.json.decode(line, type=codex_driver.RolloutEnvelope))
        for line in rollout.split("\n")
        if line.strip()
    )


def codex_answer(evidence: CodexEvidence, completed: processes.Completed) -> Answer:
    raw = msgspec.json.encode(evidence).decode()
    try:
        result = codex_driver.read_events(evidence.events)
        complete = not (completed.timed_out or completed.returncode or result.errors or result.usage is None)
        accounting = codex_driver.rollout_accounting(evidence.rollout, CODEX_JUDGE, complete)
        cost = accounting.main_known_cost_usd
        if (
            not accounting.main_usage_complete
            or accounting.reviewer_usage
            or result.usage is None
            or not isfinite(cost)
            or cost < 0
            or cost != codex_driver.turn_cost(CODEX_JUDGE, result.usage)
        ):
            return Answer(None, None, raw, "incomplete Codex judge session or conflicting usage")
        if not tool_free(evidence.events, evidence.rollout) or not result.messages:
            return Answer(cost, None, raw, "Codex judge tool call, missing reply or unexpected event")
        return Answer(cost, result.messages[-1], raw, None)
    except (msgspec.DecodeError, KeyError, codex_driver.CodexStreamError) as error:
        return Answer(None, None, raw, f"invalid Codex judge evidence: {error}")


def save_interruption(directory: Path, error: processes.ProcessIncomplete | processes.CleanupUnconfirmed) -> None:
    """Keep the original process failure even when saving the captured evidence also fails."""
    try:
        (directory / "raw.json").write_text(error.stdout)
        (directory / "stderr.txt").write_text(error.stderr)
    except BaseException as evidence_failure:
        error.args = (*error.args, f"partial-output capture failed: {evidence_failure!r}")
        evidence_failure.__cause__ = error.__cause__
        raise error from evidence_failure


def record_partial(directory: Path, raw: str) -> None:
    """Keep the known cumulative amount even when a judge's final cost is unknown."""
    try:
        evidence = msgspec.json.decode(raw, type=CodexEvidence)
    except msgspec.DecodeError:
        try:
            accounting = msgspec.json.decode(raw, type=CodexAccounting)
        except msgspec.DecodeError:
            return
    else:
        accounting = _partial_accounting(evidence.events, evidence.rollout)
    write_new(directory / "accounting.json", accounting)


def _partial_accounting(events: str, rollout: str) -> CodexAccounting:
    """The stream and rollout describe overlapping cumulative usage for one judge."""
    try:
        accounting = codex_driver.rollout_accounting(rollout, CODEX_JUDGE, False)
    except msgspec.DecodeError, KeyError, codex_driver.CodexStreamError:
        accounting = codex_driver.rollout_accounting("", CODEX_JUDGE, False)
    for usage in _completed_usage(events):
        cost = codex_driver.turn_cost(CODEX_JUDGE, usage)
        if cost > accounting.main_known_cost_usd:
            accounting = msgspec.structs.replace(accounting, main_known_cost_usd=cost)
    return accounting


def _completed_usage(events: str) -> Iterator[codex_driver.Usage]:
    for line in events.split("\n"):
        try:
            if msgspec.json.decode(line, type=codex_driver.Event).type == "turn.completed":
                yield msgspec.json.decode(line, type=codex_driver.TurnCompleted).usage
        except msgspec.DecodeError:
            continue


def _usage_only(events: str, rollout: str) -> bytes:
    """When login filtering fails, never export raw text or unsanitized reviewer identifiers."""
    accounting = _partial_accounting(events, rollout)
    reviewers = [
        msgspec.structs.replace(entry, thread_id=hashlib.sha256(entry.thread_id.encode()).hexdigest())
        for entry in accounting.reviewer_usage
    ]
    return msgspec.json.encode(msgspec.structs.replace(accounting, reviewer_usage=reviewers))


def ask_judge(directory: Path, prompt: str, model: str, window: processes.Window) -> Answer:
    """Mark a possible paid launch before invocation so missing final records stop later admission."""
    if model != CODEX_JUDGE:
        return ask(prompt, model, window)
    marker = directory / JUDGE_START
    marker.touch(exist_ok=False)
    try:
        return ask(prompt, model, window)
    except TimeoutError:
        # A pre-start deadline refusal is distinct from a started ProcessIncomplete.
        marker.unlink()
        raise


def ask_codex(prompt: str, window: processes.Window) -> Answer:
    """Report failed settlement as ProcessIncomplete so both recorders save sanitized partial usage."""
    answer = None
    interrupted = None
    try:
        with (
            credentials.exclusive_codex_session(Path(tempfile.gettempdir()), window),
            credentials.isolated_home(credentials.default_source(), None, window) as home,
            tempfile.TemporaryDirectory(prefix="pinboard-eval-judge-") as empty,
        ):
            try:
                answer = _run_codex_judge(prompt, window, home, Path(empty))
            except processes.ProcessIncomplete as error:
                interrupted = error
                raise
    except OSError as failure:
        if interrupted is not None:
            raise interrupted from None
        if answer is None:
            raise
        reason = OSError(failure.errno, "Codex judge session cleanup or login settlement failed")
        raise processes.ProcessIncomplete(answer.stdout.encode(), b"", reason) from None
    if home.settlement is credentials.CredentialSettlement.REFUSED_SOURCE_CHANGED:
        return Answer(
            answer.cost_usd, None, answer.stdout, "Codex source login changed during judge session. Stop before retry."
        )
    return answer


def _run_codex_judge(prompt: str, window: processes.Window, home: credentials.IsolatedHome, empty: Path) -> Answer:
    (home.path / "config.toml").write_text(CODEX_CONFIG)
    environment = {
        key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG", "SHELL", "USER", "LOGNAME") if key in os.environ
    }
    environment.update(HOME=str(home.path), CODEX_HOME=str(home.path), RUST_LOG="warn")

    def run(args: list[str], stdin: str | None) -> processes.Completed:
        return processes.run_tool(
            processes.Tool.CODEX,
            args,
            cwd=empty,
            environment=environment,
            stdin=stdin,
            timeout_seconds=SESSION_TIMEOUT_SECONDS,
            window=window,
        )

    def capture(events: str, stderr: str) -> tuple[CodexEvidence, str]:
        nonlocal rollout
        rollout = codex_driver.rollout_text(home.path)
        refreshed = (home.path / credentials.AUTH_FILE).read_bytes()

        def clean(text: str) -> str:
            return credentials.without_login(credentials.without_login(text, home.copied), refreshed)

        return CodexEvidence(
            CODEX_CONFIG,
            clean(context.stdout),
            clean(servers.stdout),
            clean(events),
            clean(rollout),
        ), clean(stderr)

    rollout = ""
    ready = False
    context = servers = processes.Completed(1, "", "", False)
    try:
        context = run(["debug", "prompt-input"], None)
        servers = run(["mcp", "list", "--json"], None)
        try:
            ready = not (
                context.returncode
                or servers.returncode
                or context.timed_out
                or servers.timed_out
                or any(empty.iterdir())
            ) and isolated_context(context.stdout, servers.stdout)
        except msgspec.DecodeError:
            ready = False
        if not ready:
            return Answer(0.0, None, "", "Codex judge isolation preflight failed before model invocation")
        completed = run(["exec", "--strict-config", "--skip-git-repo-check", "--json"], prompt)
    except (processes.ProcessIncomplete, processes.CleanupUnconfirmed) as error:
        try:
            if ready:
                evidence, error.stderr = capture(error.stdout, error.stderr)
                error.stdout = msgspec.json.encode(evidence).decode()
            else:
                error.stdout = ""
                error.stderr = credentials.without_login(
                    credentials.without_login(error.stderr, home.copied),
                    (home.path / credentials.AUTH_FILE).read_bytes(),
                )
        except OSError, UnicodeError:
            error.stdout = _usage_only(error.stdout, rollout).decode() if ready else ""
            error.stderr = ""
        raise
    try:
        evidence, _ = capture(completed.stdout, "")
    except OSError, UnicodeError:
        reason = OSError("Codex judge evidence capture failed after execution")
        raise processes.ProcessIncomplete(_usage_only(completed.stdout, rollout), b"", reason) from None
    return codex_answer(evidence, completed)


def is_agy_model(model: str) -> bool:
    """Return True for supported Antigravity Gemini models, False for Claude models, and reject Flash models."""
    if "flash" in model.lower():
        raise agy_driver.AgyUnavailableError(f"Flash models are excluded from blind scoring: {model!r}")
    if model.startswith("gemini-"):
        if agy_driver.price(model) is agy_driver.FLASH_PRICE:
            raise agy_driver.AgyUnavailableError(f"Flash models are excluded from blind scoring: {model!r}")
        return True
    return False


def _run_claude(prompt: str, model: str, empty: Path, window: processes.Window) -> processes.Completed:
    return processes.run_tool(
        processes.Tool.CLAUDE,
        [
            "-p",
            "--model",
            model,
            "--setting-sources",
            "project",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--tools",
            "",
            "--output-format",
            "json",
        ],
        cwd=empty,
        environment=processes.claude_environment(),
        stdin=prompt,
        timeout_seconds=SESSION_TIMEOUT_SECONDS,
        window=window,
    )


def _run_agy(prompt: str, model: str, empty: Path, window: processes.Window) -> processes.Completed:
    cwd = empty / "cwd"
    cwd.mkdir()
    with agy_driver.disposable_home(empty / "home", ()) as home:
        return processes.run_tool(
            processes.Tool.AGY,
            [
                "-p",
                prompt,
                "--output-format",
                "json",
                "--model",
                model,
                "--disable-slash-commands",
                "--print-timeout",
                "5m",
            ],
            cwd=cwd,
            environment=processes.agy_environment(home),
            stdin=None,
            timeout_seconds=AGY_TIMEOUT_SECONDS,
            window=window,
        )


def _decode_claude_answer(completed: processes.Completed) -> Answer:
    if completed.timed_out:
        return Answer(None, None, completed.stdout, "session timed out; partial output retained and cost unknown")
    try:
        result = msgspec.json.decode(completed.stdout.encode(), type=OneshotResult)
    except msgspec.DecodeError as error:
        return Answer(
            None, None, completed.stdout, f"no decodable claude result: {error}; {completed.stderr.strip()}"[:2000]
        )
    if not isfinite(result.total_cost_usd) or result.total_cost_usd < 0:
        return Answer(None, None, completed.stdout, "the claude result has invalid cost")
    if result.is_error:
        return Answer(result.total_cost_usd, None, completed.stdout, "the claude session reported an error")
    try:
        text = msgspec.json.decode(completed.stdout.encode(), type=OneshotText).result
    except msgspec.DecodeError as error:
        return Answer(result.total_cost_usd, None, completed.stdout, f"the claude result has no text: {error}")
    return Answer(result.total_cost_usd, text, completed.stdout, None)


def _decode_agy_answer(completed: processes.Completed, model: str) -> Answer:
    if completed.timed_out or "print timeout after" in completed.stderr:
        return Answer(None, None, completed.stdout, "session timed out; partial output retained and cost unknown")
    try:
        result = msgspec.json.decode(completed.stdout.encode(), type=agy_driver.AgyTurnResult)
    except msgspec.DecodeError as error:
        return Answer(
            None, None, completed.stdout, f"no decodable agy result: {error}; {completed.stderr.strip()}"[:2000]
        )
    try:
        usage = agy_driver.usage_since(result.usage, None)
        cost_usd = agy_driver.turn_cost(model, usage)
    except (agy_driver.AgyStreamError, agy_driver.AgyUnavailableError) as error:
        return Answer(None, None, completed.stdout, f"the agy result has invalid usage: {error}")
    if not isfinite(cost_usd) or cost_usd < 0:
        return Answer(None, None, completed.stdout, "the agy result has invalid cost")
    if completed.returncode != 0 or result.status != "SUCCESS":
        return Answer(cost_usd, None, completed.stdout, "the agy session reported an error")
    if not result.response.strip():
        return Answer(cost_usd, None, completed.stdout, "the agy result has no text")
    return Answer(cost_usd, result.response, completed.stdout, None)


def ask(prompt: str, model: str, window: processes.Window) -> Answer:
    if model == CODEX_JUDGE:
        return ask_codex(prompt, window)
    if model.startswith("gpt-"):
        raise codex_driver.CodexUnavailableError(f"Unsupported Codex judge {model}")
    use_agy = is_agy_model(model)
    completed: processes.Completed | None = None
    incomplete: processes.ProcessIncomplete | processes.CleanupUnconfirmed | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="pinboard-eval-oneshot-") as empty:
            try:
                root = Path(empty)
                completed = (
                    _run_agy(prompt, model, root, window) if use_agy else _run_claude(prompt, model, root, window)
                )
            except (processes.ProcessIncomplete, processes.CleanupUnconfirmed) as failure:
                incomplete = failure
                raise
    except BaseException as failure:
        if incomplete is not None:
            if failure is not incomplete:
                incomplete.args = (*incomplete.args, f"session-directory cleanup failed: {failure!r}")
                failure.__cause__ = incomplete.__cause__
                raise incomplete from failure
            raise
        if completed is not None:
            raise processes.ProcessIncomplete(
                completed.stdout.encode(), completed.stderr.encode(), failure
            ) from failure
        raise
    return _decode_agy_answer(completed, model) if use_agy else _decode_claude_answer(completed)


def last_json_block(text: str) -> str | None:
    blocks = FENCED_JSON.findall(text)
    return blocks[-1] if blocks else None
