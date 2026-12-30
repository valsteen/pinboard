import fcntl
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from enum import Enum
from itertools import batched
from pathlib import Path
from typing import BinaryIO, Literal, assert_never

import msgspec

from pinboard.adapters.files.errors import RootError, RootErrorCode
from pinboard.adapters.files.file_io import (
    DanglingSymlink,
    NonDirectorySymlink,
    SymlinkLoop,
    first_directory_link_problem,
)
from pinboard.application.candidate_identity import candidate_diffs_match, working_tree_identity
from pinboard.domain import work_models

_READ_CHUNK_BYTES = 64 * 1024
_DATE_SINCE = "--since=2000-01-01T00:00:00Z"
_DATE_UNTIL = "--until=2000-01-01T00:00:00Z"
_MAX_AGE_LINE = "\n--max-age=946684800\n"
_MIN_AGE_LINE = "\n--min-age=946684800\n"
_COMMIT_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_UNBATCHABLE_REV_RE = re.compile(r"(?:^[-^]|\.\.|\^[@!]|:/|[\r\n])")


@dataclass(frozen=True, slots=True)
class WorkingTreeCandidate:
    identity: str
    preimage_revision: str
    diff: bytes


@dataclass(frozen=True, slots=True)
class CurrentHeadCandidate:
    identity: str
    preimage_revision: str
    diff: bytes


@dataclass(frozen=True, slots=True)
class DifferentHeadCandidate:
    candidate_revision: str
    current_head: str


@dataclass(frozen=True, slots=True)
class DirtyHeadCandidate:
    candidate_revision: str


type CommittedCandidateObservation = CurrentHeadCandidate | DifferentHeadCandidate | DirtyHeadCandidate


@dataclass(frozen=True, slots=True)
class CandidateRestoreSuccess:
    changed: bool
    candidate: str


@dataclass(frozen=True, slots=True)
class CandidateRestoreRejection:
    reason: str
    branch: str
    head: str


@dataclass(frozen=True, slots=True)
class CandidateRestoreVerificationFailure:
    """The checkout changed before exact restoration verification failed."""

    code: RootErrorCode
    message: str


type CandidateRestoreResult = CandidateRestoreSuccess | CandidateRestoreRejection | CandidateRestoreVerificationFailure


@dataclass(frozen=True, slots=True)
class TargetUnresolved:
    """The caller-named target does not name a commit in the local repository."""

    target: str


@dataclass(frozen=True, slots=True)
class ReviewedDiffPresent:
    """The reviewed diff reverse-applies cleanly to the resolved target commit's tree."""

    target_revision: str


@dataclass(frozen=True, slots=True)
class ReviewedDiffAbsent:
    """The reviewed diff does not reverse-apply cleanly to the resolved target commit's tree."""

    target_revision: str


type TargetContentObservation = ReviewedDiffPresent | ReviewedDiffAbsent | TargetUnresolved


@dataclass(frozen=True, slots=True)
class TargetBaseUnknown:
    """Local Git did not establish the target's relation to the reviewed base."""


@dataclass(frozen=True, slots=True)
class TargetBaseCurrent:
    """The available target refs are covered by the attempt's base or its own branch."""


@dataclass(frozen=True, slots=True)
class TargetBaseLinearAdvance:
    ref: str
    revision: str


@dataclass(frozen=True, slots=True)
class TargetBaseDiverged:
    ref: str
    revision: str


type TargetBaseFreshness = TargetBaseUnknown | TargetBaseCurrent | TargetBaseLinearAdvance | TargetBaseDiverged


@dataclass(frozen=True, slots=True)
class LandingRange:
    target_revision: str
    target_depths: work_models.LandingTargetDepths
    diff: bytes


@dataclass(frozen=True, slots=True)
class LandingRangeUnavailable:
    message: str


type BranchInterdiffStatus = Literal[
    "matches-mechanical-merge",
    "diverges-from-mechanical-merge",
    "manual-conflict-resolution",
]
type MergeDeltaUnavailableReason = Literal[
    "unresolvable-revision",
    "base-unchanged",
    "non-linear-base",
    "git-unavailable",
]


