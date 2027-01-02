"""Generate negotiated MCP request and result schemas."""

from copy import deepcopy
from functools import cache
from types import UnionType
from typing import TypeAliasType, TypeForm, assert_never, get_args

import msgspec

from pinboard.application import action_models, decision_batches, dispatch_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.domain.history import CanonicalLine, Identity
from pinboard.domain.identifiers import RUNTIME_IDENTITY_PATTERN, RuntimeIdentity
from pinboard.mcp.contract_values import PathComponent, RootPath
from pinboard.mcp.contracts import (
    ActionsRequest,
    BriefPublishRequest,
    DispatchRequest,
    ExecutorBusyResult,
    JsonSchemaValue,
    OrderRequest,
    PlaceOrderRequest,
    SchemaUnsupportedResult,
    SmallBriefPublishRequest,
    StorageRecoveryUnchanged,
    StorageRecoveryUnconfirmed,
    SubjectActionsRequest,
    TracePreflightRejection,
    TransitionRequest,
    _committed_transition_surfaces,
    action_invocation_tool,
)


def _portable_pattern(pattern: str) -> tuple[str, str | None]:
    if not pattern.startswith(r"\A") or not pattern.endswith(r"\z"):
        raise ValueError(f"Unsupported canonical MCP pattern: {pattern}")
    component = r"(?:[^./\r\n\x00]|\.[^./\r\n\x00]|\.\.[^/\r\n\x00])[^/\r\n\x00]*"
    trimmed_component = (
        r"(?:[^.\s/\r\n\x00](?:[^/\r\n\x00]*[^\s/\r\n\x00])?"
        r"|\.(?:[^.\s/\r\n\x00]|[^./\r\n\x00][^/\r\n\x00]*[^\s/\r\n\x00]"
        r"|\.[^/\r\n\x00]*[^\s/\r\n\x00]))"
    )
    special = {
        r"\A(?!\.{1,2}\z)[^/\r\n\x00]+\z": f"^{component}$",
        RUNTIME_IDENTITY_PATTERN: f"^{trimmed_component}$",
    }
    # Advertised patterns carry these code points as literal characters, never as \u escapes, which RE2 rejects.
    python_space = "\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
    projected = special.get(pattern, f"^{pattern[2:-2]}$")
    projected = projected.replace(r"\S", f"[^{python_space}]").replace(r"\s", python_space)
    if any(marker in projected for marker in (r"\A", r"\z", "(?=", "(?!", "(?<=", "(?<!")):
        raise ValueError(f"Unsupported canonical MCP pattern: {pattern}")
    if pattern == r"\A[^\x00]+\z":
        return projected, None
    if pattern == r"\A[^\n]+\z":
        return projected, r"\n$"
    if pattern in (r"\A(?!\.{1,2}\z)[^/\r\n\x00]+\z", r"\A[^\x00\r\n]+\z"):
        return projected, r"[\r\n]$"
    return projected, r"[\r\n" "\u2028\u2029]$"


def _project_regex_patterns(schema: dict[str, JsonSchemaValue]) -> None:
    """Expose canonical field formats with ECMAScript-compatible patterns."""

    seen: set[int] = set()

    def visit(value: JsonSchemaValue) -> None:
        if isinstance(value, (dict, list)):
            if id(value) in seen:
                return
            seen.add(id(value))
        if isinstance(value, dict):
            for key, child in list(value.items()):
                if key not in {"const", "enum", "default", "examples"}:
                    visit(child)
            pattern = value.get("pattern")
            if isinstance(pattern, str):
                projected, terminator = _portable_pattern(pattern)
                value["pattern"] = projected
                if terminator is not None:
                    # ECMAScript $ also matches just before a final line terminator.
                    if "not" in value:
                        raise ValueError(f"MCP pattern already has composed constraints: {pattern}")
                    value["not"] = {"pattern": terminator}
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(schema)


def project_regex_patterns(schema: dict[str, JsonSchemaValue]) -> None:
    """Expose canonical field formats with ECMAScript-compatible patterns."""

    _project_regex_patterns(schema)


@cache
def _cached_delta_review_payload_schema() -> dict[str, JsonSchemaValue]:
    schema = schema_for(work_brief_models.WorkBriefDeltaReview)
    _project_regex_patterns(schema)
    return schema


def delta_review_payload_schema() -> dict[str, JsonSchemaValue]:
    """Return the projected JSON schema for pinboard-work-brief-review/v4 payloads."""

    return deepcopy(_cached_delta_review_payload_schema())


