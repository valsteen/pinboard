import asyncio
import io
import re
import sys
import tomllib
from pathlib import Path
from typing import Annotated, Final, Literal

import msgspec
import yaml

from pinboard.mcp import execution, server

ROOT: Final = Path(__file__).resolve().parent.parent
PLUGIN_NAME: Final = "pinboard"
PROJECT_VERSION: Final = "0.1.0"
EXPECTED_LICENSE_TEXT: Final = """MIT License

Copyright (c) 2026 Vincent Alsteen

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
# agy plugin validate warns that skill bodies above this many bytes are truncated; these skills stay within it so a
# host that loads them natively gets them whole. Startup documents also have enforced native-read budgets.
ANTIGRAVITY_SKILL_BODY_BYTES: Final = 24000
ANTIGRAVITY_CAPPED_SKILLS: Final = ("pinboard-deliver",)
MARKDOWN_LINK: Final = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
EXPECTED_SKILLS: Final = frozenset(
    {
        "investigate-and-plan",
        "maintaining-agent-guidance",
        "pinboard",
        "pinboard-deliver",
        "pinboard-intake",
        "repository-readiness",
        "slop-cleanup",
        "technical-writing",
    }
)
EXPECTED_SKILL_DISPLAY_NAMES: Final = {
    "investigate-and-plan": "Investigate and Plan",
    "maintaining-agent-guidance": "Maintaining Agent Guidance",
    "pinboard": "Pinboard",
    "pinboard-deliver": "Pinboard: Deliver",
    "pinboard-intake": "Pinboard: Intake",
    "repository-readiness": "Repository Readiness",
    "slop-cleanup": "Slop Cleanup",
    "technical-writing": "Technical Writing",
}
EXPECTED_ENTRY_POINTS: Final = {
    "pinboard": "pinboard.cli.entrypoint:main",
    "pinboard-mcp": "pinboard.mcp.server:main",
    "pinboard-claude-subagent-start": "pinboard.claude_hook:main",
    "pinboard-claude-session-start": "pinboard.claude_hook:session_start_main",
    "pinboard-claude-pre-tool-use": "pinboard.claude_hook:pre_tool_use_main",
    "pinboard-claude-post-tool-use": "pinboard.hook_reminders:post_tool_use_main",
    "pinboard-codex-post-tool-use": "pinboard.hook_reminders:post_tool_use_main",
    "pinboard-codex-stop": "pinboard.codex_hook:stop_main",
    "pinboard-claude-stop": "pinboard.claude_stop:stop_main",
    "pinboard-antigravity-stop": "pinboard.antigravity_stop:stop_main",
    "pinboard-antigravity-session-start": "pinboard.antigravity_hook:session_start_main",
    "pinboard-antigravity-pre-tool-use": "pinboard.antigravity_hook:pre_tool_use_main",
}

type SkillName = Annotated[
    str,
    msgspec.Meta(max_length=64, pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z"),
]
type SkillDescription = Annotated[
    str,
    msgspec.Meta(max_length=1024, pattern=r"\A[^<>]*[^<>\s][^<>]*\z"),
]
type NonBlankText = Annotated[str, msgspec.Meta(pattern=r"\A[\s\S]*\S[\s\S]*\z")]


class PluginAuthor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    url: str


class PluginInterface(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    display_name: str = msgspec.field(name="displayName")
    short_description: str = msgspec.field(name="shortDescription")
    long_description: str = msgspec.field(name="longDescription")
    developer_name: str = msgspec.field(name="developerName")
    category: str
    website_url: str = msgspec.field(name="websiteURL")
    capabilities: tuple[str, ...]
    default_prompt: Annotated[tuple[NonBlankText, ...], msgspec.Meta(min_length=1, max_length=3)] = msgspec.field(
        name="defaultPrompt"
    )


class PluginManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    version: str
    description: str
    author: PluginAuthor
    homepage: str
    repository: str
    license: str
    keywords: tuple[str, ...]
    skills: str
    mcp_servers: Literal["./mcp-codex.json"] = msgspec.field(name="mcpServers")
    hooks: Literal["./hooks/codex-hooks.json"]
    interface: PluginInterface


class ClaudePluginManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    description: str
    version: str
    author: PluginAuthor
    homepage: str
    repository: str
    license: str
    keywords: tuple[str, ...]
    mcp_servers: Literal["./mcp-claude.json"] = msgspec.field(name="mcpServers")
    hooks: Literal["./hooks/claude-hooks.json"]


class CodexMcpServer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    command: Literal["sh"]
    args: tuple[str, ...]
    cwd: Literal["."]
    tool_input_schema_max_bytes: Literal[65536]

    def __post_init__(self) -> None:
        if self.args != ("./scripts/pinboard", "--mcp"):
            raise ValueError("Codex MCP must select the root launcher with only --mcp")


class ClaudeMcpServer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    command: Literal["${CLAUDE_PLUGIN_ROOT}/scripts/pinboard"]
    args: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.args != ("--mcp",):
            raise ValueError("Claude MCP must select the root launcher with only --mcp")


class CodexMcpServers(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pinboard: CodexMcpServer


class ClaudeMcpServers(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pinboard: ClaudeMcpServer


class CodexMcpConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    mcp_servers: CodexMcpServers = msgspec.field(name="mcpServers")


class ClaudeMcpConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    mcp_servers: ClaudeMcpServers = msgspec.field(name="mcpServers")


class ClaudeStartupCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" --claude-subagent-start']


class ClaudeStartupMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal[".*"]
    hooks: Annotated[tuple[ClaudeStartupCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class ClaudeParentStartupCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" --claude-session-start']
    timeout: Literal[600]


class ClaudeParentStartupMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal[".*"]
    hooks: Annotated[tuple[ClaudeParentStartupCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class ClaudePermissionCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" --claude-pre-tool-use']


class ClaudePermissionMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal["mcp__plugin_pinboard_pinboard__.*"]
    hooks: Annotated[tuple[ClaudePermissionCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class ClaudePostToolUseCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" --claude-post-tool-use']


class ClaudePostToolUseMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal["Bash"]
    hooks: Annotated[tuple[ClaudePostToolUseCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class ClaudeStopCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" --claude-stop']


class ClaudeStopMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hooks: Annotated[tuple[ClaudeStopCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class ClaudeHooks(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    session_start: Annotated[tuple[ClaudeParentStartupMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="SessionStart")
    )
    subagent_start: Annotated[tuple[ClaudeStartupMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="SubagentStart")
    )
    pre_tool_use: Annotated[tuple[ClaudePermissionMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="PreToolUse")
    )
    post_tool_use: Annotated[tuple[ClaudePostToolUseMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="PostToolUse")
    )
    post_tool_use_failure: Annotated[tuple[ClaudePostToolUseMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="PostToolUseFailure")
    )
    stop: Annotated[tuple[ClaudeStopMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = msgspec.field(
        name="Stop"
    )


class ClaudeHookConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hooks: ClaudeHooks


class CodexPostToolUseCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${PLUGIN_ROOT}/scripts/pinboard" --codex-post-tool-use']


class CodexPostToolUseMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal["Bash"]
    hooks: Annotated[tuple[CodexPostToolUseCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class CodexStopCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal['"${PLUGIN_ROOT}/scripts/pinboard" --codex-stop']


class CodexStopMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hooks: Annotated[tuple[CodexStopCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class CodexHooks(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    post_tool_use: Annotated[tuple[CodexPostToolUseMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="PostToolUse")
    )
    stop: Annotated[tuple[CodexStopMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = msgspec.field(name="Stop")


class CodexHookConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    hooks: CodexHooks


class AntigravityPluginManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    description: str
    version: str


class AntigravityMcpServer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    command: Literal["sh"]
    args: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.args != ("${PLUGIN_ROOT}/scripts/pinboard", "--mcp"):
            raise ValueError("Antigravity MCP must select the plugin-root launcher with only --mcp")


class AntigravityMcpServers(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pinboard: AntigravityMcpServer


class AntigravityMcpConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    mcp_servers: AntigravityMcpServers = msgspec.field(name="mcpServers")


class AntigravityStartupCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal["./scripts/pinboard --antigravity-session-start"]
    timeout: Literal[600]


class AntigravityPermissionCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal["./scripts/pinboard --antigravity-pre-tool-use"]


class AntigravityPermissionMatcher(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    matcher: Literal["call_mcp_tool"]
    hooks: Annotated[tuple[AntigravityPermissionCommand, ...], msgspec.Meta(min_length=1, max_length=1)]


class AntigravityStopCommand(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    type: Literal["command"]
    command: Literal["./scripts/pinboard --antigravity-stop"]


class AntigravityHooks(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    session_start: Annotated[tuple[AntigravityStartupCommand, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="SessionStart")
    )
    pre_tool_use: Annotated[tuple[AntigravityPermissionMatcher, ...], msgspec.Meta(min_length=1, max_length=1)] = (
        msgspec.field(name="PreToolUse")
    )
    stop: Annotated[tuple[AntigravityStopCommand, ...], msgspec.Meta(min_length=1, max_length=1)] = msgspec.field(
        name="Stop"
    )


class AntigravityHookConfiguration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    pinboard: AntigravityHooks


class ProjectMetadata(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    version: str
    description: NonBlankText
    readme: str
    license: str
    license_files: tuple[str, ...] = msgspec.field(name="license-files")
    requires_python: str = msgspec.field(name="requires-python")
    dependencies: tuple[str, ...]
    scripts: dict[str, str]


class CodexMarketplaceInterface(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    display_name: str = msgspec.field(name="displayName")


class CodexPluginSource(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    source: str
    path: str


class CodexPluginPolicy(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    installation: str
    authentication: str


class CodexMarketplacePlugin(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    source: CodexPluginSource
    policy: CodexPluginPolicy
    category: str


class CodexMarketplaceManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    interface: CodexMarketplaceInterface
    plugins: tuple[CodexMarketplacePlugin, ...]


class ClaudeMarketplaceOwner(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    url: str


class ClaudeMarketplacePlugin(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    description: str
    source: str


class ClaudeMarketplaceManifest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: str
    description: str
    owner: ClaudeMarketplaceOwner
    plugins: tuple[ClaudeMarketplacePlugin, ...]


class SkillFrontmatter(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: SkillName
    description: SkillDescription
    license: str | None = None
    allowed_tools: str | tuple[str, ...] | None = msgspec.field(name="allowed-tools", default=None)
    metadata: dict[str, str | int | float | bool | tuple[str, ...] | None] | None = None


class SkillInterface(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    display_name: NonBlankText
    short_description: NonBlankText
    default_prompt: NonBlankText


class SkillAgent(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    interface: SkillInterface


def decode_skill_frontmatter(text: str, path: Path) -> SkillFrontmatter:
    try:
        return msgspec.convert(yaml.safe_load(text), type=SkillFrontmatter, strict=True)
    except (msgspec.ValidationError, yaml.YAMLError) as error:
        raise ValueError(f"{path}: invalid metadata: {error}") from error


def decode_skill_agent(text: str, path: Path) -> SkillAgent:
    try:
        return msgspec.convert(yaml.safe_load(text), type=SkillAgent, strict=True)
    except (msgspec.ValidationError, yaml.YAMLError) as error:
        raise ValueError(f"{path}: invalid metadata: {error}") from error


def validate_plugin() -> None:
    path = ROOT / ".codex-plugin" / "plugin.json"
    value = msgspec.json.decode(path.read_bytes(), type=PluginManifest)
    cachebuster_prefix = f"{PROJECT_VERSION}+codex."
    cachebuster = value.version.removeprefix(cachebuster_prefix)
    if value.name != PLUGIN_NAME or not value.version.startswith(cachebuster_prefix):
        raise ValueError("plugin manifest name or cachebuster version is invalid")
    if len(cachebuster) != 14 or not cachebuster.isdecimal():
        raise ValueError("plugin manifest cachebuster must be a UTC timestamp")
    if value.skills != "./skills/":
        raise ValueError("plugin manifest identity or skill root is invalid")
    if value.license != "MIT":
        raise ValueError("plugin manifest license must match the repository license")
    if (
        value.interface.display_name,
        value.interface.developer_name,
        value.interface.category,
        value.interface.website_url,
        value.interface.capabilities,
    ) != ("Pinboard", value.author.name, "Productivity", value.repository, ("Interactive", "Write")):
        raise ValueError("plugin interface identity or capabilities are invalid")
    if value.repository != "https://github.com/valsteen/pinboard" or value.homepage != f"{value.repository}#readme":
        raise ValueError("plugin repository or homepage is invalid")
    msgspec.json.decode((ROOT / value.hooks).read_bytes(), type=CodexHookConfiguration)


def validate_claude_plugin() -> None:
    path = ROOT / ".claude-plugin" / "plugin.json"
    value = msgspec.json.decode(path.read_bytes(), type=ClaudePluginManifest)
    cachebuster_prefix = f"{PROJECT_VERSION}+claude."
    cachebuster = value.version.removeprefix(cachebuster_prefix)
    if value.name != PLUGIN_NAME or not value.version.startswith(cachebuster_prefix):
        raise ValueError("Claude plugin manifest identity or version is invalid")
    if value.license != "MIT" or value.author.name != "Vincent Alsteen":
        raise ValueError("Claude plugin author or license is invalid")
    if len(cachebuster) != 14 or not cachebuster.isdecimal():
        raise ValueError("plugin manifest cachebuster must be a UTC timestamp")
    if value.repository != "https://github.com/valsteen/pinboard" or value.homepage != f"{value.repository}#readme":
        raise ValueError("Claude plugin repository or homepage is invalid")
    if not (ROOT / "skills").is_dir():
        raise ValueError("Claude plugin must use the shared repository-root skills directory")
    if (ROOT / "hooks" / "hooks.json").exists():
        raise ValueError("Claude-only hooks must not use shared default hook discovery")
    msgspec.json.decode((ROOT / value.hooks).read_bytes(), type=ClaudeHookConfiguration)


def validate_antigravity_plugin() -> None:
    path = ROOT / ".antigravity-plugin" / "plugin.json"
    value = msgspec.json.decode(path.read_bytes(), type=AntigravityPluginManifest)
    cachebuster_prefix = f"{PROJECT_VERSION}+antigravity."
    cachebuster = value.version.removeprefix(cachebuster_prefix)
    if value.name != PLUGIN_NAME or not value.version.startswith(cachebuster_prefix):
        raise ValueError("Antigravity plugin manifest identity or version is invalid")
    if len(cachebuster) != 14 or not cachebuster.isdecimal():
        raise ValueError("plugin manifest cachebuster must be a UTC timestamp")
    claude = msgspec.json.decode((ROOT / ".claude-plugin" / "plugin.json").read_bytes(), type=ClaudePluginManifest)
    if value.description != claude.description:
        raise ValueError("Antigravity and Claude plugin descriptions must match")
    # Antigravity loads a native plugin's hooks and MCP servers only from these fixed root files.
    msgspec.json.decode((ROOT / "hooks.json").read_bytes(), type=AntigravityHookConfiguration)
    msgspec.json.decode((ROOT / "mcp_config.json").read_bytes(), type=AntigravityMcpConfiguration)


def validate_mcp_configuration() -> None:
    codex = msgspec.json.decode((ROOT / "mcp-codex.json").read_bytes(), type=CodexMcpConfiguration)
    msgspec.json.decode((ROOT / "mcp-claude.json").read_bytes(), type=ClaudeMcpConfiguration)
    launcher = ROOT / "scripts" / "pinboard"
    if not launcher.is_file() or not launcher.stat().st_mode & 0o111:
        raise ValueError("configured MCP launcher must exist and be executable")

    limit = codex.mcp_servers.pinboard.tool_input_schema_max_bytes
    executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
    try:
        registered = server.create_server(executor, execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256))
        tools = asyncio.run(registered.list_tools())
    finally:
        executor.shutdown()
    transition = next(tool for tool in tools if tool.name == server.TRANSITION_TOOL)
    size_bytes = len(msgspec.json.encode(transition.input_schema))
    if size_bytes > limit:
        raise ValueError(f"{transition.name} input schema is {size_bytes} UTF-8 bytes; the Codex limit is {limit}")
    print(f"{transition.name} input schema: {size_bytes} UTF-8 bytes (Codex limit {limit})")


def validate_project_metadata() -> None:
    path = ROOT / "pyproject.toml"
    value = tomllib.loads(path.read_text(encoding="utf-8"))
    try:
        project = msgspec.convert(value["project"], type=ProjectMetadata, strict=True)
    except (KeyError, msgspec.ValidationError) as error:
        raise ValueError(f"{path}: invalid project metadata: {error}") from error
    if (project.name, project.version, project.readme, project.license, project.license_files) != (
        PLUGIN_NAME,
        PROJECT_VERSION,
        "README.md",
        "MIT",
        ("LICENSE",),
    ):
        raise ValueError("distribution identity, readme, or license publication is invalid")
    if project.requires_python != ">=3.15,<3.16":
        raise ValueError("distribution must preserve Python 3.15-only compatibility")
    if project.dependencies != (
        "anyio>=4.16.0",
        "mcp==2.3.0",
        "msgspec>=0.22.0",
    ):
        raise ValueError("runtime dependencies must be exact and limited to AnyIO, MCP and msgspec")
    if project.scripts != EXPECTED_ENTRY_POINTS:
        raise ValueError(
            "project entry points must expose exactly the CLI, local-stdio MCP, Claude hook and Antigravity hook boundaries"
        )


def validate_codex_marketplace() -> None:
    path = ROOT / ".agents" / "plugins" / "marketplace.json"
    value = msgspec.json.decode(path.read_bytes(), type=CodexMarketplaceManifest)
    if len(value.plugins) != 1:
        raise ValueError("Codex marketplace metadata must install the repository-root plugin")
    plugin = value.plugins[0]
    if (
        value.name,
        value.interface.display_name,
        plugin.name,
        plugin.source.source,
        plugin.source.path,
        plugin.policy.installation,
        plugin.policy.authentication,
        plugin.category,
    ) != (PLUGIN_NAME, "Pinboard", PLUGIN_NAME, "local", ".", "AVAILABLE", "ON_INSTALL", "Productivity"):
        raise ValueError("Codex marketplace metadata must install the repository-root plugin")


def validate_claude_marketplace() -> None:
    path = ROOT / ".claude-plugin" / "marketplace.json"
    value = msgspec.json.decode(path.read_bytes(), type=ClaudeMarketplaceManifest)
    if len(value.plugins) != 1:
        raise ValueError("Claude marketplace metadata must install the repository-root plugin")
    plugin = value.plugins[0]
    if (value.name, value.owner.name, plugin.name, plugin.source) != (
        PLUGIN_NAME,
        "Vincent Alsteen",
        PLUGIN_NAME,
        "./",
    ):
        raise ValueError("Claude marketplace metadata must install the repository-root plugin")
    if value.description != plugin.description:
        raise ValueError("Claude marketplace and plugin descriptions must match")


def validate_skill(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if len(lines) < 5 or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError(f"{path}: skill frontmatter is missing")
    end = lines.index("---", 1)
    frontmatter = decode_skill_frontmatter("\n".join(lines[1:end]), path)
    if frontmatter.name != path.parent.name:
        raise ValueError(f"{path}: skill name must match its directory")
    agent = path.parent / "agents" / "openai.yaml"
    agent_metadata = decode_skill_agent(agent.read_text(encoding="utf-8"), agent)
    if agent_metadata.interface.display_name != EXPECTED_SKILL_DISPLAY_NAMES[frontmatter.name]:
        raise ValueError(f"{agent}: display name does not match the public skill identity")


def heading_anchors(path: Path) -> frozenset[str]:
    """GitHub heading anchors outside fenced code blocks."""
    anchors: set[str] = set()
    fenced = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            title = line.lstrip("#").strip().lower()
            anchors.add(re.sub(r"[^\w\- ]", "", title).replace(" ", "-"))
    return frozenset(anchors)


def validate_markdown_links(paths: tuple[Path, ...]) -> None:
    """Every relative Markdown link names an existing file and, when anchored, an existing heading."""
    for path in paths:
        for target in MARKDOWN_LINK.findall(path.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            selected, _, anchor = target.partition("#")
            destination = (path.parent / selected).resolve() if selected else path
            if not destination.exists():
                raise ValueError(f"{path}: link target {target} does not exist")
            if anchor and destination.suffix == ".md" and anchor not in heading_anchors(destination):
                raise ValueError(f"{path}: link anchor {target} names no heading")


def validate_capped_skill_sizes() -> None:
    for name in ANTIGRAVITY_CAPPED_SKILLS:
        size = len((ROOT / "skills" / name / "SKILL.md").read_bytes())
        if size > ANTIGRAVITY_SKILL_BODY_BYTES:
            raise ValueError(
                f"skills/{name}/SKILL.md is {size} bytes; agy truncates skill bodies above {ANTIGRAVITY_SKILL_BODY_BYTES}"
            )


def main() -> None:
    sys.dont_write_bytecode = True
    from instruction_catalog import (  # noqa: PLC0415 - read-only validation disables bytecode writes before loading its compiler
        validate_generated,
        validate_single_owner_prose,
        validate_startup_composition,
    )

    if (ROOT / "LICENSE").read_text(encoding="utf-8") != EXPECTED_LICENSE_TEXT:
        raise ValueError("repository license must exactly match the canonical MIT license text")
    validate_plugin()
    validate_claude_plugin()
    validate_antigravity_plugin()
    validate_mcp_configuration()
    validate_project_metadata()
    validate_codex_marketplace()
    validate_claude_marketplace()
    skill_paths = tuple(sorted((ROOT / "skills").glob("*/SKILL.md")))
    if {path.parent.name for path in skill_paths} != EXPECTED_SKILLS:
        raise ValueError(
            "public skills must be exactly investigate-and-plan, maintaining-agent-guidance, pinboard, pinboard-deliver, pinboard-intake, "
            "repository-readiness, slop-cleanup, and technical-writing"
        )
    for path in skill_paths:
        validate_skill(path)
    validate_capped_skill_sizes()
    validate_single_owner_prose()
    validate_generated()
    validate_startup_composition()
    validate_markdown_links((*sorted(ROOT.glob("*.md")), *sorted((ROOT / "skills").rglob("*.md"))))
    print(
        f"validated Codex, Claude and Antigravity plugins, Codex and Claude marketplaces, and {len(skill_paths)} skills"
    )


if __name__ == "__main__":
    main()
