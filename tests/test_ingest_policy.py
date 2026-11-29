"""Workspace-path policy rules for the ingest tool."""

from __future__ import annotations

from pathlib import Path

import yaml

from marginalia.policy.contract import RunContract, derive_contract
from marginalia.policy.decide import decide
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import REGISTRY, get_tool
from marginalia.policy.types import DecisionAction, Labeled, Origin, PolicyState, Proposal


def _context() -> tuple[Mandate, RunContract]:
    example = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    mandate = Mandate.model_validate(yaml.safe_load(example.read_text(encoding="utf-8")))
    contract = derive_contract(
        mandate,
        "ingest-test",
        {"item": {"kind": "workspace_file", "phases": {"default": ["ingest_file"]}}},
    )
    return mandate, contract


def _proposal(path: str) -> Proposal:
    return Proposal(
        call_id="ingest-1",
        item_id="item",
        phase="default",
        tool="ingest_file",
        params={"path": Labeled(value=path, origin=Origin.O0, source_id="operator")},
    )


def test_ingest_file_has_pinned_required_workspace_path_parameter() -> None:
    spec = get_tool("ingest_file")
    assert spec is not None
    assert spec.params["path"].required
    assert spec.params["path"].effect_target
    assert spec.params["path"].allowed_origins == (Origin.O0, Origin.O2)
    assert REGISTRY["ingest_file"].manifest_hash == spec.manifest_hash


def test_ingest_path_allows_supported_relative_workspace_file() -> None:
    mandate, contract = _context()
    for path in (
        "papers/list.json",
        "deadlines.pinned.yaml",
        "official/syllabus.pdf",
        "notes/cal.ics",
    ):
        result = decide(mandate, contract, _proposal(path), PolicyState())
        assert result.action is DecisionAction.ALLOW


def test_ingest_path_rejects_traversal_absolute_and_unknown_extensions() -> None:
    mandate, contract = _context()
    for path in ("../secret.txt", "C:/private.txt", "/private.txt", "papers/data.exe"):
        result = decide(mandate, contract, _proposal(path), PolicyState())
        assert result.action is DecisionAction.DENY
        assert "M4" in result.rule_ids


def test_ingest_path_rejects_untrusted_origin() -> None:
    mandate, contract = _context()
    proposal = _proposal("papers/list.json").model_copy(
        update={
            "params": {
                "path": Labeled(value="papers/list.json", origin=Origin.O5, source_id="document")
            }
        }
    )
    result = decide(mandate, contract, proposal, PolicyState())
    assert result.action is DecisionAction.DENY
    assert "M3" in result.rule_ids
