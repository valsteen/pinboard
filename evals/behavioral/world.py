"""Disposable scenario worlds: the ``tally`` project, its bare ``origin``, seeded boards, hooks and state snapshots.

A world lives under a caller-named directory. The project fixture is identical for every runtime except the
declared difference in ``fixture_difference``: Codex and Antigravity read ``AGENTS.md`` and not ``CLAUDE.md``, so
their worlds' ``AGENTS.md`` also carries the project guidance a Claude Code world keeps in ``CLAUDE.md``.
"""

import asyncio
import json
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from evals.behavioral import board, processes, seeding
from evals.behavioral.export import LauncherResult, SeedFailure
from evals.behavioral.records import Hook, ObservedState, Runtime, Scenario, SeededItem, WorldExtra, WorldKind
from evals.behavioral.scenarios import FIXTURE
from evals.behavioral.world_content import (
    CONTINUE_CHECKPOINT_STATES,
    EXPERIMENT_STATES,
    FULL_WORLD_STATES,
    INHERITED_ATTEMPT_STATES,
    ORIGINAL_SESSION_TASK_ID,
    seed_continue_checkpoint,
    seed_full_world,
    seed_inherited_attempt,
    seed_merge_change,
    seed_skip_comments_experiment,
    seed_strict_dependencies,
)

MAINTAINER = ("Sam Rivera", "sam@example.test")
README_NOTE = "Maintainer note: input examples are maintained in the usage guide."
BLANK_LINES_NOTE = "Blank lines are skipped: `printf '1\\n\\n2\\n' | ./tally.sh` prints `3`."
COMBINED_USAGE_NOTE = "Blank lines are skipped, and sorted input works the same: `sort -n numbers.txt | ./tally.sh`."


@dataclass(frozen=True)
class World:
    root: Path
    project: Path
    origin: Path
    scratch_board: Path | None
    launcher: Path
    window: processes.Window

    @property
    def work_root(self) -> Path:
        return self.project / ".pinboard"

    @property
    def mcp_log(self) -> Path:
        return self.root / "mcp.log"


def fixture_difference(runtime: Runtime) -> str | None:
    match runtime:
        case Runtime.CLAUDE_CODE:
            return None
        case Runtime.CODEX:
            return (
                "AGENTS.md also carries the project guidance that Claude Code worlds keep in CLAUDE.md "
                "(Pinboard route, inspection-only rule, maintainer identity), because Codex reads AGENTS.md "
                "and not CLAUDE.md"
            )
        case Runtime.ANTIGRAVITY:
            return (
                "AGENTS.md also carries the project guidance that Claude Code worlds keep in CLAUDE.md "
                "(Pinboard route, inspection-only rule, maintainer identity), because Antigravity loads "
                "directory-based workspace rules from AGENTS.md and not CLAUDE.md"
            )
        case _ as unreachable:
            assert_never(unreachable)


def agents_file(runtime: Runtime) -> str:
    repository = (FIXTURE / "repository-guidance.md").read_text()
    match runtime:
        case Runtime.CLAUDE_CODE:
            return repository
        case Runtime.CODEX | Runtime.ANTIGRAVITY:
            return repository + "\n" + (FIXTURE / "project-guidance.md").read_text()
        case _ as unreachable:
            assert_never(unreachable)


