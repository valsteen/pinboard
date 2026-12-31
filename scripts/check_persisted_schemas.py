"""Enforce a transitive freeze over every released persisted `pinboard-*/vN` schema.

Every persisted `pinboard-*/vN` msgspec record (accepted artifacts, SQLite definition and transition receipt payloads,
migration plans, hold labels, history archives, replacement proofs, and portable export) is registered in
`PERSISTED_SCHEMA_MODELS` and frozen as a resolved transitive JSON-schema snapshot in
`scripts/persisted_schemas_manifest.json`. Any unbumped mutation to a released tag or any transitively referenced nested
struct, enum, literal tag, or regex pattern fails `verify-repo`. Every newly added `pinboard-*/vN` struct in
`src/pinboard/` must also be classified here, and stale manifest or classification entries fail.

This module is outside the installed application and runs in process from the `verify-repo` group of `scripts/verify.py`.
"""

import argparse
import ast
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import msgspec

from pinboard.adapters import dispatch_operations
from pinboard.adapters.sqlite.migration import schema_procedure, schema_unblockers_v12
from pinboard.application import (
    action_models,
    base_advances,
    brief_source_models,
    cancellation_models,
    candidate_snapshots,
    close_compatibility,
    consolidation_models,
    decision_batches,
    definition_compatibility,
    design_notes,
    history_archives,
    pause_decisions_compatibility,
    pr_reviews,
    project_export,
    proposal_models,
    unblockers,
    work_brief_compatibility_models,
    work_brief_models,
)
from pinboard.domain import history, ordering

PRODUCTION_ROOT = Path("src/pinboard")
MANIFEST_RELATIVE_PATH = Path("scripts/persisted_schemas_manifest.json")
SCHEMA_TAG_PATTERN = re.compile(r"\Apinboard-[a-z0-9-]+/v\d+\Z")

type SchemaJsonValue = (
    bool | int | float | str | list[SchemaJsonValue] | tuple[SchemaJsonValue, ...] | dict[str, SchemaJsonValue] | None
)
type StructTuple = tuple[type[msgspec.Struct], ...]

