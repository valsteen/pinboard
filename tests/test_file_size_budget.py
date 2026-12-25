import tempfile
import unittest
from pathlib import Path

import msgspec
from scripts import check_file_size_budget
from scripts.check_file_size_budget import (
    CategoryBudget,
    FileCategory,
    FileSizeBudgetBaseline,
    GrandfatheredEntry,
    MeasuredFile,
    build_baseline,
    check_repository,
    encode_baseline,
    evaluate,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_BUDGET = CategoryBudget(max_lines=10, max_bytes=100)
TEST_BUDGET = CategoryBudget(max_lines=20, max_bytes=200)
EMPTY_BASELINE = FileSizeBudgetBaseline(schema="pinboard-file-size-budget-baseline/v1", grandfathered=())


def _src(path: str, lines: int, byte_count: int) -> MeasuredFile:
    return MeasuredFile(path=path, category=FileCategory.SOURCE, lines=lines, byte_count=byte_count)


def _test(path: str, lines: int, byte_count: int) -> MeasuredFile:
    return MeasuredFile(path=path, category=FileCategory.TESTS, lines=lines, byte_count=byte_count)


class FileSizeBudgetTest(unittest.TestCase):
    def test_under_and_exact_ceiling_pass_including_multibyte_utf8(self) -> None:
        measured = (
            _src("src/pinboard/small.py", lines=5, byte_count=40),
            _src("src/pinboard/exact.py", lines=10, byte_count=100),
            _test("tests/test_small.py", lines=20, byte_count=200),
        )
        self.assertEqual((), evaluate(measured, EMPTY_BASELINE, SRC_BUDGET, TEST_BUDGET))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "src" / "pinboard" / "utf8.py"
            target.parent.mkdir(parents=True)
            # 50 two-byte UTF-8 characters = 100 bytes, 50 chars, 1 line.
            content = "é" * 50
            self.assertEqual(50, len(content))
            self.assertEqual(100, len(content.encode("utf-8")))
            target.write_text(content, encoding="utf-8")

            observed = check_file_size_budget.measure_repository(root)
            self.assertEqual((MeasuredFile("src/pinboard/utf8.py", FileCategory.SOURCE, 1, 100),), observed)
            self.assertEqual((), evaluate(observed, EMPTY_BASELINE, SRC_BUDGET, TEST_BUDGET))

            target.write_text(content + "a", encoding="utf-8")
            observed_over = check_file_size_budget.measure_repository(root)
            errors = evaluate(observed_over, EMPTY_BASELINE, SRC_BUDGET, TEST_BUDGET)
            self.assertEqual(1, len(errors))
            self.assertIn("src/pinboard/utf8.py: exceeds standard ceiling (101 bytes > 100 bytes)", errors[0])

    def test_non_grandfathered_over_ceiling_fails_on_lines_or_bytes(self) -> None:
        cases = (
            (
                "src-lines",
                _src("src/pinboard/a.py", lines=11, byte_count=50),
                "(11 lines > 10 lines)",
            ),
            (
                "src-bytes",
                _src("src/pinboard/b.py", lines=5, byte_count=101),
                "(101 bytes > 100 bytes)",
            ),
            (
                "test-lines",
                _test("tests/test_a.py", lines=21, byte_count=50),
                "(21 lines > 20 lines)",
            ),
            (
                "test-bytes",
                _test("tests/test_b.py", lines=5, byte_count=201),
                "(201 bytes > 200 bytes)",
            ),
            (
                "src-both",
                _src("src/pinboard/both.py", lines=11, byte_count=101),
                "(11 lines > 10 lines, 101 bytes > 100 bytes)",
            ),
        )
        for label, item, expected in cases:
            with self.subTest(case=label):
                errors = evaluate((item,), EMPTY_BASELINE, SRC_BUDGET, TEST_BUDGET)
                self.assertEqual(1, len(errors))
                self.assertIn(item.path, errors[0])
                self.assertIn(expected, errors[0])
                self.assertIn("coherent conceptual or test-theme owner", errors[0])
                self.assertIn("numbered part files", errors[0])

    def test_grandfathered_allows_equal_or_shrink_and_rejects_growth(self) -> None:
        baseline = FileSizeBudgetBaseline(
            schema="pinboard-file-size-budget-baseline/v1",
            grandfathered=(
                GrandfatheredEntry(path="src/pinboard/hub.py", max_lines=30, max_bytes=300),
                GrandfatheredEntry(path="src/pinboard/tall.py", max_lines=25, max_bytes=100),
            ),
        )
        passing = (
            _src("src/pinboard/hub.py", lines=30, byte_count=300),
            _src("src/pinboard/tall.py", lines=20, byte_count=90),
        )
        self.assertEqual((), evaluate(passing, baseline, SRC_BUDGET, TEST_BUDGET))

        shrunk = (
            _src("src/pinboard/hub.py", lines=15, byte_count=120),
            _src("src/pinboard/tall.py", lines=11, byte_count=100),
        )
        self.assertEqual((), evaluate(shrunk, baseline, SRC_BUDGET, TEST_BUDGET))

        growth_cases = (
            (
                "lines-growth",
                (
                    _src("src/pinboard/hub.py", lines=31, byte_count=250),
                    _src("src/pinboard/tall.py", lines=25, byte_count=100),
                ),
                "src/pinboard/hub.py: grew past grandfathered limit (31 lines > 30 lines)",
            ),
            (
                "bytes-growth",
                (
                    _src("src/pinboard/hub.py", lines=25, byte_count=301),
                    _src("src/pinboard/tall.py", lines=25, byte_count=100),
                ),
                "src/pinboard/hub.py: grew past grandfathered limit (301 bytes > 300 bytes)",
            ),
            (
                "both-growth",
                (
                    _src("src/pinboard/hub.py", lines=31, byte_count=301),
                    _src("src/pinboard/tall.py", lines=25, byte_count=100),
                ),
                "src/pinboard/hub.py: grew past grandfathered limit (31 lines > 30 lines, 301 bytes > 300 bytes)",
            ),
            (
                "under-ceiling-dimension-growth",
                (
                    _src("src/pinboard/hub.py", lines=30, byte_count=300),
                    _src("src/pinboard/tall.py", lines=25, byte_count=101),
                ),
                "src/pinboard/tall.py: grew past grandfathered limit (101 bytes > 100 bytes)",
            ),
        )
        for label, measured, expected in growth_cases:
            with self.subTest(case=label):
                errors = evaluate(measured, baseline, SRC_BUDGET, TEST_BUDGET)
                self.assertEqual(1, len(errors))
                self.assertIn(expected, errors[0])
                self.assertIn("coherent conceptual or test-theme owner", errors[0])

    def test_stale_redundant_and_below_standard_baseline_entries_fail(self) -> None:
        cases = (
            (
                "shrunk-within-standard",
                GrandfatheredEntry(path="src/pinboard/old.py", max_lines=30, max_bytes=300),
                (_src("src/pinboard/old.py", lines=10, byte_count=100),),
                "stale grandfathered entry src/pinboard/old.py now fits within standard ceiling",
            ),
            (
                "deleted-file",
                GrandfatheredEntry(path="tests/test_removed.py", max_lines=40, max_bytes=400),
                (),
                "stale grandfathered entry tests/test_removed.py no longer exists",
            ),
            (
                "redundant-entry",
                GrandfatheredEntry(path="src/pinboard/eq.py", max_lines=10, max_bytes=100),
                (_src("src/pinboard/eq.py", lines=10, byte_count=100),),
                "redundant grandfathered entry src/pinboard/eq.py does not exceed standard ceiling",
            ),
            (
                "below-standard-entry",
                GrandfatheredEntry(path="src/pinboard/low.py", max_lines=30, max_bytes=99),
                (_src("src/pinboard/low.py", lines=30, byte_count=99),),
                "grandfathered entry src/pinboard/low.py is below standard ceiling (99 bytes < 100 bytes)",
            ),
        )
        for label, entry, measured, expected in cases:
            with self.subTest(case=label):
                baseline = FileSizeBudgetBaseline(
                    schema="pinboard-file-size-budget-baseline/v1",
                    grandfathered=(entry,),
                )
                errors = evaluate(measured, baseline, SRC_BUDGET, TEST_BUDGET)
                self.assertEqual(1, len(errors))
                self.assertIn(expected, errors[0])

    def test_strict_baseline_decoding_rejects_invalid_shapes_and_paths(self) -> None:
        invalid_payloads = (
            ("unknown-top-field", b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[],"extra":1}'),
            (
                "unknown-entry-field",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src/a.py","max_lines":20,"max_bytes":200,"note":"x"}]}',
            ),
            ("wrong-schema", b'{"schema":"pinboard-file-size-budget-baseline/v2","grandfathered":[]}'),
            (
                "duplicate-path",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src/a.py","max_lines":20,"max_bytes":200},{"path":"src/a.py","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "unsorted",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src/b.py","max_lines":20,"max_bytes":200},{"path":"src/a.py","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "absolute-path",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"/src/a.py","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "traversal-path",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src/../src/a.py","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "outside-roots",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"scripts/a.py","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "non-python",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src/a.txt","max_lines":20,"max_bytes":200}]}',
            ),
            (
                "backslash",
                b'{"schema":"pinboard-file-size-budget-baseline/v1","grandfathered":[{"path":"src\\\\a.py","max_lines":20,"max_bytes":200}]}',
            ),
        )
        for label, payload in invalid_payloads:
            with self.subTest(case=label), self.assertRaises((msgspec.ValidationError, ValueError)):
                msgspec.json.decode(payload, type=FileSizeBudgetBaseline)

    def test_check_repository_reports_missing_and_malformed_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = check_repository(root)
            self.assertEqual(1, len(missing))
            self.assertIn("Missing file-size budget baseline", missing[0])

            baseline_path = root / check_file_size_budget.BASELINE_RELATIVE_PATH
            baseline_path.parent.mkdir(parents=True)
            baseline_path.write_text("{not-json", encoding="utf-8")
            malformed = check_repository(root)
            self.assertEqual(1, len(malformed))
            self.assertIn("Cannot decode", malformed[0])

    def test_build_baseline_round_trips_and_passes_evaluate(self) -> None:
        measured = (
            _test("tests/test_big.py", lines=25, byte_count=120),
            _src("src/pinboard/ok.py", lines=5, byte_count=50),
            _src("src/pinboard/wide.py", lines=4, byte_count=150),
        )
        baseline = build_baseline(measured, SRC_BUDGET, TEST_BUDGET)
        self.assertEqual(
            (
                GrandfatheredEntry(path="src/pinboard/wide.py", max_lines=10, max_bytes=150),
                GrandfatheredEntry(path="tests/test_big.py", max_lines=25, max_bytes=200),
            ),
            baseline.grandfathered,
        )
        decoded = msgspec.json.decode(encode_baseline(baseline), type=FileSizeBudgetBaseline)
        self.assertEqual(baseline, decoded)
        self.assertEqual((), evaluate(measured, decoded, SRC_BUDGET, TEST_BUDGET))

    def test_repository_passes_file_size_budget(self) -> None:
        self.assertEqual((), check_repository(REPO_ROOT))


if __name__ == "__main__":
    unittest.main()