@cache
def _cached_schema_for(boundary_type: type[msgspec.Struct]) -> dict[str, JsonSchemaValue]:
    schema: dict[str, JsonSchemaValue] = msgspec.json.schema(
        boundary_type, schema_hook=dispatch_models.dispatch_environment_schema_hook
    )
    reference = schema.pop("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
        raise ValueError("The MCP request schema must have one named root record.")
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict):
        raise TypeError("The MCP request schema must contain named definitions.")
    definition = definitions.get(reference.removeprefix("#/$defs/"))
    if not isinstance(definition, dict):
        raise TypeError("The MCP request schema root must be an object definition.")
    return {**definition, **schema}


def schema_for(boundary_type: type[msgspec.Struct]) -> dict[str, JsonSchemaValue]:
    """Return one host-facing MCP request schema from a strict msgspec record."""
    return deepcopy(_cached_schema_for(boundary_type))


@cache
def _cached_brief_publish_request_schema() -> dict[str, JsonSchemaValue]:
    schema = schema_for(BriefPublishRequest)
    small = schema_for(SmallBriefPublishRequest)
    definitions = schema.get("$defs")
    small_definitions = small.get("$defs")
    properties = schema.get("properties")
    small_properties = small.get("properties")
    if not (
        isinstance(definitions, dict)
        and isinstance(small_definitions, dict)
        and isinstance(properties, dict)
        and isinstance(small_properties, dict)
    ):
        raise TypeError("Brief publication schemas must contain properties and named definitions.")
    small_definitions.pop(SmallBriefPublishRequest.__name__)
    definitions.update(small_definitions)
    properties["brief"] = {"oneOf": [properties["brief"], small_properties["brief"]]}
    return schema


def brief_publish_request_schema() -> dict[str, JsonSchemaValue]:
    """Advertise both brief records the publication decoder selects by brief.schema."""

    return deepcopy(_cached_brief_publish_request_schema())


@cache
def _cached_dispatch_request_schema(request: type[DispatchRequest]) -> dict[str, JsonSchemaValue]:
    schema = schema_for(request)
    definitions = schema.pop("$defs")
    assert isinstance(definitions, dict)

    def inline(value: JsonSchemaValue) -> JsonSchemaValue:
        if isinstance(value, dict):
            if "$ref" in value:
                reference = value["$ref"]
                if set(value) != {"$ref"} or not isinstance(reference, str) or not reference.startswith("#/$defs/"):
                    raise ValueError("Dispatch schema requires standalone local definition references.")
                return inline(definitions[reference.removeprefix("#/$defs/")])
            return {
                key: child if key in {"const", "enum", "default", "examples"} else inline(child)
                for key, child in value.items()
                if key != "discriminator"
            }
        if isinstance(value, list):
            return [inline(child) for child in value]
        return value

    result = inline(schema)
    assert isinstance(result, dict)
    return result


def dispatch_request_schema(request: type[DispatchRequest]) -> dict[str, JsonSchemaValue]:
    """Inline dispatch records so host reference-expansion limits retain every choice."""

    return deepcopy(_cached_dispatch_request_schema(request))


def _wrapped_request_schema(*members: TypeForm[msgspec.Struct]) -> dict[str, JsonSchemaValue]:
    schemas, definitions = msgspec.json.schema_components(members)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["request"],
        "properties": {"request": {"oneOf": list[JsonSchemaValue](schemas)}},
        "$defs": definitions,
    }


@cache
def _cached_order_request_schema() -> dict[str, JsonSchemaValue]:
    return _wrapped_request_schema(OrderRequest, PlaceOrderRequest)


def order_request_schema() -> dict[str, JsonSchemaValue]:
    """Advertise unchanged replacement input alongside strict placement input."""
    return deepcopy(_cached_order_request_schema())


def actions_request_schema() -> dict[str, JsonSchemaValue]:
    """Advertise the existing all/exact request and the disjoint focused subject request."""
    return _wrapped_request_schema(ActionsRequest, SubjectActionsRequest)


@cache
def _cached_transition_request_schema() -> dict[str, JsonSchemaValue]:
    schema = _wrapped_request_schema(*get_args(TransitionRequest.__value__))
    # Share exact field definitions across the typed leaves before projecting their regexes to the host dialect.
    shared_fields = {
        "RuntimeIdentity": msgspec.json.schema(RuntimeIdentity),
        "CanonicalLine": msgspec.json.schema(CanonicalLine),
        "PathComponent": msgspec.json.schema(PathComponent),
        "RootPath": msgspec.json.schema(RootPath),
        "Identity": msgspec.json.schema(Identity),
    }

    def share(value: JsonSchemaValue) -> JsonSchemaValue:
        if isinstance(value, dict):
            for name, field in shared_fields.items():
                if value == field:
                    return {"$ref": f"#/$defs/{name}"}
            return {
                key: child if key in {"const", "enum", "default", "examples"} else share(child)
                for key, child in value.items()
            }
        if isinstance(value, list):
            return [share(child) for child in value]
        return value

    result = share(schema)
    assert isinstance(result, dict)
    definitions = result["$defs"]
    assert isinstance(definitions, dict)
    assert shared_fields.keys().isdisjoint(definitions)
    definitions.update(shared_fields)
    return result