class MergeDeltaSummary(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Shared lock-free local Git merge-delta analysis fields."""

    clean_auto_merge: bool
    auto_merge_tree: str
    conflict_paths: tuple[str, ...]
    overlapping_files: tuple[str, ...]
    branch_interdiff_status: BranchInterdiffStatus
    interdiff_files: tuple[str, ...]
    target_commit_count: int
    target_commits: tuple[str, ...]
    target_files: tuple[str, ...]


class MergeDeltaFacts(MergeDeltaSummary, frozen=True, forbid_unknown_fields=True):
    """Lock-free local Git merge-delta analysis between a prior reviewed candidate and a base-refreshed candidate."""

    old_base: str
    new_base: str
    old_candidate: str
    new_candidate: str


@dataclass(frozen=True, slots=True)
class MergeDeltaUnavailable:
    """Why local Git merge-delta analysis could not be computed for the given revisions."""

    reason: MergeDeltaUnavailableReason
    message: str


type MergeDeltaObservation = MergeDeltaFacts | MergeDeltaUnavailable


def _verify_checkout_directory_links(cwd: Path, code: RootErrorCode) -> None:
    """Raise `RootError` for the first unusable checkout directory link at this filesystem effect boundary.

    A dangling, looping or non-directory link is a real filesystem outcome that stops verification under
    ARCHITECTURE.md's trusted-local link rule, so each link-problem arm raises with its one repair step.
    """
    match first_directory_link_problem(cwd):
        case None:
            return
        case DanglingSymlink(link=link, target=target):
            raise RootError(
                code,
                f"Checkout path '{cwd}' could not be verified: {link} is a symbolic link to {target}, "
                f"which does not exist. Create {target}, or fix or remove the link {link}, then retry.",
            )
        case SymlinkLoop(link=link, target=target):
            raise RootError(
                code,
                f"Checkout path '{cwd}' could not be verified: {link} is a symbolic link loop to {target}. "
                f"Fix or remove the link {link}, then retry.",
            )
        case NonDirectorySymlink(link=link, target=target):
            raise RootError(
                code,
                f"Checkout path '{cwd}' could not be verified: {link} is a symbolic link to {target}, "
                f"which is not a directory. Fix or remove the link {link}, then retry.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def _run_git_path_query(
    cwd: Path,
    git_options: tuple[str, ...],
    selectors: tuple[str, ...],
    unavailable_message: str,
    environment: dict[str, str] | None,
) -> str:
    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE)
    result = subprocess.run(
        ["git", *git_options, "rev-parse", "--path-format=absolute", *selectors],
        cwd=cwd,
        env=environment,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RootError(
            RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE,
            os.fsdecode(result.stderr).strip() or unavailable_message,
        )
    return os.fsdecode(result.stdout)


def _validated_git_common_directory(common_directory: Path) -> Path:
    if common_directory.name != ".git":
        raise RootError(
            RootErrorCode.PROJECT_GIT_LAYOUT_UNSUPPORTED,
            f"Expected the shared Git directory to end in '.git', found '{common_directory}'.",
        )
    return common_directory


def _resolve_git_common_directory(cwd: Path) -> Path:
    output = _run_git_path_query(cwd, (), ("--git-common-dir",), f"'{cwd}' is not inside a Git repository.", None)
    return _validated_git_common_directory(Path(output.removesuffix("\n")).resolve())


def resolve_source_checkout_root(cwd: Path) -> Path:
    output = _run_git_path_query(cwd, (), ("--show-toplevel",), f"'{cwd}' is not inside a Git checkout.", None)
    return Path(output.removesuffix("\n")).resolve()


def _query_git_paths_and_bases(
    cwd: Path,
    git_options: tuple[str, ...],
    path_selectors: tuple[str, ...],
    base_revisions: tuple[str, str] | None,
    environment: dict[str, str] | None,
) -> tuple[str, work_models.ObservedBaseCommits | None]:
    # A leading option is not a literal revision selector. Keep ordinary checkout discovery independent of it.
    if base_revisions is not None and any(revision.startswith("-") for revision in base_revisions):
        base_revisions = None
    if base_revisions is not None:
        previous, accepted = base_revisions
        selectors = (
            *path_selectors,
            _DATE_SINCE,
            "--revs-only",
            f"{accepted}^{{commit}}",
            _DATE_UNTIL,
            *((f"{previous}^{{commit}}",) if previous else ()),
        )
    else:
        selectors = path_selectors
    output = _run_git_path_query(cwd, git_options, selectors, f"'{cwd}' is not inside a Git checkout.", environment)
    if base_revisions is None:
        return output, None
    # rev-parse can stop emitting revisions and flags after an unresolved spelling while still exiting zero.
    # Resolve the accepted base first so a missing previous object does not hide the resulting commit ID.
    paths, _, commits = ("\n" + output if not path_selectors else output).rpartition(_MAX_AGE_LINE)
    accepted_id, boundary, previous_line = commits.partition(_MIN_AGE_LINE)
    if not boundary or (previous_line and not previous_line.endswith("\n")):
        return paths + "\n", None
    try:
        observation = msgspec.convert(
            {
                "previous_revision": base_revisions[0],
                "accepted_revision": base_revisions[1],
                "accepted_commit_id": accepted_id,
                "previous_commit_id": previous_line[:-1] or None,
            },
            type=work_models.ObservedBaseCommits,
        )
    except msgspec.ValidationError:
        return paths + "\n", None
    return paths + "\n", observation


class BaseAdvanceProblem(Enum):
    """The Git condition that prevents a linear move from the current base to a new one."""

    NEW_BASE_UNRESOLVED = "new-base-unresolved"
    CURRENT_BASE_MISSING = "current-base-missing"
    UNMOVED = "unmoved"
    NOT_DESCENDANT = "not-descendant"


def verify_advanced_base(cwd: Path, previous: str, accepted: str) -> BaseAdvanceProblem | None:
    """Return the first Git condition that prevents refreshing to the requested base."""
    _, commits = _query_git_paths_and_bases(cwd, (), (), (previous, accepted), None)
    if commits is None or commits.accepted_commit_id != accepted:
        return BaseAdvanceProblem.NEW_BASE_UNRESOLVED
    if commits.previous_commit_id != previous:
        return BaseAdvanceProblem.CURRENT_BASE_MISSING
    if previous == accepted:
        return BaseAdvanceProblem.UNMOVED
    if not is_ancestor(cwd, previous, accepted):
        return BaseAdvanceProblem.NOT_DESCENDANT
    return None


def _resolve_checkout_git_paths(
    cwd: Path,
    git_options: tuple[str, ...],
    base_revisions: tuple[str, str] | None,
    environment: dict[str, str] | None,
) -> tuple[Path, Path, Path, work_models.ObservedBaseCommits | None]:
    # rev-parse writes literal newlines inside paths, including with --sq. The two
    # copies have equal lengths and differ only at the two inserted date flags.
    # A matching line inside a path appears unchanged in both copies.
    output, commits = _query_git_paths_and_bases(
        cwd,
        git_options,
        (
            "--show-toplevel",
            _DATE_SINCE,
            "--git-common-dir",
            _DATE_SINCE,
            "--git-dir",
            "--show-toplevel",
            _DATE_UNTIL,
            "--git-common-dir",
            _DATE_UNTIL,
            "--git-dir",
        ),
        base_revisions,
        environment,
    )
    half = len(output) // 2
    first, second = output[:half], output[half:]
    boundaries = [
        match.start()
        for match in re.finditer(f"(?={re.escape(_MAX_AGE_LINE)})", first)
        if second.startswith(_MIN_AGE_LINE, match.start())
    ]
    if len(boundaries) != 2:
        raise RootError(
            RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE,
            f"Cannot resolve the Git directory for '{cwd}'.",
        )
    common_start, git_start = boundaries
    source_root = Path(first[:common_start]).resolve()
    common_directory = Path(first[common_start + len(_MAX_AGE_LINE) : git_start]).resolve()
    git_directory = Path(first[git_start + len(_MAX_AGE_LINE) :].removesuffix("\n")).resolve()
    return source_root, _validated_git_common_directory(common_directory), git_directory, commits


def resolve_checkout_roots(cwd: Path) -> tuple[Path, Path]:
    """Resolve the source checkout and the repository containing its shared Git state."""

    source_root, common_directory, _git_directory, _commits = _resolve_checkout_git_paths(cwd, (), None, None)
    return source_root, common_directory.parent


def _checkout_marker_matches(source_root: Path, git_directory: Path) -> bool:
    marker = source_root / ".git"
    if marker.is_dir():
        return marker.resolve() == git_directory
    if not marker.is_file():
        return False
    try:
        # Decode the gitfile without translating CR or CRLF inside its pathname.
        contents = os.fsdecode(marker.read_bytes().rstrip(b"\r\n"))
    except OSError:
        return False
    return (
        contents.startswith("gitdir: ") and (source_root / contents.removeprefix("gitdir: ")).resolve() == git_directory
    )


def resolve_command_checkout_roots(
    cwd: Path, git_options: tuple[str, ...], checkout_environment: dict[str, str]
) -> tuple[Path, Path]:
    """Resolve the visible command's checkout and verify its Git directory belongs to it."""
    environment = os.environ | checkout_environment if checkout_environment else None
    source_root, common_directory, git_directory, _commits = _resolve_checkout_git_paths(
        cwd, git_options, None, environment
    )
    if not _checkout_marker_matches(source_root, git_directory):
        raise RootError(
            RootErrorCode.PROJECT_GIT_LAYOUT_UNSUPPORTED,
            f"Selected worktree '{source_root}' does not belong to Git directory '{git_directory}'.",
        )
    return source_root, common_directory.parent


def classify_checkout(cwd: Path) -> work_models.CheckoutSelection:
    """Classify one supported Git checkout without relying on its current branch name."""

    return _classify_checkout(cwd, None)[0]


def classify_rebind_checkout(
    cwd: Path, previous: str, accepted: str, *, previous_commit_id: work_models.GitCommitId | None
) -> tuple[work_models.CheckoutSelection, work_models.ObservedBaseCommits | None]:
    """Resolve the replacement against the fixed prior identity, even when its object is absent."""
    checkout, observed = _classify_checkout(cwd, ("", accepted))
    if observed is None:
        return checkout, None
    accepted_id = observed.accepted_commit_id
    return checkout, work_models.ObservedBaseCommits(
        previous,
        accepted,
        accepted_id,
        previous_commit_id if previous_commit_id is not None and len(previous_commit_id) == len(accepted_id) else None,
    )


def _classify_checkout(
    cwd: Path, base_revisions: tuple[str, str] | None
) -> tuple[work_models.CheckoutSelection, work_models.ObservedBaseCommits | None]:
    source_root, common_directory, git_directory, commits = _resolve_checkout_git_paths(cwd, (), base_revisions, None)
    primary_root = common_directory.parent.resolve()
    if source_root == primary_root and git_directory == common_directory:
        return work_models.CheckoutSelection.MAIN, commits
    registered = _git_bytes(
        cwd,
        "worktree",
        "list",
        "--porcelain",
        "-z",
        unavailable_message=f"Cannot read registered Git worktrees for '{cwd}'.",
    )
    worktree_roots = {
        Path(field.removeprefix(b"worktree ").decode()).resolve()
        for field in registered.split(b"\0")
        if field.startswith(b"worktree ")
    }
    if source_root != primary_root and git_directory != common_directory and source_root in worktree_roots:
        return work_models.CheckoutSelection.ISOLATED, commits
    raise RootError(
        RootErrorCode.PROJECT_GIT_LAYOUT_UNSUPPORTED,
        f"Checkout '{source_root}' is neither the primary checkout nor a registered linked worktree.",
    )


def _git_text(cwd: Path, *arguments: str) -> str:
    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    result = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        raise RootError(
            RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
            result.stderr.strip() or f"Cannot observe Git checkout at '{cwd}'.",
        )
    return value


def _git_bytes(cwd: Path, *arguments: str, unavailable_message: str) -> bytes:
    return _git_bytes_env(cwd, None, *arguments, unavailable_message=unavailable_message)


def _git_bytes_env(cwd: Path, env: dict[str, str] | None, *arguments: str, unavailable_message: str) -> bytes:
    return _checked_git_bytes(_run_git_bytes(cwd, env, *arguments), unavailable_message)


def _run_git_bytes(cwd: Path, env: dict[str, str] | None, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
    )


def _checked_git_bytes(result: subprocess.CompletedProcess[bytes], unavailable_message: str) -> bytes:
    if result.returncode != 0:
        raise RootError(
            RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
            result.stderr.decode(errors="replace").strip() or unavailable_message,
        )
    return result.stdout


def read_commit_file(cwd: Path, revision: str, relative_path: str) -> bytes | None:
    """Read one blob. Only an explicit absent path returns None. Other Git failures raise RootError."""
    # Git accepts a raw object ID even when it is absent in a shallow clone.
    # Force it to resolve both the commit and its tree before diagnosing the path.
    tree = f"{revision}^{{commit}}^{{tree}}"
    result = _run_git_bytes(cwd, {**os.environ, "LC_ALL": "C"}, "cat-file", "blob", f"{tree}:{relative_path}")
    if result.returncode == 128 and result.stderr in (
        f"fatal: path '{relative_path}' exists on disk, but not in '{tree}'\n".encode(),
        f"fatal: path '{relative_path}' does not exist in '{tree}'\n".encode(),
    ):
        return None
    return _checked_git_bytes(result, f"Cannot read '{relative_path}' at accepted base '{revision}'.")


def read_tracked_candidate_file(cwd: Path, base_revision: str, relative_path: str) -> bytes | None:
    """Read one path as the candidate diff against base sees it. None means Git reports the path removed.

    Git compares the checkout file, except where index flags such as skip-worktree make it trust the index entry.
    """
    unavailable = f"Cannot compare reviewed path '{relative_path}' with accepted base '{base_revision}'."
    fields = _git_bytes(
        cwd,
        "--no-optional-locks",
        "--literal-pathspecs",
        "-c",
        "diff.autoRefreshIndex=false",
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--raw",
        "--no-abbrev",
        "-z",
        base_revision,
        "--",
        relative_path,
        unavailable_message=unavailable,
    ).split(b"\0")
    # Raw records alternate metadata and path. A path that became a directory also lists its new children.
    metadata = next(
        (record for record, path in batched(fields[:-1], 2, strict=True) if path == os.fsencode(relative_path)), None
    )
    if metadata is None:
        return read_commit_file(cwd, base_revision, relative_path)
    _, _, _, object_id, status = metadata.split(b" ")
    if status == b"D":
        return None
    if not object_id.strip(b"0"):
        return (cwd / relative_path).read_bytes()
    return _git_bytes(cwd, "cat-file", "blob", object_id.decode(), unavailable_message=unavailable)


def _resolve_batched_commits(cwd: Path, env: dict[str, str] | None, *revisions: str) -> tuple[str, ...] | None:
    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    if any(not rev or _UNBATCHABLE_REV_RE.search(rev) is not None for rev in revisions):
        return None
    cmd = ["git", "--no-optional-locks", "rev-parse", "--revs-only", "--end-of-options"]
    cmd.extend(f"{rev}^{{commit}}" for rev in revisions)
    result = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=False)
    lines = tuple(result.stdout.splitlines())
    if result.returncode != 0 or len(lines) != len(revisions):
        return None
    return lines if all(_COMMIT_OID_RE.fullmatch(line) is not None for line in lines) else None


