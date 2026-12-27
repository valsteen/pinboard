import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import check_bare_wildcards, ruff_diagnostics, verify

CATCH_ALL = """\
class Selector:
    async def dispatch(self, value):
        match value:
            case 1:
                return True
            case _:
                return False
"""


class BareWildcardTest(unittest.TestCase):
    def test_reports_a_bare_catch_all_with_its_location_and_repair_choices(self) -> None:
        bare = check_bare_wildcards.bare_wildcards("sample.py", CATCH_ALL)
        (message,) = check_bare_wildcards.violations(bare, ())
        self.assertIn("src/pinboard/sample.py:6: Selector.dispatch", message)
        self.assertIn("bare `case _:`", message)
        self.assertIn("assert_never(unreachable)", message)
        for option in ("A.", "B.", "C."):
            self.assertIn(f"\n  {option} ", message)

    def test_skips_other_pattern_shapes_and_direct_exhaustiveness_assertions(self) -> None:
        source = """\
match value:
    case (_, 0):
        pass
    case _ if condition:
        pass
    case _ as unreachable:
        assert_never(unreachable)
match other:
    case _:
        typing.assert_never(other)
"""
        self.assertEqual((), check_bare_wildcards.bare_wildcards("sample.py", source))

    def test_assertion_in_a_nested_function_does_not_cover_the_arm(self) -> None:
        source = """\
match value:
    case _:
        def never_called():
            assert_never(value)
        fallback()
"""
        (bare,) = check_bare_wildcards.bare_wildcards("sample.py", source)
        self.assertEqual(2, bare.line)

    def test_exemption_applies_only_to_the_named_site_and_survives_line_shifts(self) -> None:
        site = check_bare_wildcards.MatchSite("sample.py", "Selector.dispatch", "value")
        exemptions = (check_bare_wildcards.Exemption(site, "An external selector may be unrecognized."),)
        bare = check_bare_wildcards.bare_wildcards("sample.py", "\n" + CATCH_ALL)
        self.assertEqual((), check_bare_wildcards.violations(bare, exemptions))
        mismatched = check_bare_wildcards.bare_wildcards("sample.py", CATCH_ALL.replace("match value", "match other"))
        violation, stale = check_bare_wildcards.violations(mismatched, exemptions)
        self.assertIn("matches `other`", violation)
        self.assertIn("matches 0 bare wildcard arms", stale)

    def test_exemption_fails_when_the_catch_all_is_removed_or_becomes_ambiguous(self) -> None:
        site = check_bare_wildcards.MatchSite("sample.py", "Selector.dispatch", "value")
        exemptions = (check_bare_wildcards.Exemption(site, "An external selector may be unrecognized."),)
        resolved = CATCH_ALL.replace("case _:", "case 2:")
        (stale,) = check_bare_wildcards.violations(
            check_bare_wildcards.bare_wildcards("sample.py", resolved), exemptions
        )
        self.assertIn("matches 0 bare wildcard arms", stale)
        duplicated = check_bare_wildcards.bare_wildcards("sample.py", CATCH_ALL + CATCH_ALL)
        first, second, ambiguous = check_bare_wildcards.violations(duplicated, exemptions)
        self.assertIn("sample.py:6:", first)
        self.assertIn("sample.py:13:", second)
        self.assertIn("matches 2 bare wildcard arms", ambiguous)


class RuffDiagnosticsTest(unittest.TestCase):
    def test_curated_diagnostics_get_cards_and_unlisted_diagnostic_keeps_its_plain_line(self) -> None:
        root = Path.cwd()
        output = json.dumps(
            [
                {
                    "filename": str(root / "sample.py"),
                    "location": {"row": row, "column": 5},
                    "code": code,
                    "message": message,
                    "fix": None,
                }
                for row, code, message in (
                    (1, "C901", "select is too complex (13 > 12)"),
                    (2, "PLR0912", "Too many branches (13 > 12)"),
                    (3, "PLR0915", "Too many statements (51 > 50)"),
                    (4, "F821", "Undefined name `missing`"),
                )
            ]
        )

        rendered = ruff_diagnostics.render_ruff_output(output, root)
        self.assertEqual(3, rendered.count("Repair Card"))
        self.assertIn("sample.py:1:5: C901 select is too complex (13 > 12)", rendered)
        self.assertIn("sample.py:2:5: PLR0912 Too many branches (13 > 12)", rendered)
        self.assertIn("sample.py:3:5: PLR0915 Too many statements (51 > 50)", rendered)
        self.assertIn("sample.py:4:5: F821 Undefined name `missing`\nFound 4 errors.\n", rendered)

    def test_ruff_command_preserves_stderr_fix_message_and_exit_status(self) -> None:
        diagnostic = """\
[{"filename":"sample.py","location":{"row":2,"column":3},"code":"F401","message":"Unused import",
  "fix":{"applicability":"safe","message":"Remove unused import"}}]
"""
        log = io.StringIO()
        streamed = io.StringIO()
        with patch.object(verify.subprocess, "Popen") as launch, contextlib.redirect_stdout(streamed):
            process = launch.return_value.__enter__.return_value
            process.communicate.return_value = (diagnostic, "warning: Ruff configuration moved\n")
            process.returncode = 1
            status = verify.run_command(verify.RUFF_CHECK, Path.cwd(), log, True)

        self.assertEqual(1, status)
        self.assertEqual(log.getvalue(), streamed.getvalue())
        self.assertIn("warning: Ruff configuration moved\n", log.getvalue())
        self.assertIn("sample.py:2:3: F401 [*] Unused import\n  fix: Remove unused import\n", log.getvalue())
        self.assertNotIn("Repair Card", log.getvalue())
        self.assertIn("--output-format=json", launch.call_args.args[0])
        self.assertEqual(verify.subprocess.PIPE, launch.call_args.kwargs["stderr"])

    def test_unexpected_output_is_preserved_and_success_has_ruff_summary(self) -> None:
        root = Path.cwd()
        self.assertEqual(
            "Ruff output unavailable\n", ruff_diagnostics.render_ruff_output("Ruff output unavailable\n", root)
        )
        self.assertEqual("All checks passed!\n", ruff_diagnostics.render_ruff_output("[]", root))
