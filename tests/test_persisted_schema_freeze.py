"""Tests for the transitive persisted-schema freeze check and manifest."""

from pathlib import Path
from typing import Annotated, Literal
from unittest import TestCase

import msgspec
from scripts import check_persisted_schemas

REPO_ROOT = Path(__file__).resolve().parent.parent


class _NestedOriginal(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, msgspec.Meta(pattern=r"\A[a-z]+\z")]
    version: Literal["v1"]


class _NestedPatternChanged(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+\z")]
    version: Literal["v1"]


class _NestedLiteralChanged(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, msgspec.Meta(pattern=r"\A[a-z]+\z")]
    version: Literal["v2"]


class _NestedFieldAdded(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    code: Annotated[str, msgspec.Meta(pattern=r"\A[a-z]+\z")]
    version: Literal["v1"]
    extra: int


class _WrapperOriginal(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-example-wrapper/v1"]
    nested: _NestedOriginal


class _WrapperPatternMutated(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-example-wrapper/v1"]
    nested: _NestedPatternChanged


class _WrapperLiteralMutated(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-example-wrapper/v1"]
    nested: _NestedLiteralChanged


class _WrapperFieldMutated(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-example-wrapper/v1"]
    nested: _NestedFieldAdded


class PersistedSchemaFreezeTest(TestCase):
    def test_repository_persisted_schemas_match_checked_in_manifest(self) -> None:
        self.assertEqual((), check_persisted_schemas.check_production_tree(REPO_ROOT))
        # Spot-check that both current and compatibility persisted tags are frozen.
        for required_tag in (
            "pinboard-correction-source-review/v1",
            "pinboard-work-brief-review/v3",
            "pinboard-completion-review-package/v2",
            "pinboard-completion-review-package/v4",
            "pinboard-candidate-snapshot/v1",
            "pinboard-project-export/v13",
            "pinboard-covered-completion/v1",
            "pinboard-reviewed-completion/v2",
        ):
            self.assertIn(required_tag, check_persisted_schemas.PERSISTED_SCHEMA_MODELS)

    def test_transitive_nested_struct_mutations_fail_freeze_check(self) -> None:
        baseline_models: dict[str, check_persisted_schemas.StructTuple] = {
            "pinboard-example-wrapper/v1": (_WrapperOriginal,),
        }
        manifest = check_persisted_schemas.build_manifest(baseline_models)
        self.assertEqual((), check_persisted_schemas.check_manifest_against_models(manifest, baseline_models))

        for label, mutated_struct in (
            ("regex-pattern", _WrapperPatternMutated),
            ("literal-tag", _WrapperLiteralMutated),
            ("added-field", _WrapperFieldMutated),
        ):
            with self.subTest(mutation=label):
                errors = check_persisted_schemas.check_manifest_against_models(
                    manifest,
                    {"pinboard-example-wrapper/v1": (mutated_struct,)},
                )
                self.assertEqual(1, len(errors))
                self.assertIn("pinboard-example-wrapper/v1", errors[0])
                self.assertIn("mutated without bumping", errors[0])

    def test_missing_and_stale_manifest_entries_fail_freeze_check(self) -> None:
        baseline_models: dict[str, check_persisted_schemas.StructTuple] = {
            "pinboard-example-wrapper/v1": (_WrapperOriginal,),
        }
        manifest = check_persisted_schemas.build_manifest(baseline_models)

        missing_errors = check_persisted_schemas.check_manifest_against_models(
            {"manifest_version": 1, "schemas": {}},
            baseline_models,
        )
        self.assertEqual(1, len(missing_errors))
        self.assertIn("missing from", missing_errors[0])

        stale_errors = check_persisted_schemas.check_manifest_against_models(manifest, {})
        self.assertEqual(1, len(stale_errors))
        self.assertIn("stale persisted schema entry", stale_errors[0])

    def test_unregistered_schema_and_stale_classifications_fail_discovery(self) -> None:
        discovered = (
            check_persisted_schemas.DiscoveredSchemaStruct(
                "application/unregistered.py",
                "UnregisteredArtifact",
                12,
                ("pinboard-unregistered-artifact/v1",),
            ),
        )
        errors = check_persisted_schemas.check_discovery_classification(
            discovered,
            models={},
            nested_in_persisted=frozenset({("application/stale.py", "StaleNested")}),
            non_persisted_modules=frozenset({"mcp/stale_module.py"}),
            non_persisted_classes=frozenset({("application/stale.py", "StaleClass")}),
        )
        joined = "\n".join(errors)
        self.assertIn("pinboard-unregistered-artifact/v1", joined)
        self.assertIn("stale NON_PERSISTED_MODULES", joined)
        self.assertIn("stale NON_PERSISTED_CLASSES", joined)
        self.assertIn("stale NESTED_IN_PERSISTED", joined)