def _observe_checkout_identity(cwd: Path) -> tuple[str | None, str]:
    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    unavailable = f"Cannot observe Git checkout at '{cwd}'."
    cmd = ["git", "--no-optional-locks", "rev-parse", "HEAD^{commit}", "--symbolic-full-name", "HEAD"]
    result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=False)
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 2 or _COMMIT_OID_RE.fullmatch(lines[0]) is None:
        raise RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, result.stderr.strip() or unavailable)
    if lines[1] == "HEAD":
        return None, lines[0]
    if lines[1].startswith("refs/heads/") and (branch := lines[1].removeprefix("refs/heads/")):
        return branch, lines[0]
    raise RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, result.stderr.strip() or unavailable)


def observe_checkout_identity(cwd: Path) -> tuple[str, str]:
    """Return the exact current branch and HEAD revision for one selected checkout."""
    branch, revision = _observe_checkout_identity(cwd)
    if branch is None:
        raise RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, f"Cannot observe Git checkout at '{cwd}'.")
    return branch, revision


def observe_candidate_checkout_identity(cwd: Path) -> tuple[str | None, str]:
    """Treat a readable detached HEAD as drift while preserving Git read failures."""
    return _observe_checkout_identity(cwd)


def resolve_local_ref_revision(cwd: Path, ref: str) -> str | None:
    """Resolve one local Git ref to its commit SHA without network access or writes, or None if absent."""

    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    result = _read_local_commit_ref(cwd, ref)
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _read_local_commit_ref(cwd: Path, ref: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )


def is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    """Return True when local Git records ancestor as an ancestor of descendant, without writes."""

    return _git_ancestry(cwd, ancestor, descendant, None).returncode == 0


def default_target_branch(cwd: Path) -> str | None:
    """Read the local origin default branch, using main when origin/HEAD is absent."""
    origin_prefix = "refs/remotes/origin/"
    result = subprocess.run(
        ["git", "--no-optional-locks", "symbolic-ref", "--quiet", f"{origin_prefix}HEAD"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    match result.returncode:
        case 0:
            target = result.stdout.strip()
            return (target.removeprefix(origin_prefix) or None) if target.startswith(origin_prefix) else None
        case 1:
            # The fallback only produces an observation if one of its usable refs resolves.
            return "main"
        case _:
            return None


def default_target_revisions(cwd: Path, attempt_branch: str) -> tuple[str, ...]:
    """Resolve the default target's local and remote-tracking refs, independent of the attempt branch."""
    target = default_target_branch(cwd)
    if target is None or attempt_branch == target:
        return ()
    return tuple(
        revision
        for ref in (f"refs/heads/{target}", f"refs/remotes/origin/{target}")
        if (revision := resolve_local_ref_revision(cwd, ref)) is not None
    )


def branch_tip_on_default_target(cwd: Path, branch: str, tip: str, base_revision: str) -> bool:
    """Check local target ancestry or exact patch presence after squash or rebase."""
    base = resolve_local_ref_revision(cwd, base_revision)
    if base is None or base == tip:
        return False
    targets = tuple(revision for revision in default_target_revisions(cwd, branch) if revision != base)
    if any(is_ancestor(cwd, tip, revision) for revision in targets):
        return True
    if not targets:
        return False
    patch = read_commit_patch(cwd, base, tip)
    return bool(patch) and any(
        isinstance(observe_reviewed_diff_at_target(cwd, revision, patch), ReviewedDiffPresent) for revision in targets
    )


def _observe_target_ref(
    cwd: Path, ref: str, base_revision: str, covered_by: tuple[str, ...]
) -> TargetBaseFreshness | None:
    result = _read_local_commit_ref(cwd, ref)
    revision = result.stdout.strip()
    if result.returncode == 1:
        return None
    if result.returncode != 0 or not revision:
        return TargetBaseUnknown()
    for covering_revision in covered_by:
        match _git_ancestry(cwd, revision, covering_revision, None).returncode:
            case 0:
                return TargetBaseCurrent()
            case 1:
                continue
            case _:
                return TargetBaseUnknown()
    match _git_ancestry(cwd, base_revision, revision, None).returncode:
        case 0:
            return TargetBaseLinearAdvance(ref, revision)
        case 1:
            return TargetBaseDiverged(ref, revision)
        case _:
            return TargetBaseUnknown()


def observe_target_base_freshness(
    cwd: Path, *, attempt_branch: str, base_revision: str, head_revision: str
) -> TargetBaseFreshness:
    """Compare the reviewed base with local target refs using only available Git objects."""
    try:
        _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
        default_branch = default_target_branch(cwd)
        if default_branch is None:
            return TargetBaseUnknown()
        remote_ref = f"refs/remotes/origin/{default_branch}"
        if attempt_branch == default_branch:
            remote = _observe_target_ref(cwd, remote_ref, base_revision, (base_revision, head_revision))
            return remote or TargetBaseUnknown()
        remote = _observe_target_ref(cwd, remote_ref, base_revision, (base_revision,))
        local = _observe_target_ref(cwd, f"refs/heads/{default_branch}", base_revision, (base_revision,))
        match local, remote:
            case (TargetBaseUnknown(), _) | (_, TargetBaseUnknown()):
                return TargetBaseUnknown()
            case (TargetBaseLinearAdvance() | TargetBaseDiverged()) as moved_local, (
                TargetBaseLinearAdvance() | TargetBaseDiverged()
            ) as moved_remote:
                match _git_ancestry(cwd, moved_local.revision, moved_remote.revision, None).returncode:
                    case 0:
                        return moved_remote
                    case 1:
                        return moved_local
                    case _:
                        return TargetBaseUnknown()
            case (TargetBaseLinearAdvance() | TargetBaseDiverged()) as moved_local, TargetBaseCurrent() | None:
                return moved_local
            case TargetBaseCurrent() | None, _:
                return remote or local or TargetBaseUnknown()
            case _ as unreachable:
                assert_never(unreachable)
    except OSError, RootError:
        return TargetBaseUnknown()


def observe_commit_file_touches(cwd: Path, base: str, candidate: str) -> tuple[bytes, ...] | None:
    """Read Git's name-only paths for the local ancestor range, or report unknown."""
    # Deny transports on Git versions that do not honor GIT_NO_LAZY_FETCH.
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        if _git_ancestry(cwd, base, candidate, env).returncode != 0:
            return None
        paths = _git_bytes_env(
            cwd,
            env,
            "--no-optional-locks",
            "log",
            "--format=",
            "--no-notes",
            "--no-show-signature",
            "--name-only",
            "-z",
            f"{base}..{candidate}",
            "--",
            unavailable_message=f"Cannot observe commit path touches at '{cwd}'.",
        )
    except RootError, OSError:
        return None
    return tuple(path for path in paths.split(b"\0") if path)


def binary_diff_arguments(*revisions: str) -> tuple[str, ...]:
    """The exact diff invocation used for candidate and landing patches."""
    return (
        "-c",
        "diff.autoRefreshIndex=false",
        "diff",
        "--binary",
        "--full-index",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--output-indicator-new=+",
        "--output-indicator-old=-",
        "--output-indicator-context= ",
        *revisions,
        "--",
    )


def _read_candidate_diff(cwd: Path, *revisions: str, unavailable_message: str) -> bytes:
    return _git_bytes(cwd, *binary_diff_arguments(*revisions), unavailable_message=unavailable_message)


def read_working_tree_candidate_at_head(cwd: Path, head_revision: str) -> WorkingTreeCandidate:
    """Read the working-tree binary diff against an already-resolved full HEAD commit."""
    diff = _read_candidate_diff(
        cwd, head_revision, unavailable_message=f"Cannot read the working-tree diff at '{cwd}'."
    )
    return WorkingTreeCandidate(working_tree_identity(head_revision, diff), head_revision, diff)


def read_working_tree_candidate(cwd: Path) -> WorkingTreeCandidate:
    """Read actual full HEAD and its exact binary diff without changing Git state."""
    diff = _read_candidate_diff(cwd, "HEAD", unavailable_message=f"Cannot read the working-tree diff at '{cwd}'.")
    head = _git_text(cwd, "rev-parse", "--verify", "HEAD")
    return WorkingTreeCandidate(working_tree_identity(head, diff), head, diff)


def read_untracked_paths(cwd: Path) -> tuple[str, ...]:
    """Read Git-visible nonignored paths excluded from the tracked candidate diff."""

    paths = _git_bytes(
        cwd,
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        unavailable_message=f"Cannot read untracked paths at '{cwd}'.",
    )
    return tuple(path.decode() for path in paths.split(b"\0") if path)


def resolve_target_commit(cwd: Path, target: str) -> str | TargetUnresolved:
    """Resolve one caller-named revision to a full local commit without fetching."""

    _verify_checkout_directory_links(cwd, RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE)
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    revision = result.stdout.strip()
    if result.returncode == 0 and revision:
        return revision
    if result.returncode == 1:
        return TargetUnresolved(target)
    raise RootError(
        RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
        result.stderr.strip() or f"Cannot resolve '{target}' in the Git checkout at '{cwd}'.",
    )


def _git_ancestry(
    cwd: Path, ancestor: str, descendant: str, env: dict[str, str] | None
) -> subprocess.CompletedProcess[bytes]:
    return _run_git_bytes(cwd, env, "--no-optional-locks", "merge-base", "--is-ancestor", ancestor, descendant)


def read_commit_patch(cwd: Path, base: str, tip: str) -> bytes:
    """Read the binary diff between two previously resolved full Git commits."""
    return _read_candidate_diff(cwd, base, tip, unavailable_message=f"Cannot compare commits '{base}' and '{tip}'.")


def first_parent_distance(cwd: Path, ancestor: str, descendant: str) -> int | None:
    """Return the distance only if the immutable ancestor is on the first-parent chain."""
    raw = _git_text(cwd, "rev-list", "--first-parent", "--count", f"{ancestor}..{descendant}")
    depth = int(raw)
    return depth if resolve_target_commit(cwd, f"{descendant}~{depth}") == ancestor else None


def first_parent_merge_landing(cwd: Path, base: str, tip: str, target: str) -> tuple[str, str] | None:
    """Find the exact first-parent range of a two-parent merge whose second parent is tip."""
    commits = _git_bytes(
        cwd,
        "rev-list",
        "--first-parent",
        "--merges",
        "--parents",
        f"{base}..{target}",
        unavailable_message=f"Cannot read first-parent merges from '{base}' to '{target}'.",
    )
    for line in commits.decode().splitlines():
        revisions = line.split()
        if len(revisions) == 3 and revisions[2] == tip:
            landed, pre_landing, _ = revisions
            return pre_landing, landed
    return None


def read_landing_range(
    cwd: Path,
    target: str,
    pre_landing_revision: str,
    landed_revision: str,
    target_depths: work_models.LandingTargetDepths | None,
) -> LandingRange | LandingRangeUnavailable:
    """Read one exact local landing range, leaving all Git state unchanged."""
    depths = work_models.LandingTargetDepths(1, 0) if target_depths is None else target_depths
    batched_revs = (
        _resolve_batched_commits(cwd, None, target, f"{target}~{depths.pre_landing}", f"{target}~{depths.landed}")
        if depths.pre_landing > depths.landed
        else None
    )
    if batched_revs is not None:
        target_revision, resolved_pre, resolved_landed = batched_revs
        depths_match = (resolved_pre, resolved_landed) == (pre_landing_revision, landed_revision)
    else:
        resolved_target = resolve_target_commit(cwd, target)
        if isinstance(resolved_target, TargetUnresolved):
            return LandingRangeUnavailable(f"Cannot resolve local landing target '{target}'.")
        target_revision = resolved_target
        depths_match = (
            depths.pre_landing > depths.landed
            and resolve_target_commit(cwd, f"{target_revision}~{depths.pre_landing}") == pre_landing_revision
            and resolve_target_commit(cwd, f"{target_revision}~{depths.landed}") == landed_revision
        )
    if not depths_match:
        return LandingRangeUnavailable(
            f"First-parent depths {depths.pre_landing} and {depths.landed} do not select "
            f"'{pre_landing_revision}' and '{landed_revision}' from local target '{target}' at '{target_revision}'. "
            "Supply the actual first-parent commits and their depths from that target."
        )
    return LandingRange(
        target_revision,
        depths,
        _read_candidate_diff(
            cwd,
            pre_landing_revision,
            landed_revision,
            unavailable_message=f"Cannot read landing diff '{pre_landing_revision}' to '{landed_revision}'.",
        ),
    )


def observe_reviewed_diff_at_target(cwd: Path, target: str, diff: bytes) -> TargetContentObservation:
    """Check whether one nonempty reviewed binary diff is present in a target commit's tree.

    Git reads the target tree into an index inside a private temporary directory and
    reverse-applies the diff against that index only. The repository's working tree,
    real index, refs, objects and other Git metadata stay unchanged and may be read-only.
    The check ignores user whitespace and split-index configuration.

    At this Git effect boundary, exit status 0 means the diff is present and 1 means it is absent; any other status
    means Git could not check the diff, which raises `RootError` rather than answering present or absent.
    """

    resolved = resolve_target_commit(cwd, target)
    if isinstance(resolved, TargetUnresolved):
        return resolved
    try:
        with tempfile.TemporaryDirectory(prefix="pinboard-integration-") as directory:
            environment = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
            loaded = subprocess.run(
                ["git", "-c", "core.splitIndex=false", "read-tree", resolved],
                cwd=cwd,
                env=environment,
                capture_output=True,
                check=False,
            )
            if loaded.returncode != 0:
                raise RootError(
                    RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
                    loaded.stderr.decode(errors="replace").strip() or f"Cannot read the tree of '{resolved}'.",
                )
            applied = subprocess.run(
                [
                    "git",
                    "apply",
                    "--cached",
                    "--check",
                    "--reverse",
                    "--whitespace=nowarn",
                    "--no-ignore-whitespace",
                    "-",
                ],
                cwd=cwd,
                env=environment,
                input=diff,
                capture_output=True,
                check=False,
            )
    except OSError as error:
        raise RootError(
            RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
            f"Cannot check the reviewed diff in a private temporary index: {error}",
        ) from error
    match applied.returncode:
        case 0:
            return ReviewedDiffPresent(resolved)
        case 1:
            return ReviewedDiffAbsent(resolved)
        case _:
            raise RootError(
                RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
                applied.stderr.decode(errors="replace").strip() or f"Cannot check the reviewed diff at '{resolved}'.",
            )


def _diff_name_only(cwd: Path, env: dict[str, str] | None, left: str, right: str) -> tuple[str, ...]:
    raw = _git_bytes_env(
        cwd,
        env,
        "--no-optional-locks",
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--name-only",
        "-z",
        left,
        right,
        unavailable_message=f"Cannot diff '{left}' against '{right}'.",
    )
    return tuple(sorted({os.fsdecode(path) for path in raw.split(b"\0") if path}))


def _resolve_merge_delta_revisions(
    cwd: Path, *, old_base: str, new_base: str, old_candidate: str, new_candidate: str
) -> tuple[str, str, str, str] | MergeDeltaUnavailable:
    batched_revs = _resolve_batched_commits(cwd, None, old_base, new_base, old_candidate, new_candidate)
    if batched_revs is not None:
        resolved_old_base, resolved_new_base, resolved_old_candidate, resolved_new_candidate = batched_revs
    else:
        resolved: list[str] = []
        for label, rev in (
            ("prior base", old_base),
            ("new base", new_base),
            ("prior candidate", old_candidate),
            ("new candidate", new_candidate),
        ):
            if (commit := resolve_local_ref_revision(cwd, rev)) is None:
                return MergeDeltaUnavailable(
                    "unresolvable-revision", f"Cannot resolve local commit for {label} '{rev}'."
                )
            resolved.append(commit)
        resolved_old_base, resolved_new_base, resolved_old_candidate, resolved_new_candidate = resolved
    if (resolved_old_base, resolved_new_base) != (old_base, new_base):
        return MergeDeltaUnavailable("unresolvable-revision", "Merge-delta requires the exact full base commit IDs.")
    if resolved_old_base == resolved_new_base:
        return MergeDeltaUnavailable(
            "base-unchanged", f"New base '{resolved_new_base}' is identical to prior base '{resolved_old_base}'."
        )
    if not is_ancestor(cwd, resolved_old_base, resolved_new_base):
        return MergeDeltaUnavailable(
            "non-linear-base",
            f"New base '{resolved_new_base}' does not descend from prior base '{resolved_old_base}'.",
        )
    return resolved_old_base, resolved_new_base, resolved_old_candidate, resolved_new_candidate


def _run_merge_tree_delta(
    cwd: Path,
    resolved_old_base: str,
    resolved_new_base: str,
    resolved_old_candidate: str,
    resolved_new_candidate: str,
) -> tuple[bool, str, tuple[str, ...], tuple[str, ...]] | MergeDeltaUnavailable:
    common_objects = _resolve_git_common_directory(cwd) / "objects"
    existing_alternates = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "")
    alternates = f"{common_objects}{os.pathsep}{existing_alternates}" if existing_alternates else str(common_objects)
    with tempfile.TemporaryDirectory(prefix="pinboard-merge-delta-") as directory:
        temp_objects = Path(directory) / "objects"
        temp_objects.mkdir()
        environment = {
            **os.environ,
            "GIT_OBJECT_DIRECTORY": str(temp_objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": alternates,
        }
        merged = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                "-z",
                f"--merge-base={resolved_old_base}",
                resolved_new_base,
                resolved_old_candidate,
            ],
            cwd=cwd,
            env=environment,
            capture_output=True,
            check=False,
        )
        if merged.returncode not in (0, 1):
            return MergeDeltaUnavailable(
                "git-unavailable",
                merged.stderr.decode(errors="replace").strip() or "git merge-tree failed.",
            )
        parts = merged.stdout.split(b"\0")
        auto_merge_tree = parts[0].decode().strip() if parts else ""
        if not auto_merge_tree:
            return MergeDeltaUnavailable("git-unavailable", "git merge-tree returned no tree identity.")
        clean_auto_merge = merged.returncode == 0
        conflict_paths: tuple[str, ...] = ()
        if not clean_auto_merge:
            conflict_set: set[str] = set()
            for entry in parts[1:]:
                if not entry:
                    break
                conflict_set.add(os.fsdecode(entry))
            conflict_paths = tuple(sorted(conflict_set))
        interdiff_files = _diff_name_only(cwd, environment, auto_merge_tree, resolved_new_candidate)
    return clean_auto_merge, auto_merge_tree, conflict_paths, interdiff_files


