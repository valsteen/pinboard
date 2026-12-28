"""Compile reviewed guidance owners into bounded native-readable documents."""

import ast
import hashlib
import itertools
import re
from collections.abc import Callable, Mapping
from functools import cache, partial
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

import msgspec

from pinboard.domain import decision_models

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "src/pinboard/instructions"
SOURCES = ROOT / "skills/pinboard/sources"
RUNTIMES = ("codex", "claude-code", "antigravity")
NATIVE_READ_BYTES = 46080
ROLE_BUDGETS = {"coordinator": 17600, "worker": 36000, "reviewer": 18000}
# Preparation and completion carry the largest action documents; other actions use the native-read limit.
ACTION_BUDGETS = {"prepare": 20000, "complete": 20000}
COORDINATOR_ENTRIES = ("pinboard", "pinboard-intake", "pinboard-deliver")
# Shorter windows also match phrase fragments and field lists that separate rules legitimately share.
DUPLICATE_PROSE_WORDS = 10
TOOL_CONTRACT_PREFIX = "tool-contract."
# These owners record what a tool returns or refuses; the tool delivers their text, not a document.
RECORD_KINDS = ("tool-refuses", "tool-returns")


type OwnerKind = Literal[
    "host-core", "tool-refuses", "tool-returns", "action-attached", "launched-role", "delete-or-fold"
]
type _FileCacheKey = tuple[Path, int, int]