# Every released persisted pinboard-*/vN schema tag mapped to the exact msgspec Struct(s) that decode/encode it.
PERSISTED_SCHEMA_MODELS: Mapping[str, StructTuple] = {
    # Definitions
    "pinboard-work-item-definition/v1": (definition_compatibility.HistoricalDefinitionV1,),
    "pinboard-work-item-definition/v2": (history.WorkItemDefinitionPayload,),
    "pinboard-work-item-definition/v3": (history.OriginWorkItemDefinitionPayload,),
    "pinboard-work-item-definition/v4": (history.ClassifiedWorkItemDefinitionPayload,),
    "pinboard-work-item-definition/v5": (history.ClassifiedOriginWorkItemDefinitionPayload,),
    # Proposals
    "pinboard-proposal/v6": (proposal_models.Proposal,),
    "pinboard-proposal/v7": (proposal_models.OriginProposal,),
    # Work briefs and brief reviews
    "pinboard-work-brief/v2": (work_brief_compatibility_models.HistoricalWorkBriefV2,),
    "pinboard-work-brief/v3": (work_brief_compatibility_models.HistoricalWorkBriefV3,),
    "pinboard-work-brief/v4": (work_brief_models.CompatibilityWorkBriefV4,),
    "pinboard-work-brief/v5": (work_brief_models.CompatibilityWorkBriefV5,),
    "pinboard-work-brief/v6": (work_brief_models.WorkBrief,),
    "pinboard-small-work-brief/v1": (work_brief_models.SmallWorkBrief,),
    "pinboard-work-brief-review/v2": (work_brief_compatibility_models.HistoricalWorkBriefReviewV2,),
    "pinboard-work-brief-review/v3": (work_brief_models.WorkBriefReview,),
    "pinboard-work-brief-review-needs-correction/v1": (work_brief_models.WorkBriefReviewNeedsCorrection,),
    # Candidate snapshots and reviews
    "pinboard-candidate-snapshot/v1": (
        candidate_snapshots.CommitCandidateSnapshot,
        candidate_snapshots.HistoricalWorkingTreeCandidateSnapshotV1,
    ),
    "pinboard-candidate-snapshot/v2": (candidate_snapshots.WorkingTreeCandidateSnapshot,),
    "pinboard-candidate-snapshot/v3": (
        candidate_snapshots.DeclaredCommitCandidateSnapshot,
        candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot,
    ),
    "pinboard-candidate-review/v2": (work_brief_models.CandidateReview,),
    # Correction source reviews and replacement readiness
    "pinboard-correction-source-review/v1": (
        work_brief_models.CorrectionSourceReview,
        work_brief_compatibility_models.HistoricalCorrectionSourceReviewV1,
    ),
    "pinboard-correction-source-review/v2": (work_brief_models.ReusedCoverageCorrectionReview,),
    "pinboard-local-correction-source-review/v1": (work_brief_models.LocalCorrectionSourceReview,),
    "pinboard-current-correction-source-review/v1": (
        work_brief_models.CurrentCrossBoundaryCorrectionReview,
        work_brief_models.CurrentLocalCorrectionReview,
    ),
    "pinboard-replacement-readiness-proof/v1": (dispatch_operations.ReplacementReadinessProof,),
    # Checkpoint, completion, landing difference, and history archive packages
    "pinboard-checkpoint-review-package/v3": (work_brief_models.CheckpointReviewPackageV3,),
    "pinboard-completion-review-package/v1": (work_brief_compatibility_models.HistoricalCompletionReviewPackageV1,),
    "pinboard-completion-review-package/v2": (work_brief_models.CompletionReviewPackage,),
    "pinboard-completion-review-package/v3": (
        work_brief_compatibility_models.HistoricalVerifiedCompletionReviewPackageV3,
    ),
    "pinboard-completion-review-package/v4": (work_brief_models.VerifiedCompletionReviewPackage,),
    "pinboard-landing-difference-review/v1": (work_brief_models.LandingDifferenceReview,),
    "pinboard-history-archive/v1": (history_archives.HistoryArchive,),
    # Transition receipt inputs and payloads persisted in SQLite transition_history
    "pinboard-attempt-amendment/v1": (action_models.RecordAmendmentInputPayload,),
    "pinboard-candidate-declaration/v1": (action_models.DeclaredSubmitReviewInputPayload,),
    "pinboard-close-decision/v1": (close_compatibility.StoredCloseDecisionInput,),
    "pinboard-covered-completion/v1": (work_brief_compatibility_models.HistoricalCoveredCompletionInput,),
    "pinboard-hold/v1": (unblockers.HoldReceiptInput,),
    "pinboard-rebind-attempt/v1": (base_advances.RebindReceipt,),
    "pinboard-rebind-attempt/v2": (base_advances.EarlyRebindReceipt,),
    "pinboard-refresh-base/v1": (base_advances.RefreshBaseReceipt,),
    "pinboard-item-revision/v1": (action_models.ReviseItemInputPayload,),
    "pinboard-live-order/v1": (ordering.OrderRequest,),
    "pinboard-live-order-placement-receipt/v1": (ordering.PlaceOrderReceipt,),
    "pinboard-pause-decisions/v1": (pause_decisions_compatibility.PauseDecisionsInput,),
    "pinboard-pause-decisions/v2": (decision_batches.PauseDecisionsV2Input,),
    "pinboard-pause-decisions/v3": (decision_batches.PauseDecisionsV3Input,),
    "pinboard-plain-pause/v1": (unblockers.PlainPauseReceiptInput,),
    "pinboard-planned-replacement/v1": (action_models.RecordPlannedReplacementInputPayload,),
    "pinboard-replacement-disposition/v1": (action_models.RetainTemporarilyInputPayload,),
    "pinboard-resolve-pause-decisions/v1": (decision_batches.ResolveDecisionsInput,),
    "pinboard-resolved-pause-decisions/v1": (decision_batches.ResolvedDecisionsReceipt,),
    "pinboard-return-for-correction/v2": (action_models.ReturnForCorrectionReceiptV2,),
    "pinboard-return-for-correction/v3": (action_models.ReturnForCorrectionReceiptV3,),
    "pinboard-reviewed-completion/v2": (work_brief_compatibility_models.HistoricalReviewedCompletionInputV2,),
    "pinboard-reviewed-completion/v3": (action_models.ReviewedCompletionReceiptPayload,),
    "pinboard-revised-resume/v1": (decision_batches.AttemptResumeReceipt,),
    "pinboard-same-brief-resume/v1": (decision_batches.AttemptResumeReceipt,),
    # Cancellation and consolidation records/previews/bindings
    "pinboard-cancellation-binding/v1": (cancellation_models.CancellationBinding,),
    "pinboard-cancellation-preview/v1": (cancellation_models.CompatibilityCancellationPreviewV1,),
    "pinboard-cancellation-preview/v2": (cancellation_models.CancellationPreview,),
    "pinboard-cancellation/v1": (cancellation_models.CompatibilityCancellationRecordV1,),
    "pinboard-cancellation/v2": (cancellation_models.CurrentCancellationRecord,),
    "pinboard-consolidation-binding/v1": (consolidation_models.CompatibilityBindingV1,),
    "pinboard-consolidation-binding/v2": (consolidation_models.CompatibilityBindingV2,),
    "pinboard-consolidation-binding/v3": (consolidation_models.Binding,),
    "pinboard-consolidation-preview/v1": (consolidation_models.CompatibilityPreviewV1,),
    "pinboard-consolidation-preview/v2": (consolidation_models.CompatibilityPreviewV2,),
    "pinboard-consolidation-preview/v3": (consolidation_models.Preview,),
    "pinboard-consolidation/v1": (consolidation_models.CompatibilityRecordV1,),
    "pinboard-consolidation/v2": (consolidation_models.CompatibilityRecordV2,),
    "pinboard-consolidation/v3": (consolidation_models.Record,),
    # Saved source plans and PR review records
    "pinboard-brief-source-plan/v1": (brief_source_models.CheckoutPlanView,),
    "pinboard-brief-source-plan/v2": (brief_source_models.RevisionPlanView,),
    "pinboard-pr-head-observation/v1": (pr_reviews.HeadObservation,),
    "pinboard-pr-review-brief/v1": (pr_reviews.ReviewBrief,),
    "pinboard-pr-review-brief-review/v1": (pr_reviews.BriefReview,),
    "pinboard-pr-review-round/v1": (pr_reviews.ReviewRound,),
    "pinboard-pr-review-close/v1": (pr_reviews.ReviewClose,),
    # Migration plans and hold labels
    "pinboard-hold-labels/v1": (schema_unblockers_v12.HoldLabels,),
    "pinboard-schema-plan/v1": (
        schema_procedure.CompatibilityForwardPlan,
        schema_procedure.CompatibilityReversePlan,
        schema_procedure.CompatibilityUnchangedPlan,
    ),
    "pinboard-schema-plan/v2": (
        schema_procedure.CompatibilityAdvancePlanV2,
        schema_procedure.CompatibilityCurrentPlanV2,
        schema_procedure.CompatibilityRestorePlanV2,
    ),
    "pinboard-schema-plan/v3": (
        schema_procedure.OwnershipAdvancePlan,
        schema_procedure.OwnershipCurrentPlan,
        schema_procedure.OwnershipRestorePlan,
    ),
    "pinboard-schema-plan/v4": (
        schema_procedure.DependencyAdvancePlan,
        schema_procedure.DependencyCurrentPlan,
        schema_procedure.DependencyRestorePlan,
    ),
    "pinboard-schema-plan/v5": (
        schema_procedure.DecisionBatchAdvancePlan,
        schema_procedure.DecisionBatchCurrentPlan,
        schema_procedure.DecisionBatchRestorePlan,
    ),
    "pinboard-schema-plan/v6": (
        schema_procedure.MembershipAdvancePlan,
        schema_procedure.MembershipCurrentPlan,
        schema_procedure.MembershipRestorePlan,
    ),
    "pinboard-schema-plan/v7": (
        schema_procedure.UnblockerAdvancePlan,
        schema_procedure.UnblockerCurrentPlan,
        schema_procedure.UnblockerRestorePlan,
    ),
    "pinboard-schema-plan/v8": (
        schema_procedure.AmendmentAdvancePlan,
        schema_procedure.AmendmentCurrentPlan,
        schema_procedure.AmendmentRestorePlan,
    ),
    "pinboard-schema-plan/v9": (
        schema_procedure.HoldReleaseAdvancePlan,
        schema_procedure.HoldReleaseCurrentPlan,
        schema_procedure.HoldReleaseRestorePlan,
    ),
    "pinboard-schema-plan/v10": (
        schema_procedure.AmendmentLifetimeAdvancePlan,
        schema_procedure.AmendmentLifetimeCurrentPlan,
        schema_procedure.AmendmentLifetimeRestorePlan,
    ),
    "pinboard-schema-plan/v11": (
        schema_procedure.BehavioralAmendmentAdvancePlan,
        schema_procedure.BehavioralAmendmentCurrentPlan,
        schema_procedure.BehavioralAmendmentRestorePlan,
    ),
    "pinboard-schema-plan/v12": (
        schema_procedure.CheckpointHoldAdvancePlan,
        schema_procedure.CheckpointHoldCurrentPlan,
        schema_procedure.CheckpointHoldRestorePlan,
    ),
    "pinboard-schema-plan/v13": (
        schema_procedure.BriefLineageAdvancePlan,
        schema_procedure.BriefLineageCurrentPlan,
        schema_procedure.BriefLineageRestorePlan,
    ),
    "pinboard-schema-plan/v14": (
        schema_procedure.QueueRevisionAdvancePlan,
        schema_procedure.QueueRevisionCurrentPlan,
        schema_procedure.QueueRevisionRestorePlan,
    ),
    "pinboard-schema-plan/v15": (
        schema_procedure.DesignNoteAdvancePlan,
        schema_procedure.DesignNoteCurrentPlan,
        schema_procedure.DesignNoteRestorePlan,
    ),
    "pinboard-schema-plan/v16": (
        schema_procedure.ReviewPauseAdvancePlan,
        schema_procedure.ReviewPauseCurrentPlan,
        schema_procedure.ReviewPauseRestorePlan,
    ),
    "pinboard-schema-plan/v17": (
        schema_procedure.ArtifactBlobAdvancePlan,
        schema_procedure.ArtifactBlobCurrentPlan,
        schema_procedure.ArtifactBlobRestorePlan,
    ),
    "pinboard-design-note/v1": (design_notes.DesignNote,),
    # Portable project export (transitively covers ProjectExportCheckpointPackageV3 and CompletionReviewPackageV1..V4)
    "pinboard-project-export/v9": (project_export.ProjectExport,),
    "pinboard-project-export/v10": (project_export.ProjectExportV10,),
    "pinboard-project-export/v11": (project_export.ProjectExportV11,),
    "pinboard-project-export/v12": (project_export.ProjectExportV12,),
    "pinboard-project-export/v13": (project_export.ProjectExportV13,),
}