def observe_merge_delta(
    cwd: Path,
    *,
    old_base: str,
    new_base: str,
    old_candidate: str,
    new_candidate: str,
) -> MergeDeltaObservation:
    """Compute lock-free local Git merge-delta facts without writing to .git/objects, index, or worktree."""

    try:
        revisions = _resolve_merge_delta_revisions(
            cwd,
            old_base=old_base,
            new_base=new_base,
            old_candidate=old_candidate,
            new_candidate=new_candidate,
        )
        if isinstance(revisions, MergeDeltaUnavailable):
            return revisions
        resolved_old_base, resolved_new_base, resolved_old_candidate, resolved_new_candidate = revisions
        merged = _run_merge_tree_delta(
            cwd, resolved_old_base, resolved_new_base, resolved_old_candidate, resolved_new_candidate
        )
        if isinstance(merged, MergeDeltaUnavailable):
            return merged
        clean_auto_merge, auto_merge_tree, conflict_paths, interdiff_files = merged
        branch_interdiff_status: BranchInterdiffStatus
        if not clean_auto_merge:
            branch_interdiff_status = "manual-conflict-resolution"
        elif not interdiff_files:
            branch_interdiff_status = "matches-mechanical-merge"
        else:
            branch_interdiff_status = "diverges-from-mechanical-merge"
        target_files = _diff_name_only(cwd, None, resolved_old_base, resolved_new_base)
        branch_files = set(_diff_name_only(cwd, None, resolved_old_base, resolved_old_candidate))
        overlapping_files = tuple(sorted(set(target_files) & branch_files))
        log_raw = _git_bytes(
            cwd,
            "--no-optional-locks",
            "log",
            "--format=%H %s",
            f"{resolved_old_base}..{resolved_new_base}",
            unavailable_message=f"Cannot read target commits '{resolved_old_base}..{resolved_new_base}'.",
        )
        target_commits = tuple(line for line in log_raw.decode(errors="replace").splitlines() if line)
        return MergeDeltaFacts(
            old_base=resolved_old_base,
            new_base=resolved_new_base,
            old_candidate=resolved_old_candidate,
            new_candidate=resolved_new_candidate,
            clean_auto_merge=clean_auto_merge,
            auto_merge_tree=auto_merge_tree,
            conflict_paths=conflict_paths,
            overlapping_files=overlapping_files,
            branch_interdiff_status=branch_interdiff_status,
            interdiff_files=interdiff_files,
            target_commit_count=len(target_commits),
            target_commits=target_commits,
            target_files=target_files,
        )
    except (RootError, OSError) as error:
        return MergeDeltaUnavailable("git-unavailable", str(error))


