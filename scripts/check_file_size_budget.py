"""Enforce standard Python file-size ceilings and a grandfathered no-growth baseline.

Python modules under `src/` are capped at 1,500 lines / 70,000 UTF-8 bytes and Python modules under `tests/` are capped
at 2,000 lines / 90,000 UTF-8 bytes. Existing oversized files recorded in `scripts/file_size_budget_baseline.json`
may shrink freely while net growth beyond their grandfathered per-dimension limit fails. Entries become stale and fail
once a file shrinks back within the standard ceiling or no longer exists, and redundant or below-standard baseline
entries fail as invalid. Splits driven by this budget must establish coherent conceptual or test-theme owners rather
than mechanical numbered part files (`DESIGN_PRINCIPLES.md#split-by-theme-and-preserve-useful-symmetry`).

This module is outside the installed application and runs in process from the `verify-repo` group of
`scripts/verify.py`.
"""

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, assert_never

import msgspec

BASELINE_RELATIVE_PATH = Path("scripts/file_size_budget_baseline.json")
SPLIT_GUIDANCE = (
    "Split by coherent conceptual or test-theme owner rather than mechanical numbered part files "
    "(DESIGN_PRINCIPLES.md#split-by-theme-and-preserve-useful-symmetry)."
)


class FileCategory(Enum):
    SOURCE = "src"
    TESTS = "tests"


@dataclass(frozen=True, slots=True)
class CategoryBudget:
    max_lines: int
    max_bytes: int


SOURCE_BUDGET = CategoryBudget(max_lines=1_500, max_bytes=70_000)
TEST_BUDGET = CategoryBudget(max_lines=2_000, max_bytes=90_000)


@dataclass(frozen=True, slots=True)
class MeasuredFile:
    path: str
    category: FileCategory
    lines: int
    byte_count: int


type NonEmpty = Annotated[str, msgspec.Meta(min_length=1)]
type Positive = Annotated[int, msgspec.Meta(ge=1)]


class GrandfatheredEntry(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    path: NonEmpty
    max_lines: Positive
    max_bytes: Positive

    def __post_init__(self) -> None:
        if "\\" in self.path:
            raise ValueError(f"Baseline path must use POSIX separators: {self.path!r}")
        parsed = PurePosixPath(self.path)
        if parsed.is_absolute() or parsed.as_posix() != self.path:
            raise ValueError(f"Baseline path must be normalized and relative: {self.path!r}")
        parts = parsed.parts
        if not parts or parts[0] not in (FileCategory.SOURCE.value, FileCategory.TESTS.value):
            raise ValueError(f"Baseline path must live under src/ or tests/: {self.path!r}")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"Baseline path must not contain relative traversal segments: {self.path!r}")
        if parsed.suffix != ".py":
            raise ValueError(f"Baseline path must name a Python file: {self.path!r}")