def transition_request_schema() -> dict[str, JsonSchemaValue]:
    """Advertise exactly the leaves of the union that the transition decoder returns."""

    return deepcopy(_cached_transition_request_schema())


def _action_semantics_constraint(kind: decision_models.ActionKind) -> dict[str, JsonSchemaValue]:
    semantics = decision_models.action_semantics(kind)
    roles = [role.value for role in semantics.permitted_roles]
    return {
        "type": "object",
        "properties": {
            "use_case": {"const": semantics.use_case},
            "effect": {"const": semantics.lifecycle_effect.value},
            "permitted_roles": {
                "type": "array",
                "prefixItems": [{"const": role} for role in roles],
                "minItems": len(roles),
                "maxItems": len(roles),
            },
            "subject_kind": {"const": semantics.subject_kind.value},
            "lifecycle_precondition": {"const": semantics.lifecycle_precondition.value},
            "practical_result": {"const": semantics.practical_result},
        },
    }


def _apply_action_constraints(definitions: dict[str, JsonSchemaValue]) -> None:
    definition = definitions.get("ActionView")
    if not isinstance(definition, dict):
        return
    input_contract = definitions["InputContractView"]
    assert isinstance(input_contract, dict)
    required = input_contract["required"]
    assert isinstance(required, list)
    input_contract["required"] = [field for field in required if field != "payload_schema"]
    authority_shapes: list[JsonSchemaValue] = [
        {
            "properties": {
                "authorization": {"const": "observer"},
                "subject_revision": {"type": "null"},
                "lease_id": {"type": "null"},
                "generation": {"type": "null"},
            }
        },
        {
            "properties": {
                "authorization": {"const": "project"},
                "subject_revision": {"type": ["string", "null"]},
                "lease_id": {"type": "null"},
                "generation": {"type": "null"},
            }
        },
        {
            "properties": {
                "authorization": {"const": "attempt"},
                "subject_revision": {"type": "string"},
                "lease_id": {"type": "string"},
                "generation": {"type": "integer", "minimum": 1},
            }
        },
        {
            "properties": {
                "authorization": {"const": "preparation"},
                "subject_revision": {"type": "string"},
                "lease_id": {"type": "string"},
                "generation": {"type": "integer", "minimum": 1},
            }
        },
    ]
    role_authorities = {
        decision_models.Role.OBSERVER: "observer",
        decision_models.Role.PROJECT: "project",
        decision_models.Role.WORKER: "attempt",
        decision_models.Role.PREPARER: "preparation",
    }
    authority_correlations: list[JsonSchemaValue] = [{"oneOf": authority_shapes}]
    for role, authority in role_authorities.items():
        authority_correlations.append(
            {
                "if": {"properties": {"authorization": {"const": authority}}},
                "then": {
                    "properties": {
                        "invocation": {
                            "if": {"type": "object", "properties": {"tool": {"const": "pinboard_transition"}}},
                            "then": {
                                "properties": {
                                    "arguments": {
                                        "properties": {"request": {"properties": {"role": {"const": role.value}}}}
                                    }
                                }
                            },
                        }
                    }
                },
            }
        )
    correlations = list(authority_correlations)
    for kind in decision_models.ActionKind:
        semantics = decision_models.action_semantics(kind)
        semantic_constraint = _action_semantics_constraint(kind)
        payload_schema = action_models.action_payload_schema(kind)
        payload_constraint: JsonSchemaValue = (
            {"not": {"required": ["payload_schema"]}}
            if payload_schema is None
            else {"required": ["payload_schema"], "properties": {"payload_schema": {"const": payload_schema}}}
        )
        correlations.append(
            {
                "if": {
                    "properties": {
                        "action_id": {"properties": {"kind": {"const": kind.value}}},
                    }
                },
                "then": {
                    "properties": {
                        "authorization": {"enum": [role_authorities[role] for role in semantics.permitted_roles]},
                        "subject_revision": {
                            "type": ["string", "null"]
                            if semantics.lifecycle_effect == decision_models.LifecycleEffect.NO_LIFECYCLE_CHANGE
                            else "string"
                        },
                        "semantics": semantic_constraint,
                        "invocation": _action_invocation_constraint(kind),
                        "input_contract": {
                            "type": "object",
                            "properties": {
                                "action_kind": {"const": kind.value},
                                "semantics": semantic_constraint,
                            },
                            "allOf": [payload_constraint],
                        },
                    }
                },
            }
        )
    definition["allOf"] = correlations
    completion = definitions.get("CompletionActionView")
    if isinstance(completion, dict):
        kind = decision_models.ActionKind.COMPLETE
        semantics = decision_models.action_semantics(kind)
        semantic_constraint = _action_semantics_constraint(kind)
        completion["allOf"] = [
            *authority_correlations,
            {
                "properties": {
                    "action_id": {"properties": {"kind": {"const": kind.value}}},
                    "authorization": {"enum": [role_authorities[role] for role in semantics.permitted_roles]},
                    "semantics": semantic_constraint,
                    "invocation": _action_invocation_constraint(kind),
                    "input_contract": {
                        "properties": {
                            "action_kind": {"const": kind.value},
                            "semantics": semantic_constraint,
                            "payload_schema": {
                                "const": msgspec.json.schema(action_models.ReviewedCompleteInputPayload)
                            },
                        }
                    },
                }
            },
        ]
    close = definitions.get("CloseActionView")
    if isinstance(close, dict):
        close["allOf"] = correlations


