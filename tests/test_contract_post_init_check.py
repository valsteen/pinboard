import tempfile
import textwrap
import unittest
from pathlib import Path

from scripts import check_contract_post_init
from scripts.check_contract_post_init import Exemption, ExemptionReason, post_init_classes, violations

SOURCE = textwrap.dedent(
    """
    import msgspec

    class Plain(msgspec.Struct):
        value: int

    class Checked(msgspec.Struct):
        value: int

        def __post_init__(self) -> None:
            pass

    class Outer:
        class Inner(msgspec.Struct):
            value: int

            def __post_init__(self) -> None:
                pass

    def factory() -> None:
        class Local:
            def __post_init__(self) -> None:
                pass
    """
)


class ContractPostInitCheckTest(unittest.TestCase):
    def test_every_class_defining_post_init_is_reported_with_its_location(self) -> None:
        reported = post_init_classes("mcp/contracts.py", SOURCE)

        self.assertEqual(
            (("Checked", 7), ("Outer.Inner", 14), ("factory.Local", 21)),
            tuple((value.qualified_name, value.line) for value in reported),
        )
        messages = violations(reported, ())
        self.assertEqual(3, len(messages))
        self.assertIn("src/pinboard/mcp/contracts.py:7: Checked defines __post_init__.", messages[0])

    def test_an_exemption_hides_its_class_and_a_stale_exemption_fails(self) -> None:
        reported = post_init_classes("mcp/contracts.py", SOURCE)
        exemptions = (
            Exemption("mcp/contracts.py", "Checked", ExemptionReason.EXTERNAL_INPUT),
            Exemption("mcp/contracts.py", "Outer.Inner", ExemptionReason.CROSS_FIELD_INVARIANT),
            Exemption("mcp/contracts.py", "factory.Local", ExemptionReason.CROSS_FIELD_INVARIANT),
        )
        self.assertEqual((), violations(reported, exemptions))

        stale = Exemption("mcp/contracts.py", "Plain", ExemptionReason.EXTERNAL_INPUT)
        self.assertEqual(
            (
                "scripts/check_contract_post_init.py: exemption for src/pinboard/mcp/contracts.py: Plain matches no "
                "class defining __post_init__; remove it.",
            ),
            violations(reported, (*exemptions, stale)),
        )

    def test_a_new_contract_module_is_scanned_and_other_modules_are_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            production = Path(directory) / "src" / "pinboard"
            (production / "mcp").mkdir(parents=True)
            (production / "application").mkdir()
            (production / "mcp" / "review_contracts.py").write_text(SOURCE, encoding="utf-8")
            (production / "mcp" / "server.py").write_text(SOURCE, encoding="utf-8")
            (production / "application" / "query_models.py").write_text("", encoding="utf-8")
            (production / "application" / "queries.py").write_text(SOURCE, encoding="utf-8")

            self.assertEqual(
                (production / "mcp" / "review_contracts.py", production / "application" / "query_models.py"),
                check_contract_post_init.gated_modules(production),
            )
            messages = check_contract_post_init.check_production_tree(Path(directory))

        self.assertEqual(
            {"src/pinboard/mcp/review_contracts.py"},
            {message.split(":", 1)[0] for message in messages if message.startswith("src/")},
        )

    def test_production_tree_has_no_unexempted_post_init_or_stale_exemption(self) -> None:
        self.assertEqual((), check_contract_post_init.check_production_tree(Path(__file__).resolve().parent.parent))


if __name__ == "__main__":
    unittest.main()
