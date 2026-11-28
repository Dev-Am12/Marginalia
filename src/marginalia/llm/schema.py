"""Conservative conversion of Pydantic and JSON schemas to Groq strict schemas."""

from __future__ import annotations

from copy import deepcopy

from pydantic import BaseModel

from .types import SchemaError

# Only these structural keywords were verified by the user's probe. Other validation
# keywords are omitted here and remain enforced by Pydantic after the response is parsed.
STRICT_SCHEMA_ALLOWED_KEYWORDS = frozenset(
    {"type", "properties", "required", "additionalProperties", "items", "enum", "anyOf"}
)


def _source_schema(model_or_schema: object) -> dict[str, object]:
    if isinstance(model_or_schema, dict):
        return deepcopy(model_or_schema)
    if isinstance(model_or_schema, type) and issubclass(model_or_schema, BaseModel):
        return model_or_schema.model_json_schema()
    raise SchemaError("schema must be a Pydantic model class or JSON schema object")


def _resolve_refs(
    node: object,
    definitions: dict[str, object],
    stack: tuple[str, ...] = (),
) -> object:
    if isinstance(node, list):
        return [_resolve_refs(item, definitions, stack) for item in node]
    if not isinstance(node, dict):
        return node
    reference = node.get("$ref")
    if isinstance(reference, str):
        prefix = "#/$defs/"
        if not reference.startswith(prefix):
            raise SchemaError("only local $defs references are supported")
        name = reference[len(prefix) :].replace("~1", "/").replace("~0", "~")
        if name in stack or name not in definitions:
            raise SchemaError("schema reference is missing or recursive")
        expanded = _resolve_refs(definitions[name], definitions, (*stack, name))
        if not isinstance(expanded, dict):
            raise SchemaError("schema reference must resolve to an object")
        siblings = {
            key: _resolve_refs(value, definitions, stack)
            for key, value in node.items()
            if key != "$ref"
        }
        return {**expanded, **siblings}
    return {
        key: _resolve_refs(value, definitions, stack)
        for key, value in node.items()
        if key != "$defs"
    }


def _allows_null(node: dict[str, object]) -> bool:
    branches = node.get("anyOf")
    return isinstance(branches, list) and any(
        isinstance(branch, dict) and branch.get("type") == "null" for branch in branches
    )


def _normalize(node: object) -> dict[str, object]:
    if not isinstance(node, dict) or not node:
        raise SchemaError("unconstrained schemas, Any, and unconstrained dictionaries are refused")

    schema_type = node.get("type")
    if schema_type == "object":
        properties = node.get("properties")
        if not isinstance(properties, dict):
            raise SchemaError("unconstrained dictionaries are refused")
        original_required = node.get("required", [])
        if not isinstance(original_required, list) or not all(
            isinstance(name, str) for name in original_required
        ):
            raise SchemaError("object required must be a string list")
        normalized_properties: dict[str, object] = {}
        for name, property_schema in properties.items():
            if not isinstance(name, str):
                raise SchemaError("object property names must be strings")
            normalized = _normalize(property_schema)
            if name not in original_required and not _allows_null(normalized):
                normalized = {"anyOf": [normalized, {"type": "null"}]}
            normalized_properties[name] = normalized
        return {
            "type": "object",
            "properties": normalized_properties,
            "required": sorted(normalized_properties),
            "additionalProperties": False,
        }

    if schema_type == "array":
        if "items" not in node:
            raise SchemaError("arrays require a constrained items schema")
        normalized: dict[str, object] = {"type": "array", "items": _normalize(node["items"])}
        if "enum" in node:
            normalized["enum"] = node["enum"]
        return normalized

    if schema_type in {"string", "integer", "number", "boolean", "null"}:
        normalized = {"type": schema_type}
        enum = node.get("enum")
        if enum is not None:
            if not isinstance(enum, list) or not enum:
                raise SchemaError("enum must be a nonempty list")
            normalized["enum"] = enum
        return normalized

    branches = node.get("anyOf")
    if isinstance(branches, list) and branches:
        return {"anyOf": [_normalize(branch) for branch in branches]}

    present = sorted(key for key in node if key in STRICT_SCHEMA_ALLOWED_KEYWORDS)
    if present:
        raise SchemaError("schema shape is unsupported by the conservative provider allowlist")
    raise SchemaError("unconstrained schema is refused")


def strict_schema(model_or_schema: object) -> dict[str, object]:
    """Inline local refs and emit only verified structure; Pydantic validates responses."""
    raw = _source_schema(model_or_schema)
    definitions_value = raw.get("$defs", {})
    if not isinstance(definitions_value, dict):
        raise SchemaError("$defs must be an object")
    expanded = _resolve_refs(raw, definitions_value)
    return _normalize(expanded)