def _action_invocation_constraint(kind: decision_models.ActionKind) -> JsonSchemaValue:
    tool = action_invocation_tool(kind)
    if tool is None:
        return {"type": "null"}
    receipt: dict[str, JsonSchemaValue] = {
        "properties": {"receipt": {"properties": {"action_id": {"properties": {"kind": {"const": kind.value}}}}}}
    }
    match tool:
        case "pinboard_transition":
            arguments = dict[str, JsonSchemaValue](properties={"request": receipt})
        case "pinboard_dispatch":
            arguments = dict[str, JsonSchemaValue](properties={"dispatch": receipt})
        case "pinboard_close":
            arguments = receipt
        case _ as unreachable:
            assert_never(unreachable)
    properties = dict[str, JsonSchemaValue](tool={"const": tool}, arguments=arguments)
    return {"type": "object", "properties": properties}


def _apply_transition_constraints(definitions: dict[str, JsonSchemaValue]) -> None:
    alternatives: list[JsonSchemaValue] = [
        {
            "properties": {
                "action_id": {"properties": {"kind": {"const": kind.value}}},
                "changed_surfaces": {
                    "type": "array",
                    "prefixItems": [{"const": surface} for surface in surfaces],
                    "minItems": len(surfaces),
                    "maxItems": len(surfaces),
                },
                **({"local_cleanup": False} if kind != decision_models.ActionKind.COMPLETE else {}),
            },
        }
        for kind in decision_models.ActionKind
        for surfaces in _committed_transition_surfaces(kind)
    ]
    for name in ("TransitionCommitted", "TransitionCommittedWithWarning", "TransitionCommittedStatusUnavailable"):
        for prefix in ("", "BaseAdvanced"):
            definition = definitions.get(prefix + name)
            if not isinstance(definition, dict):
                continue
            definition["oneOf"] = alternatives
            required = definition.get("required")
            if isinstance(required, list):
                required.remove("local_cleanup")
            if prefix:
                definition["allOf"] = [
                    {
                        "oneOf": [
                            {
                                "properties": {
                                    "action_id": {"properties": {"kind": {"const": source}}},
                                    "base_advance": {"properties": {"source": {"const": source}}},
                                }
                            }
                            for source in ("refresh-base", "rebind-attempt")
                        ]
                    }
                ]


def _prompt_flags(surfaces: tuple[str, ...]) -> dict[str, JsonSchemaValue]:
    flags: dict[str, JsonSchemaValue] = {}
    if "accepted-artifact-reference" not in surfaces:
        flags["ledger_changed"] = {"const": False}
    return {"properties": {"prompt_reference": {"properties": flags}}}