def observe_checkout_candidate_match(
    cwd: Path,
    *,
    expected_branch: str,
    candidate: str,
    preimage_revision: str | None,
    diff: bytes,
    excluded_untracked_paths: tuple[str, ...],
) -> tuple[str | None, str | None, bool]:
    """Read-only checkout inspection reporting (branch, head, matches_candidate) without mutating Git state."""

    try:
        branch, head = observe_candidate_checkout_identity(cwd)
        if branch != expected_branch or preimage_revision is None:
            return branch, head, False
        if candidate.startswith("working-tree-state-sha256:"):
            if head != preimage_revision:
                return branch, head, False
            current = read_working_tree_candidate_at_head(cwd, head)
            matches = (
                working_tree_identity(current.preimage_revision, diff) == candidate
                and candidate_diffs_match(diff, current.diff)
                and not (set(read_untracked_paths(cwd)) - set(excluded_untracked_paths))
            )
            return branch, head, matches
        matches = head == candidate and not _has_unexcluded_changes(_working_tree_status(cwd), excluded_untracked_paths)
        return branch, head, matches
    except RootError, OSError:
        return None, None, False


def read_current_head_candidate(
    cwd: Path,
    candidate_revision: str,
    comparison_revision: str,
    *,
    excluded_untracked_paths: tuple[str, ...],
) -> CommittedCandidateObservation:
    """Read a clean exact-HEAD candidate from a comparison revision without changing Git."""

    current_head, _, comparison = _git_text(
        cwd, "rev-parse", "--revs-only", "--end-of-options", "HEAD^{commit}", f"{comparison_revision}^{{commit}}"
    ).partition("\n")
    if current_head != candidate_revision:
        return DifferentHeadCandidate(candidate_revision, current_head)
    if _has_unexcluded_changes(_working_tree_status(cwd), excluded_untracked_paths):
        return DirtyHeadCandidate(candidate_revision)
    unavailable = f"Cannot compare candidate '{candidate_revision}' with comparison revision '{comparison_revision}'."
    # Git may omit an unresolved revision while still returning HEAD successfully.
    if len(comparison) != len(current_head) or re.fullmatch(r"[0-9a-f]+", comparison) is None:
        raise RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, unavailable)
    diff = _read_candidate_diff(cwd, comparison, current_head, unavailable_message=unavailable)
    return CurrentHeadCandidate(current_head, comparison, diff)


