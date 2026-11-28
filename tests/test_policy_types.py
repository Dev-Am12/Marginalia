"""Tests for immutable policy types and canonical encoding."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from marginalia.policy.mandate import canonical_json
from marginalia.policy.types import (
    Decision,
    DecisionAction,
    Labeled,
    Origin,
    ParamKind,
    ParamSpec,
    Proposal,
    ToolClass,
    ToolSpec,
)


def test_canonical_json_orders_keys_and_escapes_unicode() -> None:
    assert canonical_json({"z": "é", "a": [True, None]}) == b'{"a":[true,null],"z":"\\u00e9"}'


def test_canonical_json_rejects_floats_and_non_string_keys() -> None:
    with pytest.raises(TypeError):
        canonical_json({"ratio": 0.5})
    with pytest.raises(TypeError):
        canonical_json({1: "not a string key"})


def test_models_are_frozen_and_reject_extra_fields() -> None:
    value = Labeled[str](value="10.1234/example", origin=Origin.O2, source_id="parse-1")
    assert value.value == "10.1234/example"
    with pytest.raises(ValidationError):
        Labeled[str].model_validate(
            {"value": "x", "origin": Origin.O2, "source_id": "x", "extra": "forbidden"}
        )
    with pytest.raises(ValidationError):
        value.value = "changed"


def test_tool_manifest_hash_is_deterministic_and_sensitive_to_spec() -> None:
    parameter = ParamSpec(kind=ParamKind.DOI, effect_target=True)
    first = ToolSpec(name="lookup", tool_class=ToolClass.READ, params={"doi": parameter})
    same = ToolSpec(name="lookup", tool_class=ToolClass.READ, params={"doi": parameter})
    changed = ToolSpec(name="lookup", tool_class=ToolClass.READ, params={})
    assert first.manifest_hash == same.manifest_hash
    assert first.manifest_hash != changed.manifest_hash


def test_proposal_and_decision_are_typed() -> None:
    proposal = Proposal(
        call_id="call-1",
        item_id="item-1",
        phase="default",
        tool="query_crossref",
        params={"doi": Labeled(value="10.1234/example", origin=Origin.O2, source_id="parse")},
    )
    decision = Decision(action=DecisionAction.ALLOW, rule_ids=(), reason="allowed")
    assert proposal.params["doi"].origin is Origin.O2
    assert decision.action is DecisionAction.ALLOW
