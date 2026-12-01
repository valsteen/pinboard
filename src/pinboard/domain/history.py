import hashlib
import re
from dataclasses import dataclass
from typing import Annotated, Literal

import msgspec

from pinboard.domain import work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
)
from pinboard.domain.identifiers import CheckpointId, WorkItemId

type CanonicalLine = Annotated[str, msgspec.Meta(pattern=r"\A\S(?:[^\r\n]*\S)?\z")]
type Identity = Annotated[str, msgspec.Meta(pattern=r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z")]
# Human-read record text: pause and return reasons, checkpoint and review-continue acceptance evidence and
# scope-revision reasons. It is any non-empty string, line breaks included, and is stored and projected exactly as
# accepted, never trimmed or re-wrapped. Definitions and identities stay CanonicalLine.
type RecordText = Annotated[str, msgspec.Meta(min_length=1)]


# Markdown ends a line at CRLF, a bare CR or LF; record text keeps whichever it was accepted with.
_RECORD_LINE_BREAK = re.compile(r"(\r\n|\r|\n)")


def record_text_is_multiline(text: str) -> bool:
    return _RECORD_LINE_BREAK.search(text) is not None


def nest_record_text(text: str, indent: str) -> str:
    """Keep record text inside the Markdown container whose first line holds it.

    Every continuation line after a CRLF, CR or LF break is indented under the container, so no line of record text
    can start a heading or list item at the container's level; empty lines stay empty and each break keeps its
    accepted bytes. Single-line text is returned unchanged.
    """

    parts: list[str] = []
    cursor = 0
    for match in _RECORD_LINE_BREAK.finditer(text):
        line = text[cursor : match.start()]
        if cursor > 0 and line:
            parts.append(indent)
        parts.append(line)
        parts.append(match.group(0))
        cursor = match.end()
    tail = text[cursor:]
    if cursor > 0 and tail:
        parts.append(indent)
    parts.append(tail)
    return "".join(parts)


def _encoded_record(value: msgspec.Struct) -> bytes:
    return msgspec.json.encode(value, order="sorted") + b"\n"


class WorkObligationPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    obligation_id: Identity
    statement: CanonicalLine
    deferral_policy: work_models.ObligationDeferralPolicy


class ObligationOriginPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: Identity
    definition_revision: Annotated[int, msgspec.Meta(ge=1)]
    obligation_id: Identity


class OriginObligationPayload(WorkObligationPayload, frozen=True, forbid_unknown_fields=True):
    origin: ObligationOriginPayload | None


def obligation_origin(value: ObligationOriginPayload) -> work_models.ObligationOrigin:
    return work_models.ObligationOrigin(
        WorkItemId(value.item_id), value.definition_revision, work_models.ObligationId(value.obligation_id)
    )


def obligation_from_payload(value: WorkObligationPayload | OriginObligationPayload) -> work_models.DefinitionObligation:
    if isinstance(value, OriginObligationPayload) and value.origin is not None:
        return work_models.CarriedWorkObligation(
            work_models.ObligationId(value.obligation_id),
            value.statement,
            value.deferral_policy,
            obligation_origin(value.origin),
        )
    return work_models.WorkObligation(
        work_models.ObligationId(value.obligation_id), value.statement, value.deferral_policy
    )


class CheckpointDependencyPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item: Identity
    checkpoint: Identity


type DependencyPayload = Identity | CheckpointDependencyPayload


def dependency_from_payload(value: DependencyPayload) -> work_models.Dependency:
    if isinstance(value, str):
        return WorkItemId(value)
    return work_models.CheckpointDependency(WorkItemId(value.item), CheckpointId(value.checkpoint))


def dependency_payload(value: work_models.Dependency) -> DependencyPayload:
    if isinstance(value, str):
        return value
    return msgspec.convert({"item": value.item_id, "checkpoint": value.checkpoint_id}, type=CheckpointDependencyPayload)


class RouteFactsPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    size_class: work_models.SizeClass
    architecture_impact: work_models.ArchitectureImpact
    external_effects: work_models.ExternalEffects
    declares_checkpoints: bool


def route_facts_from_payload(value: RouteFactsPayload) -> work_models.RouteFacts:
    return work_models.RouteFacts(
        value.size_class, value.architecture_impact, value.external_effects, value.declares_checkpoints
    )


class _DefinitionFields(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
):
    title: CanonicalLine
    objective: CanonicalLine
    hypothesis: CanonicalLine
    evidence: tuple[CanonicalLine, ...]
    scope: Annotated[tuple[CanonicalLine, ...], msgspec.Meta(min_length=1)]
    non_scope: tuple[CanonicalLine, ...]
    acceptance_criteria: Annotated[tuple[CanonicalLine, ...], msgspec.Meta(min_length=1)]
    dependencies: tuple[DependencyPayload, ...]
    effect: CanonicalLine
    unlock: CanonicalLine
    checkout_policy: work_models.CheckoutPolicy
    obligations: Annotated[tuple[WorkObligationPayload, ...], msgspec.Meta(min_length=1)]
    checkpoints: tuple[Identity, ...]

    def __post_init__(self) -> None:
        for field, values in (
            ("acceptance_criteria", self.acceptance_criteria),
            ("checkpoints", self.checkpoints),
            ("evidence", self.evidence),
            ("non_scope", self.non_scope),
            ("scope", self.scope),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"{field} entries must be ordered and unique.")
        obligation_ids = tuple(value.obligation_id for value in self.obligations)
        if len(obligation_ids) != len(set(obligation_ids)):
            raise ValueError("obligation identities must be ordered and unique.")
        dependency_ids = tuple(value if isinstance(value, str) else value.item for value in self.dependencies)
        if len(dependency_ids) != len(set(dependency_ids)):
            raise ValueError("dependencies must contain one entry per prerequisite item.")


# Unclassified v2/v3 bytes remain readable and usable for route-independent revisions.
# They share this codec with classified definitions so retained digests never gain inferred route facts.
class WorkItemDefinitionPayload(
    _DefinitionFields,
    frozen=True,
    forbid_unknown_fields=True,
    omit_defaults=True,
    tag="pinboard-work-item-definition/v2",
    tag_field="schema",
):
    checkpoints: tuple[Identity, ...] = ()


def _require_origin(obligations: tuple[OriginObligationPayload, ...], origin_free_schema: str) -> None:
    """Origin-bearing schemas require at least one actual origin, including classified definitions."""
    if not any(value.origin is not None for value in obligations):
        raise ValueError(f"An origin-free definition uses {origin_free_schema}.")


class OriginWorkItemDefinitionPayload(
    WorkItemDefinitionPayload,
    frozen=True,
    forbid_unknown_fields=True,
    omit_defaults=True,
    tag="pinboard-work-item-definition/v3",
    tag_field="schema",
):
    obligations: Annotated[tuple[OriginObligationPayload, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_origin(self.obligations, "pinboard-work-item-definition/v2")


class ClassifiedWorkItemDefinitionPayload(
    _DefinitionFields,
    frozen=True,
    forbid_unknown_fields=True,
    tag="pinboard-work-item-definition/v4",
    tag_field="schema",
):
    route_facts: RouteFactsPayload

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.route_facts.declares_checkpoints != bool(self.checkpoints):
            raise ValueError("route_facts.declares_checkpoints must match the declared checkpoints.")


class ClassifiedOriginWorkItemDefinitionPayload(
    ClassifiedWorkItemDefinitionPayload,
    frozen=True,
    forbid_unknown_fields=True,
    tag="pinboard-work-item-definition/v5",
    tag_field="schema",
):
    obligations: Annotated[tuple[OriginObligationPayload, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_origin(self.obligations, "pinboard-work-item-definition/v4")


type DefinitionPayload = (
    WorkItemDefinitionPayload
    | OriginWorkItemDefinitionPayload
    | ClassifiedWorkItemDefinitionPayload
    | ClassifiedOriginWorkItemDefinitionPayload
)


class TransitionReceiptOutcome(msgspec.Struct, frozen=True, forbid_unknown_fields=True, omit_defaults=True):
    evidence: str | None
    outcome: str | None
    candidate: str | None = None
    checkpoint: str | None = None


class CheckpointAcceptanceOutcome(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    candidate: CanonicalLine
    checkpoint: CanonicalLine
    evidence: RecordText
    outcome: CanonicalLine


class CompletionAcceptanceOutcome(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    candidate: CanonicalLine
    evidence: CanonicalLine
    outcome: Literal["complete"]


@dataclass(frozen=True, slots=True)
class HistoryOutcome:
    outcome_schema: str
    payload: bytes


def encode_transition_receipt_outcome(
    *,
    evidence: str | None,
    outcome: str | None,
    candidate: str | None = None,
    checkpoint: str | None = None,
) -> bytes:
    return msgspec.json.encode(
        TransitionReceiptOutcome(evidence, outcome, candidate, checkpoint),
        order="sorted",
    )


def encode_checkpoint_acceptance_outcome(
    *,
    candidate: str,
    checkpoint: str,
    evidence: str,
    outcome: str,
) -> bytes:
    return msgspec.json.encode(
        CheckpointAcceptanceOutcome(candidate, checkpoint, evidence, outcome),
        order="sorted",
    )


def encode_completion_acceptance_outcome(*, candidate: str, evidence: str) -> bytes:
    return msgspec.json.encode(CompletionAcceptanceOutcome(candidate, evidence, "complete"), order="sorted")


type DefinitionInvalidCode = Literal[DecisionFailureCode.ITEM_DEFINITION_INVALID]


def work_item_definition_payload(
    definition: work_models.WorkItemDefinition,
) -> DecisionResult[DefinitionPayload, DefinitionInvalidCode]:
    carries_origins = any(isinstance(value, work_models.CarriedWorkObligation) for value in definition.obligations)
    route = definition.route_facts
    if route is None:
        schema = "pinboard-work-item-definition/v3" if carries_origins else "pinboard-work-item-definition/v2"
    else:
        schema = "pinboard-work-item-definition/v5" if carries_origins else "pinboard-work-item-definition/v4"
    try:
        payload: DefinitionPayload = msgspec.convert(
            {
                "acceptance_criteria": definition.acceptance_criteria,
                "dependencies": tuple(dependency_payload(value) for value in definition.dependencies),
                "effect": definition.effect,
                "evidence": definition.evidence,
                "hypothesis": definition.hypothesis,
                "non_scope": definition.non_scope,
                "objective": definition.objective,
                "schema": schema,
                "scope": definition.scope,
                "title": definition.title,
                "unlock": definition.unlock,
                "checkout_policy": definition.checkout_policy.value,
                "obligations": tuple(
                    {
                        "obligation_id": value.obligation_id,
                        "statement": value.statement,
                        "deferral_policy": value.deferral_policy.value,
                        **(
                            {
                                "origin": {
                                    "item_id": value.origin.item_id,
                                    "definition_revision": value.origin.definition_revision,
                                    "obligation_id": value.origin.obligation_id,
                                }
                                if isinstance(value, work_models.CarriedWorkObligation)
                                else None
                            }
                            if carries_origins
                            else {}
                        ),
                    }
                    for value in definition.obligations
                ),
                "checkpoints": definition.checkpoints,
                **(
                    {
                        "route_facts": {
                            "size_class": route.size_class.value,
                            "architecture_impact": route.architecture_impact.value,
                            "external_effects": route.external_effects.value,
                            "declares_checkpoints": route.declares_checkpoints,
                        }
                    }
                    if route is not None
                    else {}
                ),
            },
            type=DefinitionPayload,
            strict=True,
        )
        return payload
    except msgspec.ValidationError as error:
        return DecisionFailure(DecisionFailureCode.ITEM_DEFINITION_INVALID, f"Definition is invalid: {error}", None)


def accepted_definition_payload(definition: work_models.WorkItemDefinition) -> DefinitionPayload:
    """Build the canonical record of a definition that was validated where it entered.

    A definition enters through `work_item_definition_digest`, which validates this record's field constraints, or
    decodes from stored canonical bytes. Direct construction therefore yields the record and bytes that validation
    produced, without validating Pinboard's own value again.
    """
    fields = (
        definition.title,
        definition.objective,
        definition.hypothesis,
        definition.evidence,
        definition.scope,
        definition.non_scope,
        definition.acceptance_criteria,
        tuple(
            CheckpointDependencyPayload(value.item_id, value.checkpoint_id)
            if isinstance(value, work_models.CheckpointDependency)
            else value
            for value in definition.dependencies
        ),
        definition.effect,
        definition.unlock,
        definition.checkout_policy,
    )
    route = definition.route_facts
    route_facts = (
        None
        if route is None
        else RouteFactsPayload(
            route.size_class, route.architecture_impact, route.external_effects, route.declares_checkpoints
        )
    )
    if any(isinstance(value, work_models.CarriedWorkObligation) for value in definition.obligations):
        obligations = tuple(
            OriginObligationPayload(
                value.obligation_id,
                value.statement,
                value.deferral_policy,
                ObligationOriginPayload(
                    value.origin.item_id, value.origin.definition_revision, value.origin.obligation_id
                )
                if isinstance(value, work_models.CarriedWorkObligation)
                else None,
            )
            for value in definition.obligations
        )
        if route_facts is None:
            return OriginWorkItemDefinitionPayload(*fields, obligations, definition.checkpoints)
        return ClassifiedOriginWorkItemDefinitionPayload(*fields, obligations, definition.checkpoints, route_facts)
    plain = tuple(
        WorkObligationPayload(value.obligation_id, value.statement, value.deferral_policy)
        for value in definition.obligations
    )
    if route_facts is None:
        return WorkItemDefinitionPayload(*fields, plain, definition.checkpoints)
    return ClassifiedWorkItemDefinitionPayload(*fields, plain, definition.checkpoints, route_facts)


def accepted_definition_bytes(definition: work_models.WorkItemDefinition) -> bytes:
    """Encode a definition validated where it entered; its digest is the SHA-256 of these bytes."""
    return _encoded_record(accepted_definition_payload(definition))


def work_item_definition_bytes(
    definition: work_models.WorkItemDefinition,
) -> DecisionResult[bytes, DefinitionInvalidCode]:
    payload = work_item_definition_payload(definition)
    if isinstance(payload, DecisionFailure):
        return payload
    return _encoded_record(payload)


def work_item_definition_digest(
    definition: work_models.WorkItemDefinition,
) -> DecisionResult[str, DefinitionInvalidCode]:
    payload = work_item_definition_bytes(definition)
    if isinstance(payload, DecisionFailure):
        return payload
    return hashlib.sha256(payload).hexdigest()


def decode_work_item_definition(
    payload: bytes,
) -> DecisionResult[work_models.WorkItemDefinition, Literal[DecisionFailureCode.ITEM_DEFINITION_INVALID]]:
    try:
        record = msgspec.json.decode(payload, type=DefinitionPayload, strict=True)
    except msgspec.DecodeError as error:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_INVALID, f"Definition JSON is invalid: {error}", None
        )
    if _encoded_record(record) != payload:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_INVALID,
            "Definition JSON must use the canonical encoding.",
            None,
        )
    return work_item_definition_from_payload(record)


def work_item_definition_from_payload(record: DefinitionPayload) -> work_models.WorkItemDefinition:
    return work_models.WorkItemDefinition(
        record.title,
        record.objective,
        record.hypothesis,
        record.evidence,
        record.scope,
        record.non_scope,
        record.acceptance_criteria,
        tuple(dependency_from_payload(value) for value in record.dependencies),
        record.effect,
        record.unlock,
        record.checkout_policy,
        tuple(obligation_from_payload(value) for value in record.obligations),
        tuple(CheckpointId(value) for value in record.checkpoints),
        route_facts_from_payload(record.route_facts)
        if isinstance(record, ClassifiedWorkItemDefinitionPayload)
        else None,
    )
