"""Strict-schema conversion tests use local Pydantic models only."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field

from marginalia.llm.schema import STRICT_SCHEMA_ALLOWED_KEYWORDS, strict_schema
from marginalia.llm.types import SchemaError


class ChildAnswer(BaseModel):
    kind: Literal["claim", "citation"]
    note: str | None = None
    constrained: str = Field(min_length=3, pattern="^[a-z]+$")


class NestedAnswer(BaseModel):
    children: list[ChildAnswer]


def _mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


def _assert_no_refs_or_titles(value: object) -> None:
    if isinstance(value, dict):
        assert "$ref" not in value
        assert "$defs" not in value
        assert "title" not in value
        assert "default" not in value
        for child in value.values():
            _assert_no_refs_or_titles(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_refs_or_titles(child)


def test_nested_enum_array_optional_and_validation_keyword_stripping() -> None:
    schema = strict_schema(NestedAnswer)

    assert schema["type"] == "object"
    assert schema["required"] == ["children"]
    assert schema["additionalProperties"] is False
    child = _mapping(_mapping(_mapping(schema["properties"])["children"])["items"])
    child_properties = _mapping(child["properties"])
    assert child["required"] == ["constrained", "kind", "note"]
    assert child["additionalProperties"] is False
    assert _mapping(child_properties["kind"])["enum"] == ["claim", "citation"]
    assert _mapping(child_properties["note"])["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]
    assert set(STRICT_SCHEMA_ALLOWED_KEYWORDS) == {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "anyOf",
    }
    normalized = str(schema)
    assert "minLength" not in normalized
    assert "pattern" not in normalized
    _assert_no_refs_or_titles(schema)


def test_optional_raw_schema_is_nullable_and_all_properties_required() -> None:
    schema = strict_schema(
        {
            "type": "object",
            "properties": {"label": {"type": "string", "description": "stripped"}},
            "required": [],
            "additionalProperties": True,
        }
    )

    assert schema == {
        "type": "object",
        "properties": {"label": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "required": ["label"],
        "additionalProperties": False,
    }


def test_unconstrained_any_and_dictionary_schemas_fail_closed() -> None:
    class AnyAnswer(BaseModel):
        result: Any

    class DictionaryAnswer(BaseModel):
        result: dict[str, Any]

    with pytest.raises(SchemaError):
        strict_schema(AnyAnswer)
    with pytest.raises(SchemaError):
        strict_schema(DictionaryAnswer)
    with pytest.raises(SchemaError):
        strict_schema({"type": "object"})


def test_external_and_recursive_refs_are_rejected() -> None:
    with pytest.raises(SchemaError, match="local"):
        strict_schema({"$ref": "https://example.test/schema"})
    with pytest.raises(SchemaError, match="recursive"):
        strict_schema(
            {
                "$defs": {"Loop": {"$ref": "#/$defs/Loop"}},
                "$ref": "#/$defs/Loop",
            }
        )