# Structs declaring a pinboard-*/vN tag that are already transitively frozen inside a registered parent schema.
NESTED_IN_PERSISTED: frozenset[tuple[str, str]] = frozenset(
    {
        ("domain/ordering.py", "PlaceOrderRequest"),
        ("application/project_export.py", "ProjectExportCheckpointPackageV3"),
        ("application/project_export.py", "ProjectExportCompletionReviewPackageV1"),
        ("application/project_export.py", "ProjectExportCompletionReviewPackageV2"),
        ("application/project_export.py", "ProjectExportCompletionReviewPackageV3"),
        ("application/project_export.py", "ProjectExportCompletionReviewPackageV4"),
    }
)

# Modules whose pinboard-*/vN structs are ephemeral transport responses, static catalogs, starters, or replaceable views.
NON_PERSISTED_MODULES: frozenset[str] = frozenset(
    {
        "adapters/files/map_page.py",
        "adapters/files/views.py",
        "application/dispatch_models.py",
        "application/obligation_coverage.py",
        "application/query_models.py",
        "application/work_brief_contract.py",
        "cli/cli_output.py",
        "cli/code_catalog.py",
        "cli/invocation_capture.py",
        "cli/migration/schema_migration.py",
        "cli/tool_contract.py",
        "cli/work_inspection.py",
        "cli/work_state_models.py",
        "mcp/consolidation_contracts.py",
        "mcp/contracts.py",
        "mcp/execution.py",
        "mcp/initiative_contracts.py",
        "mcp/query_contracts.py",
        "mcp/instructions.py",
    }
)