def _working_tree_status(cwd: Path) -> bytes:
    return _git_bytes(
        cwd,
        "--no-optional-locks",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        unavailable_message=f"Cannot read the working-tree status at '{cwd}'.",
    )


def _has_unexcluded_changes(status: bytes, excluded_untracked_paths: tuple[str, ...]) -> bool:
    """Only exact untracked records qualify; tracked rename/copy records reject first."""

    allowed = {b"?? " + path.encode() for path in excluded_untracked_paths}
    return any(record not in allowed for record in status.split(b"\0") if record)


def restore_working_tree_candidate(
    cwd: Path,
    *,
    expected_branch: str,
    preimage_revision: str,
    candidate: str,
    diff: bytes,
    excluded_untracked_paths: tuple[str, ...],
) -> CandidateRestoreResult:
    """Apply one exact working-tree snapshot with index participation."""

    branch, head = observe_checkout_identity(cwd)
    if branch != expected_branch:
        return CandidateRestoreRejection("wrong-branch", branch, head)
    if head != preimage_revision:
        return CandidateRestoreRejection("wrong-head", branch, head)
    current = read_working_tree_candidate(cwd)
    if working_tree_identity(current.preimage_revision, diff) == candidate and candidate_diffs_match(
        diff, current.diff
    ):
        if set(read_untracked_paths(cwd)) - set(excluded_untracked_paths):
            return CandidateRestoreRejection("dirty-working-tree", branch, head)
        return CandidateRestoreSuccess(False, candidate)
    if _has_unexcluded_changes(_working_tree_status(cwd), excluded_untracked_paths):
        return CandidateRestoreRejection("dirty-working-tree", branch, head)
    applied = subprocess.run(
        ["git", "apply", "--index", "--binary", "-"],
        cwd=cwd,
        input=diff,
        capture_output=True,
        check=False,
    )
    if applied.returncode != 0:
        return CandidateRestoreRejection("patch-rejected", branch, head)
    try:
        restored = read_working_tree_candidate(cwd)
    except RootError as error:
        return CandidateRestoreVerificationFailure(
            error.code,
            "Candidate restoration changed the checkout before exact snapshot verification failed.",
        )
    if working_tree_identity(restored.preimage_revision, diff) != candidate or not candidate_diffs_match(
        diff, restored.diff
    ):
        return CandidateRestoreVerificationFailure(
            RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
            "Candidate restoration changed the checkout but did not produce the exact snapshot.",
        )
    return CandidateRestoreSuccess(True, candidate)