class FileSizeBudgetBaseline(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-file-size-budget-baseline/v1"]
    grandfathered: tuple[GrandfatheredEntry, ...]

    def __post_init__(self) -> None:
        paths = tuple(entry.path for entry in self.grandfathered)
        if len(paths) != len(set(paths)):
            raise ValueError("Baseline contains duplicate paths.")
        if paths != tuple(sorted(paths)):
            raise ValueError("Baseline entries must be strictly sorted by path.")


def budget_for_category(
    category: FileCategory, source_budget: CategoryBudget, test_budget: CategoryBudget
) -> CategoryBudget:
    match category:
        case FileCategory.SOURCE:
            return source_budget
        case FileCategory.TESTS:
            return test_budget
        case _ as unreachable:
            assert_never(unreachable)


def category_for_path(path: str) -> FileCategory:
    parts = PurePosixPath(path).parts
    if not parts:
        raise ValueError(f"Unsupported empty file-size budget path: {path!r}")
    root = parts[0]
    if root == FileCategory.SOURCE.value:
        return FileCategory.SOURCE
    if root == FileCategory.TESTS.value:
        return FileCategory.TESTS
    raise ValueError(f"Unsupported file-size budget path root: {path!r}")


def measure_file(root: Path, path: Path, category: FileCategory) -> MeasuredFile:
    raw = path.read_bytes()
    return MeasuredFile(
        path=path.relative_to(root).as_posix(),
        category=category,
        lines=len(raw.splitlines()),
        byte_count=len(raw),
    )


def measure_repository(root: Path) -> tuple[MeasuredFile, ...]:
    measured: list[MeasuredFile] = []
    for category in (FileCategory.SOURCE, FileCategory.TESTS):
        category_root = root / category.value
        if not category_root.is_dir():
            continue
        for path in sorted(category_root.rglob("*.py")):
            if not path.is_file():
                continue
            if "__pycache__" in path.relative_to(root).parts:
                continue
            measured.append(measure_file(root, path, category))
    return tuple(sorted(measured, key=lambda item: item.path))


def build_baseline(
    measured: Sequence[MeasuredFile], source_budget: CategoryBudget, test_budget: CategoryBudget
) -> FileSizeBudgetBaseline:
    entries: list[GrandfatheredEntry] = []
    for item in measured:
        budget = budget_for_category(item.category, source_budget, test_budget)
        if item.lines > budget.max_lines or item.byte_count > budget.max_bytes:
            entries.append(
                GrandfatheredEntry(
                    path=item.path,
                    max_lines=max(item.lines, budget.max_lines),
                    max_bytes=max(item.byte_count, budget.max_bytes),
                )
            )
    entries.sort(key=lambda entry: entry.path)
    return FileSizeBudgetBaseline(
        schema="pinboard-file-size-budget-baseline/v1",
        grandfathered=tuple(entries),
    )


def encode_baseline(baseline: FileSizeBudgetBaseline) -> bytes:
    return msgspec.json.format(msgspec.json.encode(baseline), indent=2) + b"\n"


def _format_dimension_breaches(
    actual_lines: int, actual_bytes: int, limit_lines: int, limit_bytes: int, comparator: Literal["<", ">"]
) -> str:
    parts: list[str] = []
    match comparator:
        case "<":
            if actual_lines < limit_lines:
                parts.append(f"{actual_lines} lines < {limit_lines} lines")
            if actual_bytes < limit_bytes:
                parts.append(f"{actual_bytes} bytes < {limit_bytes} bytes")
        case ">":
            if actual_lines > limit_lines:
                parts.append(f"{actual_lines} lines > {limit_lines} lines")
            if actual_bytes > limit_bytes:
                parts.append(f"{actual_bytes} bytes > {limit_bytes} bytes")
        case _ as unreachable:
            assert_never(unreachable)
    return ", ".join(parts)


def _evaluate_entry(
    entry: GrandfatheredEntry,
    measured_by_path: dict[str, MeasuredFile],
    source_budget: CategoryBudget,
    test_budget: CategoryBudget,
) -> str | None:
    budget = budget_for_category(category_for_path(entry.path), source_budget, test_budget)
    if entry.max_lines < budget.max_lines or entry.max_bytes < budget.max_bytes:
        breaches = _format_dimension_breaches(entry.max_lines, entry.max_bytes, budget.max_lines, budget.max_bytes, "<")
        return f"{BASELINE_RELATIVE_PATH}: grandfathered entry {entry.path} is below standard ceiling ({breaches})."
    if entry.max_lines == budget.max_lines and entry.max_bytes == budget.max_bytes:
        return (
            f"{BASELINE_RELATIVE_PATH}: redundant grandfathered entry {entry.path} does not exceed standard ceiling "
            f"({budget.max_lines} lines / {budget.max_bytes} bytes); remove it."
        )
    actual = measured_by_path.get(entry.path)
    if actual is None:
        return (
            f"{BASELINE_RELATIVE_PATH}: stale grandfathered entry {entry.path} no longer exists; "
            f"remove it from {BASELINE_RELATIVE_PATH}."
        )
    if actual.lines <= budget.max_lines and actual.byte_count <= budget.max_bytes:
        return (
            f"{BASELINE_RELATIVE_PATH}: stale grandfathered entry {entry.path} now fits within standard ceiling "
            f"({actual.lines} lines / {actual.byte_count} bytes <= "
            f"{budget.max_lines} lines / {budget.max_bytes} bytes); remove it from {BASELINE_RELATIVE_PATH}."
        )
    if actual.lines > entry.max_lines or actual.byte_count > entry.max_bytes:
        breaches = _format_dimension_breaches(actual.lines, actual.byte_count, entry.max_lines, entry.max_bytes, ">")
        return f"{entry.path}: grew past grandfathered limit ({breaches}). {SPLIT_GUIDANCE}"
    return None


def _evaluate_unlisted(item: MeasuredFile, source_budget: CategoryBudget, test_budget: CategoryBudget) -> str | None:
    budget = budget_for_category(item.category, source_budget, test_budget)
    if item.lines > budget.max_lines or item.byte_count > budget.max_bytes:
        breaches = _format_dimension_breaches(item.lines, item.byte_count, budget.max_lines, budget.max_bytes, ">")
        return f"{item.path}: exceeds standard ceiling ({breaches}). {SPLIT_GUIDANCE}"
    return None


def evaluate(
    measured: Sequence[MeasuredFile],
    baseline: FileSizeBudgetBaseline,
    source_budget: CategoryBudget,
    test_budget: CategoryBudget,
) -> tuple[str, ...]:
    measured_by_path = {item.path: item for item in measured}
    baseline_paths = {entry.path for entry in baseline.grandfathered}
    messages: list[str] = []
    for entry in baseline.grandfathered:
        error = _evaluate_entry(entry, measured_by_path, source_budget, test_budget)
        if error is not None:
            messages.append(error)
    for item in measured:
        if item.path in baseline_paths:
            continue
        error = _evaluate_unlisted(item, source_budget, test_budget)
        if error is not None:
            messages.append(error)
    return tuple(messages)


def check_repository(root: Path) -> tuple[str, ...]:
    baseline_path = root / BASELINE_RELATIVE_PATH
    if not baseline_path.is_file():
        return (f"Missing file-size budget baseline at {BASELINE_RELATIVE_PATH}.",)
    try:
        baseline = msgspec.json.decode(baseline_path.read_bytes(), type=FileSizeBudgetBaseline)
    except (OSError, msgspec.DecodeError, ValueError) as error:
        return (f"Cannot decode {BASELINE_RELATIVE_PATH}: {error}",)
    return evaluate(measure_repository(root), baseline, SOURCE_BUDGET, TEST_BUDGET)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Write the grandfathered oversized-file baseline to scripts/file_size_budget_baseline.json.",
    )
    options = parser.parse_args(arguments)
    root = Path(__file__).resolve().parent.parent
    if options.write_baseline:
        baseline = build_baseline(measure_repository(root), SOURCE_BUDGET, TEST_BUDGET)
        baseline_path = root / BASELINE_RELATIVE_PATH
        baseline_path.write_bytes(encode_baseline(baseline))
        print(f"Wrote {BASELINE_RELATIVE_PATH} ({len(baseline.grandfathered)} grandfathered files).")
        return 0
    messages = check_repository(root)
    for message in messages:
        print(message)
    return int(bool(messages))


if __name__ == "__main__":
    raise SystemExit(main())