def _apply_prompt_flag_constraints(definitions: dict[str, JsonSchemaValue]) -> None:
    """Advertise that a published prompt's flags only report effects its result surfaces name."""
    for name in ("ReviewJobReady", "ReviewJobWithBaseContext", "LandingDifferenceCommissioned"):
        definition = definitions.get(name)
        if isinstance(definition, dict):
            definition["allOf"] = [_prompt_flags(("accepted-artifact-reference", "ledger"))]
    dispatch = definitions.get("DispatchReady")
    if isinstance(dispatch, dict):
        dispatch["oneOf"] = [
            {
                "properties": {"changed_surfaces": {"const": list[JsonSchemaValue](surfaces)}},
                "allOf": [_prompt_flags(surfaces)],
            }
            for surfaces in (("accepted-artifact-reference", "ledger"), ("ledger",))
        ]
    for name in (
        "DispatchReadyUnchanged",
        "ReviewJobReadyUnchanged",
        "ReviewJobWithBaseContextUnchanged",
        "LandingDifferenceCommissionedUnchanged",
    ):
        definition = definitions.get(name)
        if isinstance(definition, dict):
            definition["allOf"] = [_prompt_flags(())]


@cache
def _cached_union_schema_for(boundary_types: tuple[type[msgspec.Struct], ...]) -> dict[str, JsonSchemaValue]:
    preflight_types = get_args(TracePreflightRejection.__value__)
    if ExecutorBusyResult in boundary_types:
        boundary_types = (
            *boundary_types,
            *preflight_types,
            SchemaUnsupportedResult,
            StorageRecoveryUnchanged,
            StorageRecoveryUnconfirmed,
        )
    decision_definitions: dict[str, JsonSchemaValue] = {}

    def schema_hook(value_type: type) -> dict[str, JsonSchemaValue]:
        if value_type is not decision_batches.DecisionViews:
            raise TypeError(f"Unsupported MCP result type: {value_type!r}")
        # msgspec cannot generate a union of untagged structs directly.
        choices, definitions = msgspec.json.schema_components(get_args(decision_batches.DecisionView.__value__))
        decision_definitions.update(definitions)
        return {"type": "array", "items": {"oneOf": list[JsonSchemaValue](choices)}}

    components = msgspec.json.schema_components(boundary_types, schema_hook=schema_hook)
    schemas: tuple[dict[str, JsonSchemaValue], ...] = components[0]
    definitions: dict[str, JsonSchemaValue] = components[1]
    definitions.update(decision_definitions)
    _apply_action_constraints(definitions)
    _apply_transition_constraints(definitions)
    _apply_prompt_flag_constraints(definitions)
    delta_scope = definitions.get("DeltaBriefReviewScope")
    if isinstance(delta_scope, dict):
        delta_properties = delta_scope.get("properties")
        if isinstance(delta_properties, dict):
            delta_properties["payload_schema"] = {"const": delta_review_payload_schema()}
    inspection = definitions.get("NonterminalAttemptInspectionSuccess")
    if isinstance(inspection, dict):
        # A review launch accompanies exactly the review next operation.
        inspection["if"] = {
            "properties": {
                "continuation": {
                    "properties": {
                        "next_operation": {"type": "object", "properties": {"kind": {"const": "review-subagent"}}}
                    }
                }
            }
        }
        inspection["then"] = {"properties": {"review_launch": {"type": "object"}}}
        inspection["else"] = {"properties": {"review_launch": {"type": "null"}}}
    # Both preflight kinds derive their effect summary from the same auxiliary effects.
    for preflight_type in preflight_types:
        preflight = definitions.get(preflight_type.__name__)
        if isinstance(preflight, dict):
            preflight["anyOf"] = [
                {
                    "properties": {
                        "state_changed": {"const": changed},
                        "effect": {"const": effect},
                        "changed_surfaces": {"const": list[JsonSchemaValue](surfaces)},
                    }
                }
                for changed, effect, surfaces in (
                    (False, "unchanged", ()),
                    (True, "committed", ("work-root",)),
                    (None, "unconfirmed", ()),
                    (None, "unconfirmed", ("work-root",)),
                )
            ]
    return {"type": "object", "anyOf": list[JsonSchemaValue](schemas), "$defs": definitions}


def union_schema_for(boundary_types: tuple[type[msgspec.Struct], ...]) -> dict[str, JsonSchemaValue]:
    """Return one closed MCP result schema from separate correlated records."""
    return deepcopy(_cached_union_schema_for(boundary_types))


def typed_result_schema(results: TypeForm[msgspec.Struct]) -> dict[str, JsonSchemaValue]:
    """Advertise a typed tool's result union, declared as a `type` alias, followed by the shared envelopes."""
    if not isinstance(results, TypeAliasType):
        raise TypeError("A typed tool's results must be the `type` alias that names its result union.")
    value = results.__value__
    members = get_args(value) if isinstance(value, UnionType) else (value,)
    return union_schema_for((*members, ExecutorBusyResult))