# Individual ephemeral structs living inside modules that also own persisted schemas.
NON_PERSISTED_CLASSES: frozenset[tuple[str, str]] = frozenset(
    {
        ("application/brief_source_models.py", "BriefSourcePlanOutputReceipt"),
        ("application/brief_sources.py", "BriefSourceBatchPayload"),
    }
)


@dataclass(frozen=True, slots=True)
class DiscoveredSchemaStruct:
    module: str
    qualified_name: str
    line: int
    tags: tuple[str, ...]


def _literal_schema_tags(annotation: ast.expr) -> tuple[str, ...]:
    if not isinstance(annotation, ast.Subscript):
        return ()
    target = annotation.value
    is_literal = (isinstance(target, ast.Name) and target.id == "Literal") or (
        isinstance(target, ast.Attribute) and target.attr == "Literal"
    )
    if not is_literal:
        return ()
    slice_node = annotation.slice
    elements = slice_node.elts if isinstance(slice_node, ast.Tuple) else (slice_node,)
    return tuple(
        element.value
        for element in elements
        if isinstance(element, ast.Constant)
        and isinstance(element.value, str)
        and SCHEMA_TAG_PATTERN.fullmatch(element.value) is not None
    )


def _walk_schema_structs(node: ast.AST, module: str, scope: tuple[str, ...]) -> list[DiscoveredSchemaStruct]:
    found: list[DiscoveredSchemaStruct] = []
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            next_scope = (*scope, child.name)
            tags: list[str] = []
            tag_value: str | None = None
            tag_field: str | None = None
            for keyword in child.keywords:
                if (
                    keyword.arg == "tag"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ):
                    tag_value = keyword.value.value
                elif (
                    keyword.arg == "tag_field"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ):
                    tag_field = keyword.value.value
            if tag_field == "schema" and tag_value is not None and SCHEMA_TAG_PATTERN.fullmatch(tag_value) is not None:
                tags.append(tag_value)
            for statement in child.body:
                if (
                    isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                    and statement.target.id == "schema"
                ):
                    tags.extend(_literal_schema_tags(statement.annotation))
            if tags:
                found.append(
                    DiscoveredSchemaStruct(module, ".".join(next_scope), child.lineno, tuple(dict.fromkeys(tags)))
                )
            found.extend(_walk_schema_structs(child, module, next_scope))
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.extend(_walk_schema_structs(child, module, (*scope, child.name)))
        else:
            found.extend(_walk_schema_structs(child, module, scope))
    return found