def restore_commit_candidate(
    cwd: Path,
    *,
    expected_branch: str,
    preimage_revision: str,
    accepted_base_revision: str,
    candidate: str,
    diff: bytes,
    excluded_untracked_paths: tuple[str, ...],
) -> CandidateRestoreResult:
    """Reuse or fast-forward one exact clean commit candidate."""

    branch, head = observe_checkout_identity(cwd)
    if branch != expected_branch:
        return CandidateRestoreRejection("wrong-branch", branch, head)
    if _has_unexcluded_changes(_working_tree_status(cwd), excluded_untracked_paths):
        return CandidateRestoreRejection("dirty-working-tree", branch, head)
    if head not in {preimage_revision, candidate}:
        return CandidateRestoreRejection("wrong-head", branch, head)
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{candidate}^{{commit}}"], cwd=cwd, capture_output=True, check=False
    )
    if exists.returncode != 0:
        return CandidateRestoreRejection("missing-commit", branch, head)
    observed = _read_candidate_diff(
        cwd,
        accepted_base_revision,
        candidate,
        unavailable_message=f"Cannot compare accepted base '{accepted_base_revision}' with '{candidate}'.",
    )
    if not candidate_diffs_match(diff, observed):
        return CandidateRestoreRejection("candidate-diff-mismatch", branch, head)
    if head == candidate:
        return CandidateRestoreSuccess(False, candidate)
    if _git_ancestry(cwd, preimage_revision, candidate, None).returncode != 0:
        return CandidateRestoreRejection("non-fast-forward", branch, head)
    advanced = subprocess.run(["git", "merge", "--ff-only", candidate], cwd=cwd, capture_output=True, check=False)
    if advanced.returncode != 0:
        return CandidateRestoreRejection("fast-forward-rejected", branch, head)
    try:
        restored_branch, restored_head = observe_checkout_identity(cwd)
        restored_status = _working_tree_status(cwd)
    except RootError as error:
        return CandidateRestoreVerificationFailure(
            error.code,
            "Candidate restoration changed the checkout before exact commit verification failed.",
        )
    if (
        restored_branch != expected_branch
        or restored_head != candidate
        or _has_unexcluded_changes(restored_status, excluded_untracked_paths)
    ):
        return CandidateRestoreVerificationFailure(
            RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE,
            "Candidate restoration changed the checkout but did not produce the exact clean commit.",
        )
    return CandidateRestoreSuccess(True, candidate)


def resolve_shared_repository_root(cwd: Path) -> Path:
    return _resolve_git_common_directory(cwd).parent


def _exclude_contains_pinboard_line(stream: BinaryIO, entry: bytes) -> tuple[bool, bool]:
    """Scan one Git exclude in bounded memory and report whether append needs a separator."""

    stream.seek(0)
    line_matches = True
    line_length = 0
    last_byte: int | None = None
    while chunk := stream.read(_READ_CHUNK_BYTES):
        for byte in chunk:
            last_byte = byte
            if byte in (10, 13):
                if line_matches and line_length == len(entry):
                    return True, False
                line_matches = True
                line_length = 0
                continue
            if line_length >= len(entry) or byte != entry[line_length]:
                line_matches = False
            line_length += 1
    if line_matches and line_length == len(entry):
        return True, False
    return False, last_byte is not None and last_byte not in (10, 13)


def ensure_git_exclude(shared_repository_root: Path) -> Path | None:
    """Add the exact default-root exclusion when the project has a Git repository."""

    entry = b"/.pinboard/"

    try:
        common_directory = _resolve_git_common_directory(shared_repository_root)
    except RootError as error:
        if error.code == RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE and shared_repository_root.is_dir():
            return None
        raise
    exclude = common_directory / "info" / "exclude"
    try:
        try:
            with exclude.open("rb") as stream:
                contains_line, _ = _exclude_contains_pinboard_line(stream, entry)
        except FileNotFoundError:
            pass
        else:
            if contains_line:
                return None
        with exclude.open("a+b") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            contains_line, needs_separator = _exclude_contains_pinboard_line(stream, entry)
            if contains_line:
                return None
            stream.write((b"\n" if needs_separator else b"") + entry + b"\n")
    except OSError as error:
        raise RootError(
            RootErrorCode.PROJECT_GIT_EXCLUDE_UNAVAILABLE,
            f"Repository-local Git exclude could not be updated: {exclude}",
        ) from error
    return exclude


@dataclass(frozen=True, slots=True)
class DesignAnchorComparison:
    target_revision: str
    drifted_paths: tuple[str, ...]
    commit_distance: int


@dataclass(frozen=True, slots=True)
class DesignAnchorBaseUnreachable:
    target_revision: str


@dataclass(frozen=True, slots=True)
class DesignAnchorTargetUnresolved:
    target: str


type DesignAnchorObservation = DesignAnchorComparison | DesignAnchorBaseUnreachable | DesignAnchorTargetUnresolved


def observe_design_anchors(cwd: Path, base: str, target: str, paths: tuple[str, ...]) -> DesignAnchorObservation:
    """Compare exact tracked path entries in two bounded local commit trees.

    Git operational errors escape through RootError. An unresolved comparison
    target and a base outside that target's available ancestry are observations.
    """
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    if target.startswith("-"):
        return DesignAnchorTargetUnresolved(target)
    ref_name = _run_git_bytes(cwd, env, "check-ref-format", "--allow-onelevel", target)
    if ref_name.returncode == 1:
        return DesignAnchorTargetUnresolved(target)
    _checked_git_bytes(ref_name, f"Cannot check local ref name '{target}'.")
    batched_revs = _resolve_batched_commits(cwd, env, target, base)
    if batched_revs is not None:
        target_revision, _ = batched_revs
    else:
        resolved_target = _run_git_bytes(
            cwd, env, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{target}^{{commit}}"
        )
        if resolved_target.returncode == 1:
            return DesignAnchorTargetUnresolved(target)
        target_revision = (
            _checked_git_bytes(resolved_target, f"Cannot resolve local target '{target}'.").decode("ascii").strip()
        )
        resolved_base = _run_git_bytes(
            cwd, env, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"
        )
        if resolved_base.returncode == 1:
            return DesignAnchorBaseUnreachable(target_revision)
        _checked_git_bytes(resolved_base, f"Cannot resolve design-note base '{base}'.")
    ancestry = _run_git_bytes(cwd, env, "merge-base", "--is-ancestor", base, target_revision)
    if ancestry.returncode == 1:
        return DesignAnchorBaseUnreachable(target_revision)
    _checked_git_bytes(ancestry, f"Cannot check ancestry of '{base}' at '{target_revision}'.")
    drifted_paths = tuple(
        path
        for path in sorted(set(paths))
        if _design_anchor_entry(cwd, env, base, path) != _design_anchor_entry(cwd, env, target_revision, path)
    )
    distance = _git_bytes_env(
        cwd,
        env,
        "rev-list",
        "--count",
        f"{base}..{target_revision}",
        unavailable_message=f"Cannot count commits from '{base}' to '{target_revision}'.",
    )
    return DesignAnchorComparison(target_revision, drifted_paths, int(distance))


def _design_anchor_entry(cwd: Path, env: dict[str, str], revision: str, path: str) -> bytes:
    return _git_bytes_env(
        cwd,
        env,
        "--literal-pathspecs",
        "ls-tree",
        "--full-tree",
        "-z",
        revision,
        "--",
        path,
        unavailable_message=f"Cannot check design anchor '{path}' in '{revision}'.",
    )
