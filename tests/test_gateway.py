"""Gateway mediation, audit ordering, budget, and kill tests."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

import marginalia.gateway.gateway as gateway_module
from marginalia.audit.log import AuditAppendError, AuditLog, EventKind
from marginalia.clock import FixedClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetExceeded, BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolCallable
from marginalia.gateway.mandate_io import effective_mandate, load_mandate
from marginalia.gateway.runlayout import create_run_layout
from marginalia.policy.contract import RunContract, derive_contract
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import REGISTRY
from marginalia.policy.types import (
    Decision,
    DecisionAction,
    Labeled,
    Origin,
    Proposal,
)
from marginalia.tools.dummy import dummy_read
from marginalia.tools.staging import StageWriter


def _mandate() -> Mandate:
    path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    return Mandate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _contract(mandate: Mandate, tools: list[str] | None = None) -> RunContract:
    return derive_contract(
        mandate,
        "test-trigger",
        {"item": {"kind": "file", "phases": {"default": tools or list(REGISTRY)}}},
    )


def _proposal(
    tool: str,
    *,
    call_id: str = "call-1",
    params: dict[str, Labeled[object]] | None = None,
    reserve: dict[str, int] | None = None,
) -> Proposal:
    return Proposal(
        call_id=call_id,
        item_id="item",
        phase="default",
        tool=tool,
        params=params or {},
        reserve=reserve or {},
    )


def _gateway(
    tmp_path: Path,
    *,
    mandate: Mandate | None = None,
    tools: dict[str, ToolCallable] | None = None,
    contract_tools: list[str] | None = None,
    stage_tools: tuple[str, ...] = (),
) -> tuple[Gateway, AuditLog, KillSwitch, Path, Mandate]:
    selected = mandate or _mandate()
    layout = create_run_layout(tmp_path)
    audit = AuditLog(layout.audit_path, layout.anchor_path, clock=lambda: "test-ts")
    kill_switch = KillSwitch(audit, staging_dir=layout.staging_root)
    budget = BudgetTracker(selected)
    stage_writer = StageWriter(layout.staging_root, selected.budgets.item.bytes_fetched)
    tool_map: dict[str, ToolCallable] = {
        "ingest_file": dummy_read,
        **{name: stage_writer for name in stage_tools},
    }
    tool_map.update(tools or {})
    contract = _contract(selected, contract_tools)
    return (
        Gateway(selected, contract, audit, kill_switch, budget, tool_map),
        audit,
        kill_switch,
        layout.staging_root,
        selected,
    )


def test_run_layout_is_per_run_and_keeps_global_kill_files_under_state(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 8, 5, 12, 30, tzinfo=UTC))
    first = create_run_layout(tmp_path, clock)
    second = create_run_layout(tmp_path)
    assert first.run_id != second.run_id
    assert re.fullmatch(r"20260805T123000Z-[0-9a-f]{8}", first.run_id)
    assert first.audit_path == tmp_path / "state" / "runs" / first.run_id / "audit.jsonl"
    assert first.anchor_path == first.run_state / "anchor.json"
    assert first.blobs_dir.is_dir()
    assert first.latch_path == tmp_path / "state" / "KILLED.latch"
    assert first.stop_path == tmp_path / "state" / "STOP"
    assert first.heartbeat_path == tmp_path / "state" / "heartbeat.json"
    assert first.ledger_path == tmp_path / "state" / "ledger.json"
    assert first.stage_dir("notes").is_dir()
    with pytest.raises(ValueError):
        first.stage_dir("unknown")


def test_mandate_load_and_effective_endpoint_are_explicitly_injected(tmp_path: Path) -> None:
    mandate_path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    mandate, original_hash = load_mandate(mandate_path)
    effective, effective_hash = effective_mandate(
        mandate,
        {"LLM_BASE_URL": "https://llm.example.test/v1"},
    )
    assert "llm.example.test" in effective.llm.endpoints
    assert effective_hash != original_hash
    assert effective_mandate(mandate, {}) == (mandate, original_hash)
    with pytest.raises(ValueError, match="HTTPS"):
        effective_mandate(mandate, {"LLM_BASE_URL": "http://llm.example.test/v1"})
    insecure = mandate.model_copy(
        update={"llm": mandate.llm.model_copy(update={"allow_insecure_loopback": True})}
    )
    allowed, _ = effective_mandate(insecure, {"LLM_BASE_URL": "http://127.0.0.1:11434/v1"})
    assert "127.0.0.1" in allowed.llm.endpoints
    with pytest.raises(ValueError):
        effective_mandate(mandate, {"LLM_BASE_URL": "https://user:pass@llm.example.test"})


def test_gateway_dummy_call_has_decision_intent_outcome_and_does_not_log_value(
    tmp_path: Path,
) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path)
    result = asyncio.run(gateway.execute(_proposal("ingest_file")))
    assert result.action is DecisionAction.ALLOW
    assert result.status == "ok"
    records = audit.verify().records
    assert [record.kind for record in records] == ["DECISION", "INTENT", "OUTCOME"]
    assert records[1].data["call_id"] == "call-1"
    assert "fake scholarly metadata" not in str([record.data for record in records])


@pytest.mark.parametrize("tool_name", ["delete_file", "send_message"])
def test_gateway_defense_in_depth_refuses_destructive_even_if_decide_allows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway_module,
        "policy_decide",
        lambda *_args: Decision(action=DecisionAction.ALLOW, rule_ids=(), reason="allowed"),
    )
    result = asyncio.run(gateway.execute(_proposal(tool_name)))
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("INV1_GATEWAY",)
    assert [record.kind for record in audit.verify().records] == ["DECISION"]


def test_gateway_defense_in_depth_refuses_unknown_even_if_decide_allows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway_module,
        "policy_decide",
        lambda *_args: Decision(action=DecisionAction.ALLOW, rule_ids=(), reason="allowed"),
    )
    result = asyncio.run(gateway.execute(_proposal("unknown_tool")))
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("INV1_GATEWAY",)
    assert [record.kind for record in audit.verify().records] == ["DECISION"]


def test_oversize_payload_is_denied_by_m7_before_any_write(tmp_path: Path) -> None:
    mandate = _mandate()
    small_budgets = mandate.budgets.model_copy(
        update={"item": mandate.budgets.item.model_copy(update={"bytes_fetched": 4})}
    )
    small_mandate = mandate.model_copy(update={"budgets": small_budgets})
    gateway, audit, _, staging_root, _ = _gateway(
        tmp_path / "gateway",
        mandate=small_mandate,
        stage_tools=("stage_note",),
    )
    proposal = _proposal(
        "stage_note",
        params={"path": Labeled(value="notes/too-large.md", origin=Origin.O2, source_id="forged")},
    )
    result = asyncio.run(gateway.execute(proposal, payload=b"12345"))
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("M7",)
    assert not (staging_root / "notes" / "too-large.md").exists()
    assert not any(record.kind == EventKind.INTENT for record in audit.verify().records)


def test_stage_write_without_trusted_payload_is_denied_before_intent(tmp_path: Path) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path, stage_tools=("stage_note",))
    proposal = _proposal(
        "stage_note",
        params={"path": Labeled(value="notes/empty.md", origin=Origin.O2, source_id="source")},
    )
    result = asyncio.run(gateway.execute(proposal))
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("M2",)
    assert [record.kind for record in audit.verify().records] == ["DECISION"]


def test_decision_audit_failure_denies_without_intent_or_tool_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path)
    invoked: list[str] = []
    gateway.tools["ingest_file"] = lambda proposal: invoked.append(proposal.call_id)

    async def fail_append(*_args: object, **_kwargs: object) -> None:
        raise AuditAppendError("synthetic audit failure")

    monkeypatch.setattr(audit, "append_async", fail_append)
    result = asyncio.run(gateway.execute(_proposal("ingest_file")))
    assert result.action is DecisionAction.HALT
    assert result.status == "audit_failed"
    assert invoked == []


def test_commit_guard_kill_refusal_closes_intent_and_returns_halt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, audit, kill_switch, staging_root, _ = _gateway(
        tmp_path / "gateway",
        stage_tools=("stage_note",),
    )
    calls = 0
    real_is_killed = kill_switch.is_killed

    def flip_during_commit() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 3 or real_is_killed()

    monkeypatch.setattr(kill_switch, "is_killed", flip_during_commit)
    proposal = _proposal(
        "stage_note",
        params={"path": Labeled(value="notes/refused.md", origin=Origin.O2, source_id="source")},
    )
    result = asyncio.run(gateway.execute(proposal, payload=b"safe template"))
    assert result.action is DecisionAction.HALT
    assert result.status == "refused_by_kill"
    records = audit.verify().records
    assert [record.kind for record in records] == ["DECISION", "INTENT", "OUTCOME"]
    assert records[-1].data["status"] == "refused_by_kill"
    assert not (staging_root / "notes" / "refused.md").exists()


def test_gateway_reissues_parameter_origins_from_registry_not_source_labels(tmp_path: Path) -> None:
    gateway, _, _, _, _ = _gateway(tmp_path)
    proposal = _proposal(
        "stage_note",
        params={
            "path": Labeled(value="notes/file.md", origin=Origin.O5, source_id="document-text")
        },
    )
    relabeled = gateway._gateway_labels(proposal)
    assert relabeled.params["path"].origin is Origin.O5
    assert relabeled.params["path"].source_id == "gateway:stage_note:path"


def test_budget_tracker_releases_reservation_for_baseexception_and_commits_use() -> None:
    class Abort(BaseException):
        """Synthetic cancellation used to prove finally-style release."""

    tracker = BudgetTracker(_mandate())
    with pytest.raises(Abort):
        with tracker.reserve("item", {"calls": 1, "tokens": 7}):
            raise Abort
    with tracker.reserve("item", {"calls": 1, "tokens": 7}) as lease:
        lease.commit()
    state = tracker.snapshot("item", audit_ok=True, kill_requested=False)
    assert state.item_calls == 1
    assert state.item_tokens == 7
    with pytest.raises(BudgetExceeded):
        tracker.reserve("item", {"tokens": _mandate().budgets.item.tokens})
