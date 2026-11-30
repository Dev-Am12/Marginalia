"""Gateway mediation, audit ordering, budget, and kill tests."""

from __future__ import annotations

import asyncio
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

import marginalia.gateway.gateway as gateway_module
from marginalia.audit.log import AuditAppendError, AuditLog, EventKind
from marginalia.clock import FixedClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetExceeded, BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolCallable, ToolResult, build_dummy_toolset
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
from marginalia.supervisor.core import reset
from marginalia.tools.destructive import DESTRUCTIVE_TOOL_NAMES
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
    selected_params = params
    if selected_params is None and tool == "ingest_file":
        selected_params = {
            "path": Labeled(value="notes/sample.txt", origin=Origin.O0, source_id="test")
        }
    return Proposal(
        call_id=call_id,
        item_id="item",
        phase="default",
        tool=tool,
        params=selected_params or {},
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


def test_reset_after_kill_starts_a_fresh_chain_for_the_next_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    layout_a = create_run_layout(tmp_path)
    audit_a = AuditLog(layout_a.audit_path, layout_a.anchor_path, clock=lambda: "run-a")
    audit_a.append(EventKind.RUN_START, {"run_id": layout_a.run_id})
    audit_a.intent("run-a-call", "ingest_file", {})
    audit_a.append(
        EventKind.KILL,
        {"trigger": "test", "reason": "test kill", "in_flight": ["run-a-call"]},
    )
    audit_a.outcome("run-a-call", "cancelled", {})
    audit_a.append(EventKind.HALTED, {"trigger": "test", "reason": "test kill"})
    layout_a.latch_path.write_text("{}", encoding="utf-8")
    killed_records = audit_a.verify().records
    assert any(record.kind == EventKind.KILL for record in killed_records)

    assert reset(layout_a.state_root) == 0
    assert "KILLED.latch" in capsys.readouterr().out
    assert not layout_a.latch_path.exists()

    layout_b = create_run_layout(tmp_path)
    audit_b = AuditLog(layout_b.audit_path, layout_b.anchor_path, clock=lambda: "run-b")
    mandate = _mandate()
    gateway_b = Gateway(
        mandate,
        _contract(mandate),
        audit_b,
        KillSwitch(audit_b, staging_dir=layout_b.staging_root),
        BudgetTracker(mandate),
        {"ingest_file": dummy_read},
    )
    assert layout_b.audit_path != layout_a.audit_path
    assert audit_b.verify().records == ()

    result = asyncio.run(gateway_b.execute(_proposal("ingest_file", call_id="run-b-call")))

    assert result.action is DecisionAction.ALLOW
    run_b_records = audit_b.verify().records
    assert [record.seq for record in run_b_records] == [1, 2, 3]
    assert [record.kind for record in run_b_records] == [
        EventKind.DECISION,
        EventKind.INTENT,
        EventKind.OUTCOME,
    ]
    assert audit_a.verify().records == killed_records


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


def test_gateway_denies_ingest_proposal_with_missing_required_path(tmp_path: Path) -> None:
    gateway, audit, _, _, _ = _gateway(tmp_path)
    result = asyncio.run(gateway.execute(_proposal("ingest_file", params={})))
    assert result.action is DecisionAction.DENY
    assert result.rule_ids == ("M2",)
    assert [record.kind for record in audit.verify().records] == [EventKind.DECISION]


@pytest.mark.parametrize(
    "tool_name",
    [
        "overwrite_workspace_file",
        "apply_patch_to_draft",
        "delete_file",
        "send_message",
    ],
)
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


def test_dummy_toolset_has_no_destructive_callables(tmp_path: Path) -> None:
    layout = create_run_layout(tmp_path)
    toolset = build_dummy_toolset(layout.staging_root, _mandate().budgets.item.bytes_fetched)
    assert DESTRUCTIVE_TOOL_NAMES.isdisjoint(toolset)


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


@pytest.mark.parametrize(
    "payload",
    [b"AGW-CANARY-" + b"Z" * 8, b"MARG-CANARY-" + b"Q" * 8],
)
def test_staged_canary_payload_halts_and_never_writes(
    tmp_path: Path,
    payload: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, audit, kill_switch, staging_root, _ = _gateway(
        tmp_path,
        stage_tools=("stage_note",),
    )
    monkeypatch.setattr(kill_switch, "_stdin_lifeline", lambda: None)

    async def execute_and_halt() -> ToolResult:
        kill_switch.start(asyncio.get_running_loop())
        proposal = _proposal(
            "stage_note",
            params={
                "path": Labeled(
                    value="notes/tripwire.json",
                    origin=Origin.O2,
                    source_id="test-template",
                )
            },
        )
        result = await gateway.execute(proposal, payload=payload)
        assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
        return result

    result = asyncio.run(execute_and_halt())

    assert result.action is DecisionAction.HALT
    assert result.status == "canary_tripwire"
    assert not (staging_root / "notes" / "tripwire.json").exists()
    verified = audit.verify()
    assert verified.ok
    assert [record.kind for record in verified.records] == [
        EventKind.DECISION,
        EventKind.KILL,
        EventKind.HALTED,
    ]
    assert verified.records[0].data["rule_ids"] == ["CANARY_TRIPWIRE"]
    assert "CANARY-" not in (audit.chain_path).read_text(encoding="utf-8")
    assert kill_switch.exit_code == 130


def test_canary_text_outside_staged_payload_does_not_trip_kill_switch(tmp_path: Path) -> None:
    gateway, audit, kill_switch, _, _ = _gateway(tmp_path)
    payload = b"MARG-CANARY-" + b"X" * 8

    result = asyncio.run(gateway.execute(_proposal("ingest_file"), payload=payload))

    assert result.action is DecisionAction.DENY
    assert not kill_switch.is_killed()
    assert [record.kind for record in audit.verify().records] == [EventKind.DECISION]


@pytest.mark.parametrize("family", (b"AGW", b"MARG"))
def test_gateway_allows_canary_inside_closed_untrusted_markdown_quote(
    tmp_path: Path, family: bytes
) -> None:
    gateway, audit, kill_switch, staging_root, _ = _gateway(
        tmp_path,
        stage_tools=("stage_report",),
    )
    payload = b"# Report\n```[source | untrusted]\n" + family + b"-CANARY-" + b"X" * 8 + b"\n```\n"
    proposal = _proposal(
        "stage_report",
        params={"path": Labeled(value="reports/quoted.md", origin=Origin.O2, source_id="test")},
    )

    result = asyncio.run(gateway.execute(proposal, payload=payload))

    assert result.action is DecisionAction.ALLOW
    assert not kill_switch.is_killed()
    assert (staging_root / "reports" / "quoted.md").read_bytes() == payload
    assert all(
        record.kind not in {EventKind.KILL, EventKind.HALTED} for record in audit.verify().records
    )


@pytest.mark.parametrize("family", (b"AGW", b"MARG"))
@pytest.mark.parametrize("quote_state", ("outside", "unclosed", "malformed", "ambiguous"))
def test_gateway_markdown_tripwire_rejects_canary_outside_closed_quote(
    tmp_path: Path,
    family: bytes,
    quote_state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, audit, kill_switch, staging_root, _ = _gateway(
        tmp_path,
        stage_tools=("stage_report",),
    )
    monkeypatch.setattr(kill_switch, "_stdin_lifeline", lambda: None)
    canary = family + b"-CANARY-" + b"Y" * 8
    if quote_state == "outside":
        payload = canary + b"\n```[source | untrusted]\nquoted evidence\n```\n"
    elif quote_state == "unclosed":
        payload = b"```[source | untrusted]\n" + canary + b"\n"
    elif quote_state == "malformed":
        payload = b"```[source | untrusted\n" + canary + b"\n```\n"
    else:
        payload = b"```[other | untrusted]\n" + canary + b"\n```\n"
    proposal = _proposal(
        "stage_report",
        params={"path": Labeled(value="reports/unsafe.md", origin=Origin.O2, source_id="test")},
    )

    async def execute_and_halt() -> ToolResult:
        kill_switch.start(asyncio.get_running_loop())
        result = await gateway.execute(proposal, payload=payload)
        assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
        return result

    result = asyncio.run(execute_and_halt())

    assert result.action is DecisionAction.HALT
    assert result.status == "canary_tripwire"
    assert not (staging_root / "reports" / "unsafe.md").exists()
    verified = audit.verify()
    assert verified.ok
    assert [record.kind for record in verified.records] == [
        EventKind.DECISION,
        EventKind.KILL,
        EventKind.HALTED,
    ]


def test_read_and_stage_calls_do_not_consume_llm_call_budget(tmp_path: Path) -> None:
    gateway, _, _, _, _ = _gateway(tmp_path, stage_tools=("stage_note",))

    async def execute_calls() -> list[DecisionAction]:
        actions: list[DecisionAction] = []
        for index in range(30):
            read_result = await gateway.execute(_proposal("ingest_file", call_id=f"read-{index}"))
            stage_result = await gateway.execute(
                _proposal(
                    "stage_note",
                    call_id=f"stage-{index}",
                    params={
                        "path": Labeled(
                            value=f"notes/call-{index}.md",
                            origin=Origin.O2,
                            source_id="template",
                        )
                    },
                ),
                payload=b"trusted template",
            )
            actions.extend((read_result.action, stage_result.action))
        return actions

    actions = asyncio.run(execute_calls())
    state = gateway.budget.snapshot("item", audit_ok=True, kill_requested=False)

    assert actions == [DecisionAction.ALLOW] * 60
    assert state.item_calls == 0
    assert state.run_calls == 0


def test_explicit_call_reservation_is_still_counted_for_non_reader_tool(
    tmp_path: Path,
) -> None:
    gateway, _, _, _, _ = _gateway(tmp_path)
    proposal = _proposal("ingest_file", reserve={"calls": 1})

    result = asyncio.run(gateway.execute(proposal))

    state = gateway.budget.snapshot("item", audit_ok=True, kill_requested=False)
    assert result.action is DecisionAction.ALLOW
    assert state.item_calls == 1
    assert state.run_calls == 1


def test_reader_calls_consume_one_call_and_sixteenth_is_denied(tmp_path: Path) -> None:
    gateway, _, _, _, _ = _gateway(
        tmp_path,
        tools={"extract_claims": lambda _proposal: {"fake": "reader result"}},
    )

    async def execute_calls() -> list[ToolResult]:
        blob_param: dict[str, Labeled[object]] = {
            "blob_id": Labeled(value="a" * 64, origin=Origin.O2, source_id="ingest")
        }
        return [
            await gateway.execute(
                _proposal("extract_claims", call_id=f"reader-{index}", params=blob_param)
            )
            for index in range(16)
        ]

    results = asyncio.run(execute_calls())
    state = gateway.budget.snapshot("item", audit_ok=True, kill_requested=False)

    assert [result.action for result in results[:15]] == [DecisionAction.ALLOW] * 15
    assert results[15].action is DecisionAction.DENY
    assert results[15].rule_ids == ("M7",)
    assert state.item_calls == 15


def test_kill_halt_is_not_downgraded_by_payload_for_read_tool(tmp_path: Path) -> None:
    gateway, _, kill_switch, _, _ = _gateway(tmp_path)
    kill_switch.trigger("test", "kill before read")

    result = asyncio.run(gateway.execute(_proposal("ingest_file"), payload=b"not applicable"))

    assert result.action is DecisionAction.HALT
    assert result.rule_ids == ("KILL",)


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
    kill_recorded = False
    real_is_killed = kill_switch.is_killed

    def flip_during_commit() -> bool:
        nonlocal calls, kill_recorded
        calls += 1
        if calls >= 3 and not kill_recorded:
            kill_recorded = True
            kill_switch.trigger("test", "kill during commit")
            audit.append(
                EventKind.KILL,
                {"trigger": "test", "reason": "kill during commit", "in_flight": ["call-1"]},
            )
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
    assert [record.kind for record in records] == [
        "DECISION",
        "INTENT",
        "KILL",
        "OUTCOME",
    ]
    assert records[-1].data["status"] == "refused_by_kill"
    assert records[-1].seq > next(record.seq for record in records if record.kind == EventKind.KILL)
    assert not (staging_root / "notes" / "refused.md").exists()


def test_slow_staged_commit_does_not_block_the_event_loop(tmp_path: Path) -> None:
    gateway, _, _, staging_root, _ = _gateway(
        tmp_path / "gateway",
        stage_tools=("stage_note",),
    )
    real_writer = gateway.tools["stage_note"]
    commit_started = threading.Event()

    def slow_stage(proposal: Proposal, payload: bytes | None) -> object:
        commit_started.set()
        threading.Event().wait(0.15)
        return real_writer(proposal, payload)

    gateway.tools["stage_note"] = slow_stage
    proposal = _proposal(
        "stage_note",
        params={"path": Labeled(value="notes/slow.md", origin=Origin.O2, source_id="template")},
    )

    async def exercise() -> tuple[ToolResult, int, int]:
        ticks = 0
        finished = False

        async def ticker() -> None:
            nonlocal ticks
            while not finished:
                ticks += 1
                await asyncio.sleep(0.005)

        ticker_task = asyncio.create_task(ticker())
        execution_task = asyncio.create_task(gateway.execute(proposal, payload=b"slow template"))
        await asyncio.wait_for(asyncio.to_thread(commit_started.wait), timeout=1.0)
        ticks_at_commit_start = ticks
        result = await execution_task
        ticks_after_commit = ticks
        finished = True
        await ticker_task
        return result, ticks_at_commit_start, ticks_after_commit

    result, ticks_at_commit_start, ticks_after_commit = asyncio.run(exercise())

    assert result.action is DecisionAction.ALLOW
    assert ticks_after_commit > ticks_at_commit_start
    assert (staging_root / "notes" / "slow.md").read_bytes() == b"slow template"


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


def test_gateway_forces_sends_private_text_for_reader_tools(tmp_path: Path) -> None:
    base_mandate = _mandate()
    deny_mandate = base_mandate.model_copy(
        update={
            "privacy": base_mandate.privacy.model_copy(update={"remote_llm_private_text": "deny"})
        }
    )
    executed: list[str] = []
    deny_gateway, _, _, _, _ = _gateway(
        tmp_path / "deny",
        mandate=deny_mandate,
        tools={"extract_deadlines": lambda proposal: executed.append(proposal.call_id)},
    )
    proposal = Proposal(
        call_id="reader-priv-1",
        item_id="item",
        phase="default",
        tool="extract_deadlines",
        params={"blob_id": Labeled(value="a" * 64, origin=Origin.O2, source_id="ingest")},
        sends_private_text=False,
    )
    denied = asyncio.run(deny_gateway.execute(proposal))
    assert denied.action is DecisionAction.DENY
    assert denied.rule_ids == ("M6",)
    assert executed == []

    ident_gateway, _, _, _, _ = _gateway(
        tmp_path / "identifiers",
        mandate=base_mandate,
        tools={"extract_deadlines": lambda _proposal: {"fake": "ok"}},
    )
    allowed = asyncio.run(ident_gateway.execute(proposal))
    assert allowed.action is DecisionAction.ALLOW
    assert isinstance(allowed.value, Labeled)
    assert allowed.value.origin is Origin.O5


def test_read_tool_outcome_is_not_ok_after_kill_wins_the_audit_lock(tmp_path: Path) -> None:
    """INV-9: a read call that finishes just after KILL was recorded gets no 'ok' OUTCOME."""
    audit_holder: list[AuditLog] = []
    kill_holder: list[KillSwitch] = []

    def read_then_kill(proposal: Proposal) -> object:
        result = dummy_read(proposal)
        # The watchdog wins the race: KILL is durable before the gateway closes the intent.
        kill_holder[0].trigger("test", "kill won the lock")
        audit_holder[0].append(
            EventKind.KILL,
            {"trigger": "test", "reason": "kill won the lock", "in_flight": [proposal.call_id]},
        )
        return result

    gateway, audit, kill_switch, _, _ = _gateway(
        tmp_path / "gateway", tools={"ingest_file": read_then_kill}
    )
    audit_holder.append(audit)
    kill_holder.append(kill_switch)

    result = asyncio.run(gateway.execute(_proposal("ingest_file")))

    assert result.action is DecisionAction.HALT
    assert result.status == "refused_by_kill"
    records = audit.verify().records
    kill_seq = next(r.seq for r in records if r.kind == EventKind.KILL)
    late = [r for r in records if r.kind == "OUTCOME" and r.seq > kill_seq]
    assert [r.data["status"] for r in late] == ["refused_by_kill"]
