import contextlib
import io
import os
import shlex
import subprocess
import tempfile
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
    def ruff_fixture(self, source: str) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "ruff.toml").write_text(
            """\
lint.select = ["C901", "F401", "F821", "I001", "PLC0415", "PLR0912", "PLR0915", "SIM105"]
lint.mccabe.max-complexity = 1
lint.pylint.max-branches = 1
lint.pylint.max-statements = 1
""",
            encoding="utf-8",
        )
        (root / "sample.py").write_text(source, encoding="utf-8")
        project = Path(__file__).resolve().parents[1]
        self.enterContext(patch.dict(os.environ, {"UV_PROJECT": str(project)}))
        return root

    def test_failed_check_preserves_full_native_output_and_appends_one_card_per_curated_code(self) -> None:
        root = self.ruff_fixture(
            """\
import sys
import os


def first(value):
    if value == 1:
        return 1
    if value == 2:
        return 2
    return 0


def second(value):
    if value == 3:
        return 3
    if value == 4:
        return 4
    return 0


def read():
    import math

    try:
        missing(math.pi)
    except OSError:
        pass


def location():
    import pathlib

    return pathlib.Path.cwd()
"""
        )
        native = subprocess.run(
            verify.RUFF_CHECK,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        self.assertEqual(1, native.returncode, native.stdout)
        self.assertIn("F401 [*]", native.stdout)
        self.assertIn("I001 [*]", native.stdout)
        self.assertIn("SIM105", native.stdout)
        self.assertIn("F821", native.stdout)
        self.assertIn("- import sys", native.stdout)
        self.assertIn("This is an unsafe fix and may change runtime behavior", native.stdout)
        for code in ("C901", "PLC0415", "PLR0912", "PLR0915"):
            self.assertGreaterEqual(native.stdout.count(f"{code} "), 2)

        log = io.StringIO()
        streamed = io.StringIO()
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launch, contextlib.redirect_stdout(streamed):
            status = verify.run_command(verify.RUFF_CHECK, root, log, True)

        self.assertEqual(native.returncode, status)
        self.assertEqual([verify.RUFF_CHECK, verify.RUFF_CHECK_JSON], [call.args[0] for call in launch.call_args_list])
        self.assertEqual(log.getvalue(), streamed.getvalue())
        native_log = f"$ {shlex.join(verify.RUFF_CHECK)}\n{native.stdout}"
        self.assertEqual(native_log, log.getvalue()[: len(native_log)])
        cards = log.getvalue()[len(native_log) :].strip().split("\n\n")
        self.assertEqual(
            ["Repair Card (PLR0912)", "Repair Card (PLR0915)", "Repair Card (C901)", "Repair Card (PLC0415)"],
            [card.splitlines()[0] for card in cards],
        )
        for card in cards:
            self.assertIn(len(card.splitlines()), range(3, 6))
        branches, statements, _, imports = cards
        for card in (branches, statements):
            for warning in (
                "# noqa",
                "mechanical numbered splits",
                "collapsing exhaustive match arms into a bare `case _:`",
            ):
                self.assertIn(warning, card)
            self.assertIn("cohesive domain helpers by responsibility", card)
        self.assertIn("top level of the module", imports)
        self.assertIn("break the cycle", imports)

    def test_passing_check_runs_only_native_ruff(self) -> None:
        root = self.ruff_fixture("value = 1\n")
        log = io.StringIO()
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launch:
            self.assertEqual(0, verify.run_command(verify.RUFF_CHECK, root, log, False))
        launch.assert_called_once()
        self.assertEqual(verify.RUFF_CHECK, launch.call_args.args[0])
        self.assertEqual(f"$ {shlex.join(verify.RUFF_CHECK)}\nAll checks passed!\n", log.getvalue())

    def test_unlisted_or_unavailable_json_adds_no_card(self) -> None:
        for output in ('[{"code":"F401"},{"code":null}]', "", "[]"):
            with self.subTest(output=output):
                self.assertEqual("", ruff_diagnostics.render_repair_cards(output))
