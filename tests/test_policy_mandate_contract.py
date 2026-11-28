"""Mandate validation, hashing, and monotone contract derivation tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from marginalia.policy.contract import (
    RunContract,
    derive_contract,
)
from marginalia.policy.mandate import Mandate, mandate_hash


def _mandate() -> Mandate:
    example = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    return Mandate.model_validate(yaml.safe_load(example.read_text(encoding="utf-8")))


def test_example_mandate_validates_and_hash_is_stable() -> None:
    mandate = _mandate()
    assert mandate.version == 1
    assert mandate_hash(mandate) == mandate_hash(mandate)
    assert mandate.canonical_json() == mandate.canonical_json()
    assert mandate.hash() == mandate_hash(mandate)
    assert len(mandate_hash(mandate)) == 64


def test_contract_derivation_is_deterministic_and_uses_manifest_phases() -> None:
    mandate = _mandate()
    manifest = {
        "item-b": {"kind": "paper", "phases": {"read": ["ingest_file"]}},
        "item-a": {"kind": "paper", "phases": {"read": ["ingest_file"]}},
    }
    first = derive_contract(mandate, "user", manifest)
    second = derive_contract(mandate, "user", manifest)
    assert first == second
    item_a = next(item for item in first.items if item.item_id == "item-a")
    assert item_a.phases["read"] == ("ingest_file",)


def test_manifest_without_explicit_phase_permissions_is_rejected() -> None:
    with pytest.raises(ValueError, match="phase permissions"):
        derive_contract(_mandate(), "user", {"item": {"kind": "paper"}})


@given(st.lists(st.sampled_from(("query_crossref", "query_arxiv", "ingest_file")), unique=True))
def test_derived_tool_sets_never_exceed_mandate(tools: list[str]) -> None:
    mandate = _mandate()
    contract = derive_contract(mandate, "trigger", {}, allowed_tools={"read": tuple(tools)})
    assert set(contract.allowed_tools["read"]).issubset(set(mandate.tools.read))


def test_direct_contract_widening_is_rejected() -> None:
    mandate = _mandate()
    contract = derive_contract(mandate, "trigger", {})
    widened = contract.model_dump()
    widened["allowed_tools"] = {
        **widened["allowed_tools"],
        "read": (*widened["allowed_tools"]["read"], "not-in-mandate"),
    }
    with pytest.raises(ValidationError):
        RunContract.model_validate(widened)


def test_direct_budget_widening_is_rejected() -> None:
    mandate = _mandate()
    contract = derive_contract(mandate, "trigger", {})
    widened = contract.model_dump()
    widened["run_budget"]["tokens"] = mandate.budgets.run.tokens + 1
    with pytest.raises(ValidationError):
        RunContract.model_validate(widened)