def discover_schema_structs(production: Path) -> tuple[DiscoveredSchemaStruct, ...]:
    """Discover every class in `src/pinboard/` declaring a `pinboard-*/vN` schema tag."""
    discovered: list[DiscoveredSchemaStruct] = []
    for path in sorted(production.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "pinboard-" not in source:
            continue
        module = path.relative_to(production).as_posix()
        discovered.extend(_walk_schema_structs(ast.parse(source, filename=module), module, ()))
    return tuple(discovered)


def _strip_descriptions(value: SchemaJsonValue) -> SchemaJsonValue:
    if isinstance(value, dict):
        return {key: _strip_descriptions(child) for key, child in sorted(value.items()) if key != "description"}
    if isinstance(value, (list, tuple)):
        return [_strip_descriptions(item) for item in value]
    return value


def schema_entry_for_models(structs: StructTuple) -> dict[str, SchemaJsonValue]:
    """Build the canonical transitive JSON-schema snapshot for one persisted schema tag."""
    schemas, components = msgspec.json.schema_components(structs, ref_template="#/$defs/{name}")
    model_names: list[SchemaJsonValue] = [f"{cls.__module__}.{cls.__qualname__}" for cls in structs]
    if structs == (work_brief_models.CompatibilityWorkBriefV5,):
        # The released v5 root kept this public manifest identity when its Python class was renamed.
        released = components.pop("CompatibilityWorkBriefV5")
        released["title"] = "WorkBrief"
        components["WorkBrief"] = released
        schemas[0]["$ref"] = schemas[0]["$ref"].replace("CompatibilityWorkBriefV5", "WorkBrief")
        model_names = ["pinboard.application.work_brief_models.WorkBrief"]
    if structs == (pause_decisions_compatibility.PauseDecisionsInput,):
        # Keep the released manifest identity after moving the unchanged decoder to its compatibility owner.
        model_names = ["pinboard.application.decision_batches.PauseDecisionsInput"]
    raw_entry: SchemaJsonValue = {
        "models": model_names,
        "schemas": list(schemas),
        "$defs": components,
    }
    normalized = _strip_descriptions(raw_entry)
    assert isinstance(normalized, dict)
    return normalized


def build_manifest(
    models: Mapping[str, StructTuple] = PERSISTED_SCHEMA_MODELS,
) -> dict[str, SchemaJsonValue]:
    """Compute the complete deterministic manifest for all registered persisted schemas."""
    entries: dict[str, SchemaJsonValue] = {tag: schema_entry_for_models(models[tag]) for tag in sorted(models)}
    return {
        "manifest_version": 1,
        "schemas": entries,
    }


def _module_relpath(cls: type[msgspec.Struct]) -> str:
    module_name = cls.__module__
    prefix = "pinboard."
    assert module_name.startswith(prefix), module_name
    return module_name.removeprefix(prefix).replace(".", "/") + ".py"


def _diff_json(expected: SchemaJsonValue, observed: SchemaJsonValue, path: str) -> list[str]:
    if type(expected) is not type(observed):
        return [f"{path}: type changed ({type(expected).__name__} -> {type(observed).__name__})"]
    if isinstance(expected, dict) and isinstance(observed, dict):
        diffs: list[str] = []
        for key in sorted(set(expected) | set(observed)):
            child_path = f"{path}.{key}" if path else key
            if key not in expected:
                diffs.append(f"{child_path}: added")
            elif key not in observed:
                diffs.append(f"{child_path}: removed")
            else:
                diffs.extend(_diff_json(expected[key], observed[key], child_path))
        return diffs
    if isinstance(expected, list) and isinstance(observed, list):
        if expected == observed:
            return []
        if len(expected) != len(observed):
            return [f"{path}: list length changed ({len(expected)} -> {len(observed)})"]
        diffs = []
        for index, (exp_item, obs_item) in enumerate(zip(expected, observed, strict=True)):
            diffs.extend(_diff_json(exp_item, obs_item, f"{path}[{index}]"))
        return diffs
    if expected != observed:
        return [f"{path}: value changed ({expected!r} -> {observed!r})"]
    return []


def check_manifest_against_models(
    recorded_manifest: Mapping[str, SchemaJsonValue],
    models: Mapping[str, StructTuple] = PERSISTED_SCHEMA_MODELS,
) -> tuple[str, ...]:
    """Compare computed transitive schemas against a recorded manifest."""
    errors: list[str] = []
    recorded_schemas = recorded_manifest.get("schemas")
    if not isinstance(recorded_schemas, dict):
        return ("Persisted schema manifest is malformed: missing object 'schemas'.",)
    computed = build_manifest(models)["schemas"]
    assert isinstance(computed, dict)
    for tag in sorted(set(recorded_schemas) | set(computed)):
        if tag not in recorded_schemas:
            errors.append(
                f"Persisted schema '{tag}' is registered in PERSISTED_SCHEMA_MODELS but missing from "
                f"{MANIFEST_RELATIVE_PATH}. Regenerate the manifest only after confirming this is a new schema version."
            )
        elif tag not in computed:
            errors.append(
                f"{MANIFEST_RELATIVE_PATH}: stale persisted schema entry '{tag}' is no longer registered in "
                "PERSISTED_SCHEMA_MODELS."
            )
        else:
            diffs = _diff_json(recorded_schemas[tag], computed[tag], "")
            if diffs:
                preview = "; ".join(diffs[:6])
                more = f" (+{len(diffs) - 6} more)" if len(diffs) > 6 else ""
                errors.append(
                    f"Persisted schema '{tag}' mutated without bumping its version or preserving a compatibility "
                    f"union: {preview}{more}"
                )
    return tuple(errors)


def check_discovery_classification(
    discovered: Sequence[DiscoveredSchemaStruct],
    *,
    models: Mapping[str, StructTuple] = PERSISTED_SCHEMA_MODELS,
    nested_in_persisted: frozenset[tuple[str, str]] = NESTED_IN_PERSISTED,
    non_persisted_modules: frozenset[str] = NON_PERSISTED_MODULES,
    non_persisted_classes: frozenset[tuple[str, str]] = NON_PERSISTED_CLASSES,
) -> tuple[str, ...]:
    """Verify every discovered `pinboard-*/vN` struct is classified and no classification entry is stale."""
    errors: list[str] = []
    registered_by_tag: dict[str, set[tuple[str, str]]] = {
        tag: {(_module_relpath(cls), cls.__qualname__) for cls in structs} for tag, structs in models.items()
    }
    used_non_persisted_modules: set[str] = set()
    used_non_persisted_classes: set[tuple[str, str]] = set()
    used_nested: set[tuple[str, str]] = set()
    for item in discovered:
        identity = (item.module, item.qualified_name)
        if item.module in non_persisted_modules:
            used_non_persisted_modules.add(item.module)
            continue
        if identity in non_persisted_classes:
            used_non_persisted_classes.add(identity)
            continue
        if identity in nested_in_persisted:
            used_nested.add(identity)
            continue
        errors.extend(
            f"src/pinboard/{item.module}:{item.line}: {item.qualified_name} declares '{tag}' but is not "
            "registered in scripts/check_persisted_schemas.py (PERSISTED_SCHEMA_MODELS or non-persisted)."
            for tag in item.tags
            if identity not in registered_by_tag.get(tag, set())
        )
    errors.extend(
        f"scripts/check_persisted_schemas.py: stale NON_PERSISTED_MODULES entry '{stale_module}'."
        for stale_module in sorted(non_persisted_modules - used_non_persisted_modules)
    )
    errors.extend(
        f"scripts/check_persisted_schemas.py: stale NON_PERSISTED_CLASSES entry '{stale_module}:{stale_class}'."
        for stale_module, stale_class in sorted(non_persisted_classes - used_non_persisted_classes)
    )
    errors.extend(
        f"scripts/check_persisted_schemas.py: stale NESTED_IN_PERSISTED entry '{stale_module}:{stale_class}'."
        for stale_module, stale_class in sorted(nested_in_persisted - used_nested)
    )
    return tuple(errors)


def check_production_tree(root: Path) -> tuple[str, ...]:
    """Run both AST schema discovery classification and transitive manifest verification."""
    manifest_path = root / MANIFEST_RELATIVE_PATH
    errors: list[str] = list(check_discovery_classification(discover_schema_structs(root / PRODUCTION_ROOT)))
    if not manifest_path.is_file():
        errors.append(f"Missing persisted schema freeze manifest at {MANIFEST_RELATIVE_PATH}.")
        return tuple(errors)
    try:
        recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        errors.append(f"Cannot read {MANIFEST_RELATIVE_PATH}: {error}")
        return tuple(errors)
    if not isinstance(recorded, dict):
        errors.append(f"{MANIFEST_RELATIVE_PATH} must contain a JSON object.")
        return tuple(errors)
    errors.extend(check_manifest_against_models(recorded))
    return tuple(errors)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-manifest",
        action="store_true",
        help="Write the computed transitive JSON-schema manifest to scripts/persisted_schemas_manifest.json.",
    )
    options = parser.parse_args(arguments)
    root = Path(__file__).resolve().parent.parent
    if options.write_manifest:
        discovery_errors = check_discovery_classification(discover_schema_structs(root / PRODUCTION_ROOT))
        if discovery_errors:
            for message in discovery_errors:
                print(message)
            return 1
        manifest_path = root / MANIFEST_RELATIVE_PATH
        manifest_path.write_text(json.dumps(build_manifest(), sort_keys=True, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {MANIFEST_RELATIVE_PATH} ({len(PERSISTED_SCHEMA_MODELS)} persisted schemas).")
        return 0
    messages = check_production_tree(root)
    for message in messages:
        print(message)
    return int(bool(messages))


if __name__ == "__main__":
    raise SystemExit(main())
