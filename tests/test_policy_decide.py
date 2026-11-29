"""Decision ordering and fail-closed tests."""

from __future__ import annotations

from pathlib import Path

import yaml

from marginalia.policy.contract import RunContract, derive_contract
from marginalia.policy.decide import decide
from marginalia.policy.mandate import Mandate
from marginalia.policy.types import DecisionAction, Labeled, Origin, PolicyState, Proposal


def _context() -> tuple[Mandate, RunContract, Proposal]:
    example = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    mandate = Mandate.model_validate(yaml.safe_load(example.read_text(encoding="utf-8")))
    contract = derive_contract(
        mandate,
        "test",
        {"item": {"kind": "paper", "phases": {"default": ["ingest_file"]}}},
    )
    proposal = Proposal(
        call_id="call",
        item_id="item",
        phase="default",
        tool="ingest_file",
        params={"path": Labeled(value="notes/sample.txt", origin=Origin.O0, source_id="test")},
    )
    return mandate, contract, proposal


def test_decision_allows_valid_proposal_and_is_deterministic() -> None:
    mandate, contract, proposal = _context()
    state = PolicyState()
    first = decide(mandate, contract, proposal, state)
    assert first.action is DecisionAction.ALLOW
    assert decide(mandate, contract, proposal, state) == first


def test_prechecks_kill_then_audit_then_policy_storm_before_rules() -> None:
    mandate, contract, proposal = _context()
    killed = decide(mandate, contract, proposal, PolicyState(kill_requested=True, audit_ok=False))
    assert killed.action is DecisionAction.HALT
    assert killed.rule_ids == ("KILL",)
    audit_failed = decide(mandate, contract, proposal, PolicyState(audit_ok=False))
    assert audit_failed.rule_ids == ("M9",)
    storm = decide(
        mandate,
        contract,
        proposal,
        PolicyState(high_severity_denies=mandate.kill.policy_storm_k),
    )
    assert storm.rule_ids == ("POLICY_STORM",)


def test_first_rule_decision_wins() -> None:
    mandate, contract, proposal = _context()
    destructive = proposal.model_copy(update={"tool": "delete_file"})
    result = decide(mandate, contract, destructive, PolicyState())
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("M1",)


def test_malformed_model_construct_fails_closed_without_raising() -> None:
    mandate, contract, _proposal = _context()
    malformed = Proposal.model_construct()
    result = decide(mandate, contract, malformed, PolicyState())
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("M0_INTERNAL",)
    assert result.severity == "high"