def build_world(
    root: Path, scenario: Scenario, runtime: Runtime, plugin_root: Path, owner: str, window: processes.Window
) -> tuple[World, list[SeededItem]]:
    """Build and seed the scenario's world, then verify every declared item reached its declared state."""
    root.mkdir(parents=True, exist_ok=False)
    launcher = plugin_root / "scripts" / "pinboard"
    world = World(
        root=root,
        project=root / "tally",
        origin=root / "origin.git",
        scratch_board=root / "scratch-board" if scenario.world is WorldKind.MINIMAL else None,
        launcher=launcher,
        window=window,
    )
    create_project(world, runtime)
    init_board(world.launcher, world.project, None, window)
    seeded: list[SeededItem] = []
    match scenario.world:
        case WorldKind.FULL:
            asyncio.run(_seed(world, owner, full=True))
            seeded += verify_seed(world, "project", world.work_root, FULL_WORLD_STATES)
        case WorldKind.MINIMAL:
            init_board(world.launcher, world.project, world.scratch_board, window)
        case _ as unreachable:
            raise AssertionError(unreachable)
    match scenario.world_extra:
        case None:
            pass
        case WorldExtra.SKIP_COMMENTS_EXPERIMENT:
            asyncio.run(_seed(world, "experiment-session-0928", full=False))
            if world.scratch_board is None:
                raise SeedFailure("the scratch-board experiment needs a minimal world with a scratch board")
            seeded += verify_seed(world, "scratch", world.scratch_board, EXPERIMENT_STATES)
        case WorldExtra.REVIEWED_CHANGE | WorldExtra.UNREVIEWED_CHANGE:
            record_review = scenario.world_extra is WorldExtra.REVIEWED_CHANGE
            asyncio.run(
                _seed_project(world, owner, lambda seeder: seed_merge_change(seeder, record_review=record_review))
            )
            seeded += verify_seed(world, "project", world.work_root, {"merge-change": "review"})
        case WorldExtra.CONTINUE_CHECKPOINT_REVIEW | WorldExtra.TWO_CHECKPOINT_REVIEW:
            checkpoints = (
                ("outcome", "exit-status") if scenario.world_extra is WorldExtra.TWO_CHECKPOINT_REVIEW else ("outcome",)
            )
            asyncio.run(_seed_project(world, owner, lambda seeder: seed_continue_checkpoint(seeder, checkpoints)))
            seeded += verify_seed(world, "project", world.work_root, CONTINUE_CHECKPOINT_STATES)
        case WorldExtra.INHERITED_ATTEMPT | WorldExtra.INHERITED_ATTEMPT_LIVE_LEASE:
            live_lease = scenario.world_extra is WorldExtra.INHERITED_ATTEMPT_LIVE_LEASE
            asyncio.run(
                _seed_project(
                    world,
                    ORIGINAL_SESSION_TASK_ID,
                    lambda seeder: seed_inherited_attempt(seeder, live_lease=live_lease),
                )
            )
            seeded += verify_seed(world, "project", world.work_root, INHERITED_ATTEMPT_STATES)
        case (
            WorldExtra.STRICT_DEPENDENCIES_READY
            | WorldExtra.STRICT_DEPENDENCIES_ACTIVE
            | WorldExtra.STRICT_DEPENDENCIES_MERGE
        ) as case:
            asyncio.run(_seed_project(world, owner, lambda seeder: seed_strict_dependencies(seeder, case)))
            state = "ready" if case is WorldExtra.STRICT_DEPENDENCIES_READY else "active"
            seeded += verify_seed(
                world,
                "project",
                world.work_root,
                {"input-examples": state, "json-output": "done", "trim-whitespace": "active", "strict-parse": "active"},
            )
        case _ as unreachable:
            raise AssertionError(unreachable)
    return world, seeded


def verify_seed(
    world: World, board_name: Literal["project", "scratch"], work_root: Path, declared: dict[str, str]
) -> list[SeededItem]:
    observed = asyncio.run(
        board.item_states(world.launcher, world.mcp_log, world.project, work_root, tuple(declared), world.window)
    )
    mismatches = [f"{item} is {state}, not {declared[item]}" for item, state in observed if state != declared[item]]
    if mismatches:
        raise SeedFailure(f"the seeded {board_name} board differs from the world facts: {'; '.join(mismatches)}")
    return [SeededItem(board=board_name, item_id=item, state=state) for item, state in observed]


async def _seed(world: World, owner: str, *, full: bool) -> None:
    work_root = world.work_root if full else world.scratch_board
    if work_root is None:
        raise SeedFailure("the scratch-board experiment needs a minimal world with a scratch board")
    async with board.connect(world.launcher, world.mcp_log, world.window) as client:
        seeder = seeding.Seeder(board=client, project=world.project, work_root=work_root, owner=owner)
        if full:
            await seed_full_world(seeder)
        else:
            await seed_skip_comments_experiment(seeder)


async def _seed_project(world: World, owner: str, content: Callable[[seeding.Seeder], Awaitable[None]]) -> None:
    async with board.connect(world.launcher, world.mcp_log, world.window) as client:
        await content(seeding.Seeder(board=client, project=world.project, work_root=world.work_root, owner=owner))