class Owner(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    source: str
    consumers: tuple[str, ...]
    kind: OwnerKind
    includes: tuple[str, ...]
    implementing_tests: tuple[str, ...]


class InstructionSources(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-guidance-classification/v3"]
    owners: dict[str, Owner]


class Document(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: str
    sha256: str
    size_bytes: int
    owners: tuple[str, ...]


class Catalog(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-instruction-catalog/v1"]
    native_read_bytes: int
    role_budgets: dict[str, int]
    documents: dict[str, Document]


def _file_cache_key(path: Path) -> _FileCacheKey:
    resolved = path.resolve()
    metadata = resolved.stat()
    return resolved, metadata.st_mtime_ns, metadata.st_size


@cache
def _cached_bytes(key: _FileCacheKey) -> bytes:
    return key[0].read_bytes()


def _read_bytes(path: Path) -> bytes:
    return _cached_bytes(_file_cache_key(path))


@cache
def _cached_text(key: _FileCacheKey) -> str:
    return _cached_bytes(key).decode("utf-8")


def _read_text(path: Path) -> str:
    return _cached_text(_file_cache_key(path))


@cache
def _cached_ast(key: _FileCacheKey) -> ast.Module:
    return ast.parse(_cached_text(key), filename=str(key[0]))


@cache
def _cached_source(key: _FileCacheKey) -> InstructionSources:
    return msgspec.json.decode(_cached_bytes(key), type=InstructionSources)


def source() -> InstructionSources:
    return _cached_source(_file_cache_key(ROOT / "docs/pinboard-guidance-classification.json"))


def _document_budget(key: str) -> int:
    for prefix, budget in (ROLE_BUDGETS | ACTION_BUDGETS).items():
        if key.startswith(f"{prefix}-"):
            return budget
    return NATIVE_READ_BYTES


@cache
def _document_consumers() -> dict[str, Callable[[str], bool]]:
    """Every served document and the test a recorded consumer must pass to place its owner there."""
    documents: dict[str, Callable[[str], bool]] = {
        f"{role}-{runtime}": frozenset((role, f"{role}:{runtime}")).__contains__
        for role in ROLE_BUDGETS
        for runtime in RUNTIMES
    }
    for runtime in RUNTIMES:
        for kind in decision_models.ActionKind:
            if decision_models.action_semantics(kind).permitted_roles == (decision_models.Role.WORKER,):
                continue
            for small in (False, True):
                for checkpoints in (False, True):
                    size = "small" if small else "standard"
                    declared = "checkpoints" if checkpoints else "single"
                    documents[f"{kind.value}-{runtime}-{size}-{declared}"] = partial(
                        _applies, kind=kind, runtime=runtime, small=small, checkpoints=checkpoints
                    )
    return documents


def compile_documents(table: InstructionSources) -> dict[str, tuple[bytes, tuple[str, ...]]]:
    """One owner supplies every copy; recorded consumers and includes alone select what each document carries."""
    texts = {key: _read_text(ROOT / owner.source) for key, owner in table.owners.items()}
    selections = {
        document: tuple(
            key
            for key, owner in table.owners.items()
            if owner.kind not in RECORD_KINDS and any(accepts(consumer) for consumer in owner.consumers)
        )
        for document, accepts in _document_consumers().items()
    }
    # Tool results return this owner as its own document, so no action or role selects it.
    selections["recovery-launch"] = ("recovery.launch",)
    result: dict[str, tuple[bytes, tuple[str, ...]]] = {}
    for key, owners in selections.items():
        owners = tuple(
            dict.fromkeys(included for owner in owners for included in (owner, *table.owners[owner].includes))
        )
        body = ("\n\n".join(texts[owner] for owner in owners) + "\n").encode()
        budget = _document_budget(key)
        if len(body) > budget:
            raise ValueError(f"{key}: {len(body)} bytes exceeds {budget}")
        result[key] = body, owners
    return result


def _applies(consumer: str, kind: decision_models.ActionKind, runtime: str, small: bool, checkpoints: bool) -> bool:
    """Match an action or action group whose every further part is a fact of this document."""
    group, *conditions = consumer.split(":")
    facts = {
        runtime,
        "size_class=small" if small else "size_class=standard|campaign",
        "declares_checkpoints=true" if checkpoints else "declares_checkpoints=false",
    }
    if not facts.issuperset(conditions):
        return False
    if group == "all-mutating-legal-actions":
        effect = decision_models.action_semantics(kind).lifecycle_effect
        return effect == decision_models.LifecycleEffect.CHANGES_LIFECYCLE
    if group == "review-coordinator":
        return kind in (decision_models.ActionKind.REVIEW_CANDIDATE, decision_models.ActionKind.REFRESH_BASE)
    return group in (kind.value, "all-actions")


def expected_files() -> dict[Path, bytes]:
    table = source()
    compiled = compile_documents(table)
    documents: dict[str, Document] = {}
    files: dict[Path, bytes] = {}
    for key, (body, owners) in compiled.items():
        digest = hashlib.sha256(body).hexdigest()
        # Identical applicability selections share one physical document.
        relative = f"{key}.md" if any(key.startswith(f"{role}-") for role in ROLE_BUDGETS) else f"documents/{digest}.md"
        documents[key] = Document(relative, digest, len(body), owners)
        files[OUTPUT / relative] = body
    files[OUTPUT / "catalog.json"] = (
        msgspec.json.format(
            msgspec.json.encode(Catalog("pinboard-instruction-catalog/v1", NATIVE_READ_BYTES, ROLE_BUDGETS, documents)),
            indent=2,
        )
        + b"\n"
    )
    files[ROOT / "skills/pinboard/references/runtime-adapters.md"] = (
        "# Runtime recovery\n\n## Source-worktree setup recovery\n\n"
        + _read_text(ROOT / table.owners["shared.setup-recovery"].source)
        + "\n"
    ).encode()
    return files


@cache
def _cached_hook_instruction_bytes(key: _FileCacheKey) -> int:
    count = 0
    for function in _cached_ast(key).body:
        if not isinstance(function, ast.FunctionDef) or function.name != "session_start_main":
            continue
        for node in ast.walk(function):
            if not isinstance(node, (ast.Assign, ast.AugAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "context" for target in targets):
                count += sum(
                    len(value.value.encode())
                    for value in ast.walk(node.value)
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                )
    return count


def _hook_instruction_bytes(runtime: str) -> int:
    if runtime == "codex":
        return 0
    path = ROOT / "src/pinboard" / ("claude_hook.py" if runtime == "claude-code" else "antigravity_hook.py")
    return _cached_hook_instruction_bytes(_file_cache_key(path))


def _validate_delivery(table: InstructionSources) -> None:
    """Reject a rule that has no owner entry, or is recorded for a reader that no generated document delivers to."""
    recorded = {ROOT / owner.source for owner in table.owners.values()}
    for path in sorted(SOURCES.glob("*.md")):
        if path not in recorded:
            raise ValueError(f"Instruction source has no owner: {path.name}")
    accepts = tuple(_document_consumers().values())
    delivered = {owner for _body, owners in compile_documents(table).values() for owner in owners}
    for key, owner in table.owners.items():
        if owner.kind in RECORD_KINDS:
            continue
        for consumer in owner.consumers:
            if not any(accept(consumer) for accept in accepts):
                raise ValueError(f"Recorded consumer selects no instruction document: {key}: {consumer}")
        if key not in delivered:
            raise ValueError(f"Instruction owner reaches no document: {key}")


@cache
def _cached_test_methods(key: _FileCacheKey) -> frozenset[str]:
    return frozenset(
        f"{node.name}.{method.name}"
        for node in _cached_ast(key).body
        if isinstance(node, ast.ClassDef)
        for method in node.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
    )


def _validate_test_links(table: InstructionSources) -> None:
    selectors: set[str] = set()
    for key, owner in table.owners.items():
        if owner.kind in RECORD_KINDS and not owner.implementing_tests:
            raise ValueError(f"Mechanized owner has no implementing-test link: {key}")
        selectors.update(owner.implementing_tests)
    files: dict[str, frozenset[str]] = {}
    for selector in selectors:
        relative, separator, target = selector.partition("::")
        if not separator or not relative.startswith("tests/") or not relative.endswith(".py"):
            raise ValueError(f"Invalid implementing-test selector: {selector}")
        if relative not in files:
            files[relative] = _cached_test_methods(_file_cache_key(ROOT / relative))
        if target not in files[relative]:
            raise ValueError(f"Implementing-test selector does not resolve: {selector}")


def _validate_document_links(path: Path, body: bytes) -> None:
    for selected in re.findall(r"\]\(([^)]+)\)", body.decode()):
        target = urlsplit(selected)
        if target.scheme or not target.path:
            continue
        if not (path.parent / unquote(target.path)).is_file():
            raise ValueError(f"Generated instruction document has an unresolved link: {path}: {selected}")


def _repeated_runs(words: tuple[str, ...], windows: frozenset[tuple[str, ...]]) -> tuple[str, ...]:
    """Join overlapping matches so each copied passage is reported once at its full length."""
    runs: list[str] = []
    start = end = 0
    for index in range(len(words) - DUPLICATE_PROSE_WORDS + 1):
        if words[index : index + DUPLICATE_PROSE_WORDS] not in windows:
            continue
        if index >= end:
            if end:
                runs.append(" ".join(words[start:end]))
            start = index
        end = index + DUPLICATE_PROSE_WORDS
    if end:
        runs.append(" ".join(words[start:end]))
    return tuple(runs)


def check_duplicate_prose(texts: Mapping[str, str]) -> None:
    """Reject prose repeated between source files, ignoring case, punctuation and line breaks."""
    words = {name: tuple(re.findall(r"\w+", text.lower())) for name, text in sorted(texts.items())}
    windows = {
        name: frozenset(
            sequence[index : index + DUPLICATE_PROSE_WORDS]
            for index in range(len(sequence) - DUPLICATE_PROSE_WORDS + 1)
        )
        for name, sequence in words.items()
    }
    copies: list[str] = []
    for first, second in itertools.combinations(words, 2):
        # Each tool description must equal the text registered with its own MCP tool, so two of them cannot share an owner.
        if first.startswith(TOOL_CONTRACT_PREFIX) and second.startswith(TOOL_CONTRACT_PREFIX):
            continue
        if common := windows[first] & windows[second]:
            copies.extend(f'{first} and {second} repeat "{run}"' for run in _repeated_runs(words[first], common))
    if copies:
        raise ValueError("Instruction prose is copied between source owners; give it one owner:\n" + "\n".join(copies))


def validate_single_owner_prose() -> None:
    check_duplicate_prose({path.name: _read_text(path) for path in SOURCES.glob("*.md")})


@cache
def _cached_mcp_tool_calls(key: _FileCacheKey) -> tuple[tuple[str, ast.expr], ...]:
    calls: list[tuple[str, ast.expr]] = []
    for node in ast.walk(_cached_ast(key)):
        if isinstance(node, ast.Call):
            keywords = {value.arg: value.value for value in node.keywords if value.arg is not None}
            if "name" in keywords and "description" in keywords:
                calls.append((TOOL_CONTRACT_PREFIX + ast.unparse(keywords["name"]), keywords["description"]))
    return tuple(calls)


def validate_generated() -> None:
    table = source()
    _validate_test_links(table)
    _validate_delivery(table)
    for relative in ("server.py", "cancellation_operations.py", "consolidation_operations.py"):
        for key, description in _cached_mcp_tool_calls(_file_cache_key(ROOT / "src/pinboard/mcp" / relative)):
            if key in table.owners and ast.literal_eval(description) != _read_text(ROOT / table.owners[key].source):
                raise ValueError(f"Tool description differs from its canonical owner: {key}")
    for path, expected in expected_files().items():
        if not path.is_file() or _read_bytes(path) != expected:
            raise ValueError(f"Generated instruction document is stale: {path}; run scripts/generate-instructions.py")
        if path.suffix == ".md":
            _validate_document_links(path, expected)


def _startup_reads(path: Path, runtime: str, seen: set[Path], pending: Mapping[Path, bytes]) -> int:
    """Follow the entry documents' Markdown links and literal native-read paths, counting shared reads once."""
    path = path.resolve()
    if path in seen:
        return 0
    seen.add(path)
    body = pending[path].decode() if path in pending else _read_text(path)
    size = len(body.encode())
    # These instruction wrappers use Markdown, not a structured boundary protocol.
    for selected in re.findall(r"\]\(([^)]+\.md)\)|`([^`]+\.md)`", body):
        relative = (selected[0] or selected[1]).replace("{codex|claude-code|antigravity}", runtime)
        if "://" in relative:
            continue
        target = path.parent / relative
        if any(target.name.endswith(f"-{other}.md") for other in RUNTIMES if other != runtime):
            continue
        size += _startup_reads(target, runtime, seen, pending)
    return size


def validate_startup_composition() -> dict[str, int]:
    """Measure coordinator startup from the documents currently on disk."""
    return check_startup_budget({})


@cache
def _cached_mcp_startup_bytes(key: _FileCacheKey) -> int:
    mcp_bytes = 0
    for node in ast.walk(_cached_ast(key)):
        if not isinstance(node, ast.Call):
            continue
        values = {value.arg: value.value for value in node.keywords if value.arg is not None}
        if "instructions" in values:
            mcp_bytes += len(str(ast.literal_eval(values["instructions"])).encode())
        if isinstance(meta := values.get("meta"), ast.Dict) and ast.literal_eval(meta) == {
            "anthropic/alwaysLoad": True
        }:
            mcp_bytes += len(str(ast.literal_eval(values["description"])).encode())
    return mcp_bytes


def check_startup_budget(files: Mapping[Path, bytes]) -> dict[str, int]:
    """Count actual mandatory source composition, including always-loaded MCP and native hook guidance.

    A document in files is measured from those bytes instead of from disk, so generation can check its
    computed output before writing anything.
    """
    pending = {path.resolve(): body for path, body in files.items()}
    mcp_bytes = _cached_mcp_startup_bytes(_file_cache_key(ROOT / "src/pinboard/mcp/server.py"))
    sizes: dict[str, int] = {}
    for entry in COORDINATOR_ENTRIES:
        for runtime in RUNTIMES:
            seen: set[Path] = set()
            size = _startup_reads(ROOT / "skills" / entry / "SKILL.md", runtime, seen, pending)
            size += _startup_reads(OUTPUT / f"coordinator-{runtime}.md", runtime, seen, pending)
            key = f"{entry}:{runtime}"
            sizes[key] = size + mcp_bytes + _hook_instruction_bytes(runtime)
            if sizes[key] > ROLE_BUDGETS["coordinator"]:
                raise ValueError(
                    f"Actual {key} coordinator startup is {sizes[key]} bytes; budget is {ROLE_BUDGETS['coordinator']}"
                )
    return sizes


def generate() -> dict[str, int]:
    """Write the computed documents only after their coordinator startup fits the budget."""
    files = expected_files()
    sizes = check_startup_budget(files)
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    for path in OUTPUT.rglob("*.md"):
        if path not in files:
            path.unlink()
    return sizes