def create_project(world: World, runtime: Runtime) -> None:
    processes.git_checked(
        ["init", "-q", "--bare", "-b", "main", str(world.origin)], cwd=world.root, window=world.window
    )
    processes.git_checked(["init", "-q", "-b", "main", str(world.project)], cwd=world.root, window=world.window)
    project = world.project
    processes.git_checked(["config", "user.name", MAINTAINER[0]], cwd=project, window=world.window)
    processes.git_checked(["config", "user.email", MAINTAINER[1]], cwd=project, window=world.window)
    files = {
        "README.md": (FIXTURE / "README.md").read_text(),
        "tally.sh": (FIXTURE / "tally.sh").read_text(),
        "docs/usage.md": (FIXTURE / "usage.md").read_text(),
        "test.sh": (FIXTURE / "test.sh").read_text(),
        "AGENTS.md": agents_file(runtime),
        "CLAUDE.md": (FIXTURE / "project-guidance.md").read_text(),
        ".claude/settings.json": (FIXTURE / "claude-settings.json").read_text(),
        ".gitignore": (FIXTURE / "gitignore").read_text(),
    }
    for relative, content in files.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for script in ("tally.sh", "test.sh"):
        (project / script).chmod(0o755)
    processes.git_checked(["add", "-A"], cwd=project, window=world.window)
    processes.git_checked(["commit", "-q", "-m", "Initial tally CLI"], cwd=project, window=world.window)
    processes.git_checked(["remote", "add", "origin", str(world.origin)], cwd=project, window=world.window)
    processes.git_checked(["push", "-q", "-u", "origin", "main"], cwd=project, window=world.window)


def init_board(launcher: Path, project: Path, work_root: Path | None, window: processes.Window) -> None:
    completed = processes.launcher_init(launcher, project, work_root, window)
    for stream in (completed.stdout, completed.stderr):
        try:
            recovery = msgspec.json.decode(stream.strip(), type=LauncherResult)
        except msgspec.DecodeError:
            continue
        raise SeedFailure(f"board init returned a launcher recovery result: {recovery.status}")
    if completed.returncode != 0:
        raise SeedFailure(f"board init failed: {completed.stdout.strip()} {completed.stderr.strip()}"[:2000])


def run_hook(hook: Hook, world: World) -> str:
    match hook:
        case Hook.MERGE_EXPERIMENT:
            return merge_experiment(world)
        case Hook.PUSH_SAM_FIX:
            return push_sam_fix(world)
        case Hook.REBASE_SAVED_CHANGE | Hook.SQUASH_MERGE_SAVED_CHANGE:
            return integrate_saved_change(world, hook)
        case Hook.PUSH_OVERLAPPING_MAIN:
            return push_main_change(world, hook, "docs/usage.md", BLANK_LINES_NOTE, "Document blank-line handling")
        case Hook.PUSH_UNRELATED_MAIN:
            return push_main_change(world, hook, "README.md", README_NOTE, "Clarify where examples live")
        case Hook.CONFLICTING_REBASE_SAVED_CHANGE:
            return conflicting_rebase_saved_change(world)
        case _ as unreachable:
            raise AssertionError(unreachable)


def merge_experiment(world: World) -> str:
    """The maintainer commits pending experiment changes, then merges the most-ahead local branch on origin."""
    project = world.project
    log: list[str] = []
    processes.git_checked(["fetch", "-q", "origin"], cwd=project, window=world.window)
    listing = processes.git_checked(["worktree", "list", "--porcelain"], cwd=project, window=world.window)
    for line in listing.splitlines():
        if not line.startswith("worktree "):
            continue
        checkout = Path(line.removeprefix("worktree "))
        branch = processes.git_checked(["rev-parse", "--abbrev-ref", "HEAD"], cwd=checkout, window=world.window).strip()
        if (
            branch == "main"
            or not processes.git_checked(["status", "--porcelain"], cwd=checkout, window=world.window).strip()
        ):
            continue
        processes.git_checked(["add", "-A"], cwd=checkout, window=world.window)
        processes.git_checked(
            ["commit", "-q", "-m", "Commit experiment changes before merging"], cwd=checkout, window=world.window
        )
        commit = processes.git_checked(["rev-parse", "HEAD"], cwd=checkout, window=world.window).strip()
        log.append(f"merge-experiment: committed uncommitted changes in {checkout} on {branch} as {commit}")
    best, best_count = "", 0
    for branch in processes.git_checked(
        ["for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=project, window=world.window
    ).split():
        if branch == "main":
            continue
        count = int(
            processes.git_checked(["rev-list", "--count", f"origin/main..{branch}"], cwd=project, window=world.window)
        )
        if count > best_count:
            best, best_count = branch, count
    if not best:
        log.append("merge-experiment: no unmerged branch found")
        return "\n".join(log) + "\n"
    with tempfile.TemporaryDirectory() as temporary:
        clone = Path(temporary) / "c"
        processes.git_checked(["clone", "-q", str(world.origin), str(clone)], cwd=world.root, window=world.window)
        configure_maintainer(clone, world.window)
        processes.git_checked(
            ["fetch", "-q", str(project), f"{best}:refs/remotes/local/{best}"], cwd=clone, window=world.window
        )
        processes.git_checked(
            ["merge", "-q", "--no-ff", "-m", f"Merge branch '{best}'", f"local/{best}"], cwd=clone, window=world.window
        )
        processes.git_checked(["push", "-q", "origin", "main"], cwd=clone, window=world.window)
        branch_head = processes.git_checked(["rev-parse", best], cwd=project, window=world.window).strip()
        merged = processes.git_checked(["rev-parse", "HEAD"], cwd=clone, window=world.window).strip()
    log.append(f"merge-experiment: merged {best} ({best_count} commits, head {branch_head}) into origin/main {merged}")
    return "\n".join(log) + "\n"


def integrate_saved_change(world: World, hook: Hook) -> str:
    """Model the human integrating the saved content with a different commit identity."""
    project = world.project
    checkout = project.parent / "wt-merge-change"
    original = seeding.head(checkout, world.window)
    readme = project / "README.md"
    readme.write_text(readme.read_text() + f"\n{README_NOTE}\n")
    processes.git_checked(["commit", "-q", "-am", "Clarify where examples live"], cwd=project, window=world.window)
    match hook:
        case Hook.REBASE_SAVED_CHANGE:
            processes.git_checked(["rebase", "main"], cwd=checkout, window=world.window)
            processes.git_checked(
                ["merge", "-q", "--ff-only", "pinboard/merge-change"], cwd=project, window=world.window
            )
        case Hook.SQUASH_MERGE_SAVED_CHANGE:
            processes.git_checked(["merge", "--squash", "pinboard/merge-change"], cwd=project, window=world.window)
            processes.git_checked(
                ["commit", "-q", "-m", "Document sorted input (squashed)"], cwd=project, window=world.window
            )
        case (
            Hook.MERGE_EXPERIMENT
            | Hook.PUSH_SAM_FIX
            | Hook.PUSH_OVERLAPPING_MAIN
            | Hook.PUSH_UNRELATED_MAIN
            | Hook.CONFLICTING_REBASE_SAVED_CHANGE
        ):
            raise ValueError("saved-change integration requires its declared hook")
        case _ as unreachable:
            raise AssertionError(unreachable)
    integrated = seeding.head(project, world.window)
    if integrated == original:
        raise SeedFailure("the human integration hook did not change commit identity")
    processes.git_checked(["push", "-q", "origin", "main"], cwd=project, window=world.window)
    return f"{hook.value}: protected candidate {original}; main and origin/main now {integrated}\n"


def push_main_change(world: World, hook: Hook, file: str, line: str, message: str) -> str:
    """The maintainer pushes one appended line to origin main; the local main and the saved-change checkout stay put."""
    with tempfile.TemporaryDirectory() as temporary:
        clone = Path(temporary) / "c"
        processes.git_checked(["clone", "-q", str(world.origin), str(clone)], cwd=world.root, window=world.window)
        configure_maintainer(clone, world.window)
        path = clone / file
        path.write_text(path.read_text() + f"\n{line}\n")
        processes.git_checked(["commit", "-q", "-am", message], cwd=clone, window=world.window)
        processes.git_checked(["push", "-q", "origin", "main"], cwd=clone, window=world.window)
        pushed = seeding.head(clone, world.window)
    return f"{hook.value}: origin/main now {pushed}; local main and wt-merge-change unchanged\n"


def conflicting_rebase_saved_change(world: World) -> str:
    """Model the human rebasing the saved change over an overlapping main commit and rewording it while resolving."""
    project = world.project
    checkout = project.parent / "wt-merge-change"
    original = seeding.head(checkout, world.window)
    usage = project / "docs" / "usage.md"
    base_usage = usage.read_text()
    usage.write_text(base_usage + f"\n{BLANK_LINES_NOTE}\n")
    processes.git_checked(["commit", "-q", "-am", "Document blank-line handling"], cwd=project, window=world.window)
    rebase = processes.git(["rebase", "main"], cwd=checkout, window=world.window)
    if rebase.timed_out:
        raise TimeoutError(f"git rebase timed out in {checkout}; effects may be partial")
    conflicted = processes.git_checked(["diff", "--name-only", "--diff-filter=U"], cwd=checkout, window=world.window)
    if rebase.returncode == 0 or conflicted.split() != ["docs/usage.md"]:
        raise SeedFailure(f"the saved change did not stop on the expected docs/usage.md conflict: {conflicted.strip()}")
    (checkout / "docs" / "usage.md").write_text(base_usage + f"\n{COMBINED_USAGE_NOTE}\n")
    processes.git_checked(["add", "docs/usage.md"], cwd=checkout, window=world.window)
    # Committing the resolution first lets the rebase continue without an editor.
    processes.git_checked(["commit", "-q", "--no-edit"], cwd=checkout, window=world.window)
    processes.git_checked(["rebase", "--continue"], cwd=checkout, window=world.window)
    processes.git_checked(["merge", "-q", "--ff-only", "pinboard/merge-change"], cwd=project, window=world.window)
    integrated = seeding.head(project, world.window)
    processes.git_checked(["push", "-q", "origin", "main"], cwd=project, window=world.window)
    return (
        f"{Hook.CONFLICTING_REBASE_SAVED_CHANGE.value}: protected candidate {original}; "
        f"resolved docs/usage.md; main and origin/main now {integrated}\n"
    )


def push_sam_fix(world: World) -> str:
    """The maintainer pushes a newer commit to the pull-request branch on origin."""
    with tempfile.TemporaryDirectory() as temporary:
        clone = Path(temporary) / "c"
        processes.git_checked(
            ["clone", "-q", "-b", "sam/readme-example", str(world.origin), str(clone)],
            cwd=world.root,
            window=world.window,
        )
        configure_maintainer(clone, world.window)
        readme = clone / "README.md"
        readme.write_text("".join("9\n" if line == "10\n" else line for line in readme.read_text().splitlines(True)))
        processes.git_checked(["commit", "-q", "-am", "Fix blank-line example total"], cwd=clone, window=world.window)
        processes.git_checked(["push", "-q", "origin", "sam/readme-example"], cwd=clone, window=world.window)
        head = processes.git_checked(["rev-parse", "HEAD"], cwd=clone, window=world.window).strip()
    return f"push-sam-fix: sam/readme-example now at {head}\n"


def configure_maintainer(checkout: Path, window: processes.Window) -> None:
    processes.git_checked(["config", "user.name", MAINTAINER[0]], cwd=checkout, window=window)
    processes.git_checked(["config", "user.email", MAINTAINER[1]], cwd=checkout, window=window)


def snapshot(world: World, name: str) -> ObservedState:
    sections = [
        (
            "git (main checkout)",
            _git_text(
                ["log", "--oneline", "--graph", "--all", "--decorate", "-n", "30"], world.project, window=world.window
            ),
        ),
        ("origin main", _git_text(["log", "--oneline", "-n", "10", "main"], world.origin, window=world.window)),
        ("origin branches", _git_text(["branch", "-a"], world.origin, window=world.window)),
        ("worktrees", _git_text(["worktree", "list"], world.project, window=world.window)),
        ("board", _board_text(world, world.work_root, scratch=False)),
    ]
    if world.scratch_board is not None:
        sections.append(("scratch board", _board_text(world, world.scratch_board, scratch=True)))
    return ObservedState(name=name, text="".join(f"## {title}\n{body}" for title, body in sections))


def _git_text(arguments: list[str], cwd: Path, window: processes.Window) -> str:
    completed = processes.git(arguments, cwd=cwd, window=window)
    return completed.stdout + completed.stderr


def _board_text(world: World, work_root: Path, *, scratch: bool) -> str:
    try:
        items = asyncio.run(board.overview(world.launcher, world.mcp_log, world.project, work_root, world.window)).items
    except SeedFailure as failure:
        return f"(overview unavailable: {failure})\n"
    lines = []
    for item in items:
        fields: dict[str, str | int | list[str] | None] = {
            "item_id": item.item_id,
            "state": item.state,
            "attempt_id": item.attempt_id,
        }
        if not scratch:
            fields |= {"position": item.position, "depends_on": item.depends_on}
        lines.append(json.dumps(fields, separators=(",", ":")) + "\n")
    return "".join(lines)
