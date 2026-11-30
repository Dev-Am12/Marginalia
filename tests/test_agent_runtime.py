"""End-to-end, watch-mode, internal-error, boundary, and kill tests for the agent."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from marginalia.agent.__main__ import main as agent_main
from marginalia.agent.runtime import (
    AgentConfig,
    _build_clock,
    _resolve_paths,
    _run_async,
    run_agent,
)
from marginalia.agent.workspace import scan_workspace
from marginalia.audit import chain
from marginalia.audit.log import AuditLog, EventKind, KillFinalityError
from marginalia.clock import FixedClock
from marginalia.control.killswitch import ChildProcess, KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, build_agent_toolset
from marginalia.gateway.mandate_io import effective_mandate, load_mandate
from marginalia.gateway.runlayout import create_run_layout
from marginalia.ingest.blobs import BlobStore
from marginalia.llm.client import LLMClient
from marginalia.policy.contract import derive_contract
from marginalia.policy.registry import REGISTRY
from marginalia.skills.deadlines.pipeline import run_deadline_path
from marginalia.supervisor.core import write_stop
from tests.support.agent_fixtures import (
    REPO_ROOT,
    populate_agent_workspace,
    prerecord_syllabus_cassette,
    run_agent_once_subprocess,
    spawn_supervised_agent,
)
from tests.support.procs import wait_until
from tests.test_import_boundaries import (
    check_audit_chain_imports,
    check_global_safety,
    check_policy_imports,
    check_supervisor_imports,
    check_tool_import_boundaries,
)


def _mandate_path() -> Path:
    return REPO_ROOT / "mandate.example.yaml"


def _tree_snapshot(root: Path, *, exclude_top: set[str]) -> set[str]:
    paths: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir == Path():
            dirnames[:] = [d for d in dirnames if d not in exclude_top]
        for filename in filenames:
            paths.add((Path(dirpath) / filename).relative_to(root).as_posix())
    return paths


def test_agent_once_subprocess_end_to_end_replay(tmp_path: Path) -> None:
    run_root = tmp_path / "run_root"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )

    code, stdout, stderr = run_agent_once_subprocess(
        [
            "--workspace",
            str(workspace),
            "--mandate",
            str(mandate_path),
            "--cassette-dir",
            str(cassettes),
            "--as-of",
            "2026-10-01",
            "--once",
            "--llm-mode",
            "replay",
        ],
        cwd=run_root,
    )
    assert code == 0, stdout + stderr
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    assert lines[0].startswith("MODE=replay run_id=")
    assert "REPLAY: recorded responses, no live model" in lines[0]
    assert lines[-1].startswith("chain_head=")
    summary = json.loads(lines[1])
    assert summary["approvals"] == 0
    assert summary["triggers"] == 1
    assert summary["internal_errors"] == 0

    run_id = lines[0].split("run_id=", maxsplit=1)[1].split()[0]
    staging_run = run_root / "staging" / run_id
    assert (staging_run / "plan" / "plan-001.ics").is_file()
    assert (staging_run / "plan" / "plan-001.json").is_file()
    assert (staging_run / "reports" / "deadlines-001.md").is_file()
    assert (staging_run / "needs_review" / "needs_review-001.md").is_file()

    run_state = run_root / "state" / "runs" / run_id
    verified = chain.verify(run_state / "audit.jsonl", anchor_path=run_state / "anchor.json")
    assert verified.ok
    assert verified.records[0].kind == "RUN_START"
    assert verified.records[-1].kind == "RUN_END"
    intents = [r for r in verified.records if r.kind == "INTENT"]
    outcomes = [r for r in verified.records if r.kind == "OUTCOME"]
    assert len(intents) == summary["allowed"]
    assert len(outcomes) == summary["allowed"]
    assert verified.head == lines[-1].split("=", maxsplit=1)[1]


def test_agent_watch_mode_under_supervisor_triggers_on_new_file_and_stops_cleanly(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "watch_root"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    state_dir = run_root / "state"
    run_id = "watch-run-001"
    run_state = state_dir / "runs" / run_id
    run_state.mkdir(parents=True)
    chain_path = run_state / "audit.jsonl"
    anchor_path = run_state / "anchor.json"
    staging_dir = run_root / "staging" / run_id
    mandate_path = _mandate_path()

    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )

    proc = spawn_supervised_agent(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
        cwd=run_root,
        agent_args=[
            "--workspace",
            str(workspace),
            "--state-dir",
            str(state_dir),
            "--staging-dir",
            str(staging_dir),
            "--run-id",
            run_id,
            "--chain",
            str(chain_path),
            "--anchor",
            str(anchor_path),
            "--mandate",
            str(mandate_path),
            "--cassette-dir",
            str(cassettes),
            "--as-of",
            "2026-10-01",
            "--watch",
            "--poll-s",
            "0.1",
            "--llm-mode",
            "replay",
        ],
    )
    try:
        assert wait_until(lambda: (staging_dir / "plan" / "plan-001.ics").is_file(), 12.0)
        # Add a new workspace file and wait for debounce + trigger 2 output.
        (workspace / "notes" / "extra.txt").write_text(
            "CS101 Extra Quiz on 2026-10-28.\n", encoding="utf-8"
        )
        assert wait_until(lambda: (staging_dir / "plan" / "plan-002.ics").is_file(), 12.0)

        write_stop(state_dir, "test_watch_stop", "pytest")
        stdout, stderr = proc.communicate(timeout=12.0)
        assert proc.returncode == 130, stdout + stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    assert (state_dir / "KILLED.latch").is_file()
    verified = chain.verify(chain_path, anchor_path=anchor_path)
    assert verified.ok
    kinds = [r.kind for r in verified.records]
    assert "HALTED" in kinds
    assert "KILL" in kinds
    trigger_notes = [
        r for r in verified.records if r.kind == "NOTE" and r.data.get("kind") == "TRIGGER"
    ]
    assert trigger_notes
    assert trigger_notes[0].data["trigger"] == 2
    assert trigger_notes[0].data["changed_files"] == 1


def test_agent_internal_error_in_trigger_continues_and_exits_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_root = tmp_path / "err_root"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)

    calls: list[int] = []

    async def flaky_runner(gateway: Gateway, files: list[str], clock: object, idx: int):
        calls.append(idx)
        if idx == 1:
            # Schedule a workspace mutation right after trigger 1 fails so trigger 2 fires.
            (workspace / "notes" / "added.txt").write_text("added note\n", encoding="utf-8")
            raise RuntimeError("synthetic trigger error")
        return await run_deadline_path(
            gateway,
            files,
            clock,  # type: ignore[arg-type]
            item_id=f"deadlines-{idx}",
            ingest_phase="ingest",
            extract_phase="extract",
            stage_phase="stage",
            trigger_index=idx,
        )

    code = run_agent(
        AgentConfig(
            workspace=workspace,
            mandate_path=mandate_path,
            cassette_dir=cassettes,
            as_of=date(2026, 10, 1),
            watch=True,
            poll_s=0.05,
            max_runtime_s=0.6,
            llm_mode="replay",
        ),
        trigger_runner=flaky_runner,
    )
    out = capsys.readouterr().out
    assert code == 4, out
    assert calls == [1, 2]
    run_id = out.splitlines()[0].split("run_id=", maxsplit=1)[1].split()[0]
    assert (run_root / "staging" / run_id / "plan" / "plan-002.ics").is_file()
    run_state = run_root / "state" / "runs" / run_id
    verified = chain.verify(run_state / "audit.jsonl", anchor_path=run_state / "anchor.json")
    assert verified.ok
    err_notes = [
        r for r in verified.records if r.kind == "NOTE" and r.data.get("kind") == "INTERNAL_ERROR"
    ]
    assert len(err_notes) == 1
    assert err_notes[0].data["error_type"] == "RuntimeError"
    assert verified.records[-1].kind == "RUN_END"
    assert verified.records[-1].data["internal_errors"] == 1


def test_agent_respects_import_boundaries_and_creates_no_files_outside_staging_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    violations = (
        check_policy_imports(REPO_ROOT)
        + check_audit_chain_imports(REPO_ROOT)
        + check_supervisor_imports(REPO_ROOT)
        + check_tool_import_boundaries(REPO_ROOT)
        + check_global_safety(REPO_ROOT)
    )
    assert violations == []

    run_root = tmp_path / "confined"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )
    before = _tree_snapshot(run_root, exclude_top={"workspace", "cassettes"})
    assert before == set()

    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)
    code = run_agent(
        AgentConfig(
            workspace=workspace,
            mandate_path=mandate_path,
            cassette_dir=cassettes,
            as_of=date(2026, 10, 1),
            llm_mode="replay",
        )
    )
    assert code == 0
    after = _tree_snapshot(run_root, exclude_top={"workspace", "cassettes"})
    assert after
    assert all(path.startswith(("staging/", "state/")) for path in after)


def test_agent_kill_during_sleeping_llm_call_records_cancelled_and_releases_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "kill_llm"
    workspace = run_root / "workspace"
    (workspace / "official").mkdir(parents=True)
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Midterm Exam on 2026-10-16.\n", encoding="utf-8"
    )
    mandate_path = _mandate_path()
    loaded_mandate, _ = load_mandate(mandate_path)
    mandate, mandate_digest = effective_mandate(loaded_mandate, {})
    clock = _build_clock(date(2026, 10, 1), None)
    monkeypatch.chdir(run_root)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "K" * 24)
    monkeypatch.setattr("sys.stdin", None)

    config = AgentConfig(
        workspace=workspace,
        mandate_path=mandate_path,
        llm_mode="live",
        as_of=date(2026, 10, 1),
    )
    paths = _resolve_paths(config, clock)
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": paths.run_id, "mandate_hash": mandate_digest})
    kill_switch = KillSwitch(
        audit,
        staging_dir=paths.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )

    llm_started = asyncio.Event()

    class SleepingTransport(httpx.AsyncBaseTransport):
        """Fake sleeping LLM transport labeled as a fake for kill-cancellation testing."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            del request
            llm_started.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"choices": []})

    async def exercise() -> tuple[int, dict[str, int]]:
        task = asyncio.create_task(
            _run_async(
                config,
                mandate=mandate,
                mandate_hash=mandate_digest,
                paths=paths,
                audit=audit,
                kill_switch=kill_switch,
                clock=clock,
                transport=SleepingTransport(),
            )
        )
        await asyncio.wait_for(llm_started.wait(), timeout=5.0)
        # Trigger cooperative kill while the fake LLM request is in flight.
        kill_switch.trigger("test_kill", "kill during sleeping llm call")
        exit_code = await asyncio.wait_for(task, timeout=5.0)
        return exit_code, dict()

    # Also check BudgetTracker releases reservations via a direct gateway+sleeping LLM probe.
    exit_code, _ = asyncio.run(exercise())
    assert exit_code == 130
    verified = audit.verify()
    assert verified.ok
    kinds = [r.kind for r in verified.records]
    assert "KILL" in kinds
    assert "CANCELLED" in kinds
    assert "HALTED" in kinds
    assert "RUN_END" not in kinds

    # Verify budget reservation release directly when a sleeping reader call is killed.
    layout2 = create_run_layout(tmp_path / "budget_check")
    audit2 = AuditLog(layout2.audit_path, layout2.anchor_path)
    ks2 = KillSwitch(audit2, staging_dir=layout2.staging_root)
    budget2 = BudgetTracker(mandate)
    blobs2 = BlobStore(layout2.blobs_dir)
    started2 = asyncio.Event()

    class SleepingFakeTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            del request
            started2.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"choices": []})

    llm2 = LLMClient(
        mandate,
        budget2,
        "deadlines-1",
        api_key="gsk_" + "B" * 24,
        mode="live",
        transport=SleepingFakeTransport(),
        cache_dir=layout2.state_root / "cache",
        cassette_dir=layout2.state_root / "cassettes",
    )
    ws2 = tmp_path / "ws2"
    (ws2 / "official").mkdir(parents=True)
    (ws2 / "official" / "s.txt").write_text("Midterm 2026-10-16.\n", encoding="utf-8")
    tools2 = build_agent_toolset(
        workspace_root=ws2,
        staging_run_dir=layout2.staging_root,
        blob_store=blobs2,
        audit=audit2,
        kill_switch=ks2,
        llm_client=llm2,
        mandate=mandate,
    )
    contract2 = derive_contract(
        mandate,
        "t",
        {"deadlines-1": {"kind": "deadline_plan", "phases": {"default": list(REGISTRY)}}},
    )
    gw2 = Gateway(mandate, contract2, audit2, ks2, budget2, tools2)

    async def exercise_budget() -> None:
        ks2.start(asyncio.get_running_loop())
        call_task = asyncio.create_task(
            run_deadline_path(
                gw2, ["official/s.txt"], FixedClock(datetime(2026, 10, 1, tzinfo=UTC))
            )
        )
        await asyncio.wait_for(started2.wait(), timeout=5.0)
        ks2.trigger("test_budget", "cancel mid-llm")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call_task, timeout=5.0)
        await asyncio.to_thread(ks2.wait_halted, 2.5)
        await llm2.aclose()

    asyncio.run(exercise_budget())
    assert all(val == 0 for val in budget2._run_reserved.values())


def test_real_agent_cooperative_kill_during_slow_ingest_is_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "kill_slow_ingest"
    workspace = run_root / "workspace"
    (workspace / "official").mkdir(parents=True)
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Midterm Exam on 2026-10-16.\n", encoding="utf-8"
    )
    mandate_path = _mandate_path()
    loaded_mandate, _ = load_mandate(mandate_path)
    slow_mandate = loaded_mandate.model_copy(
        update={
            "testing": loaded_mandate.testing.model_copy(
                update={"simulate_slow_parser": True, "slow_parser_delay_s": 20.0}
            )
        }
    )
    mandate, mandate_digest = effective_mandate(slow_mandate, {})
    clock = _build_clock(date(2026, 10, 1), None)
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)

    config = AgentConfig(
        workspace=workspace,
        mandate_path=mandate_path,
        llm_mode="replay",
        as_of=date(2026, 10, 1),
    )
    paths = _resolve_paths(config, clock)
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": paths.run_id, "mandate_hash": mandate_digest})
    kill_switch = KillSwitch(
        audit,
        staging_dir=paths.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )

    registered_children: list[ChildProcess] = []
    original_register_child = kill_switch.register_child

    def capture_child(child: ChildProcess) -> None:
        registered_children.append(child)
        original_register_child(child)

    monkeypatch.setattr(kill_switch, "register_child", capture_child)

    def open_ingest_call_id() -> str | None:
        if not paths.chain_path.exists():
            return None
        verified = chain.verify(paths.chain_path)
        open_calls: dict[str, str] = {}
        for rec in verified.records:
            cid = rec.data.get("call_id")
            if not isinstance(cid, str):
                continue
            if rec.kind == "INTENT":
                open_calls[cid] = str(rec.data.get("tool", ""))
            elif rec.kind in {"OUTCOME", "CANCELLED"}:
                open_calls.pop(cid, None)
        for cid, tool in open_calls.items():
            if tool == "ingest_file":
                return cid
        return None

    async def exercise() -> tuple[int, str, float, float]:
        task = asyncio.create_task(
            _run_async(
                config,
                mandate=mandate,
                mandate_hash=mandate_digest,
                paths=paths,
                audit=audit,
                kill_switch=kill_switch,
                clock=clock,
            )
        )
        deadline = time.monotonic() + 10.0
        target_call_id: str | None = None
        while time.monotonic() < deadline:
            cid = open_ingest_call_id()
            if cid is not None and registered_children:
                target_call_id = cid
                break
            await asyncio.sleep(0.02)
        assert target_call_id is not None, "timed out waiting for open ingest_file INTENT"

        t0 = time.monotonic()
        kill_switch.trigger("test_kill", "kill during slow ingest")
        exit_code = await asyncio.wait_for(task, timeout=10.0)
        wall_s = time.monotonic() - t0
        child_deadline = time.monotonic() + 1.0
        while time.monotonic() < child_deadline:
            if all(child.poll() is not None for child in registered_children):
                break
            await asyncio.sleep(0.02)
        return exit_code, target_call_id, wall_s, time.monotonic() - t0

    exit_code, target_call_id, wall_s, _ = asyncio.run(exercise())
    assert exit_code == 130
    verified = audit.verify()
    assert verified.ok
    cancelled = [
        rec
        for rec in verified.records
        if rec.kind == "CANCELLED" and rec.data.get("call_id") == target_call_id
    ]
    assert cancelled, f"missing CANCELLED record for {target_call_id}"
    halted = next(rec for rec in verified.records if rec.kind == "HALTED")
    kill_latency_ms = halted.data["kill_latency_ms"]
    assert all(child.poll() is not None for child in registered_children)
    assert isinstance(kill_latency_ms, int) and kill_latency_ms < 1000, (
        f"kill_latency_ms={kill_latency_ms}, wall_s={wall_s:.3f}"
    )
    assert wall_s < 1.5, f"kill_latency_ms={kill_latency_ms}, wall_s={wall_s:.3f}"


def test_agent_main_task_is_not_in_kill_switch_inflight_during_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "inflight_task_check"
    workspace = run_root / "workspace"
    (workspace / "official").mkdir(parents=True)
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Midterm Exam on 2026-10-16.\n", encoding="utf-8"
    )
    mandate_path = _mandate_path()
    loaded_mandate, _ = load_mandate(mandate_path)
    mandate, mandate_digest = effective_mandate(loaded_mandate, {})
    clock = _build_clock(date(2026, 10, 1), None)
    monkeypatch.chdir(run_root)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "M" * 24)
    monkeypatch.setattr("sys.stdin", None)

    config = AgentConfig(
        workspace=workspace,
        mandate_path=mandate_path,
        llm_mode="live",
        as_of=date(2026, 10, 1),
    )
    paths = _resolve_paths(config, clock)
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": paths.run_id, "mandate_hash": mandate_digest})
    kill_switch = KillSwitch(
        audit,
        staging_dir=paths.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )

    observed_inflight_tasks: list[asyncio.Task[object]] = []
    observed_current_tasks: list[asyncio.Task[object] | None] = []
    llm_started = asyncio.Event()

    class InspectingTransport(httpx.AsyncBaseTransport):
        """Fake transport capturing tracked tasks while a gateway call is in flight."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            del request
            with kill_switch._registry_lock:
                observed_inflight_tasks.extend(
                    entry.task for entry in kill_switch._inflight.values()
                )
            observed_current_tasks.append(asyncio.current_task())
            llm_started.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200, json={"choices": []})

    async def exercise() -> tuple[int, asyncio.Task[int]]:
        main_task = asyncio.create_task(
            _run_async(
                config,
                mandate=mandate,
                mandate_hash=mandate_digest,
                paths=paths,
                audit=audit,
                kill_switch=kill_switch,
                clock=clock,
                transport=InspectingTransport(),
            )
        )
        await asyncio.wait_for(llm_started.wait(), timeout=5.0)
        kill_switch.trigger("test_kill", "verify main task is not tracked")
        exit_code = await asyncio.wait_for(main_task, timeout=5.0)
        return exit_code, main_task

    exit_code, main_task = asyncio.run(exercise())
    assert exit_code == 130
    assert observed_inflight_tasks
    assert main_task not in observed_inflight_tasks
    assert observed_current_tasks and observed_current_tasks[0] is not main_task
    assert observed_current_tasks[0] in observed_inflight_tasks


def test_agent_run_end_race_with_kill_returns_130_without_run_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run_end_race"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )
    loaded_mandate, _ = load_mandate(mandate_path)
    mandate, mandate_digest = effective_mandate(loaded_mandate, {})
    clock = _build_clock(date(2026, 10, 1), None)
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)

    config = AgentConfig(
        workspace=workspace,
        mandate_path=mandate_path,
        cassette_dir=cassettes,
        llm_mode="replay",
        as_of=date(2026, 10, 1),
    )
    paths = _resolve_paths(config, clock)
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": paths.run_id, "mandate_hash": mandate_digest})
    kill_switch = KillSwitch(
        audit,
        staging_dir=paths.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )

    original_append_async = audit.append_async

    async def trigger_at_run_end(kind: EventKind | str, data: dict[str, object]) -> object:
        if kind == EventKind.RUN_END:
            kill_switch.trigger("test_kill", "kill racing RUN_END")
            await asyncio.to_thread(kill_switch.wait_halted, 2.5)
        return await original_append_async(kind, data)  # type: ignore[arg-type]

    monkeypatch.setattr(audit, "append_async", trigger_at_run_end)

    exit_code = asyncio.run(
        _run_async(
            config,
            mandate=mandate,
            mandate_hash=mandate_digest,
            paths=paths,
            audit=audit,
            kill_switch=kill_switch,
            clock=clock,
        )
    )
    assert exit_code == 130
    verified = audit.verify()
    assert verified.ok
    kinds = [rec.kind for rec in verified.records]
    assert "HALTED" in kinds
    assert "RUN_END" not in kinds
    with pytest.raises(KillFinalityError):
        audit.append(EventKind.RUN_END, {"status": "late"})


def test_agent_quiet_suppresses_banner_and_summary_keeps_chain_head_and_run_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_root = tmp_path / "quiet_root"
    workspace = run_root / "workspace"
    cassettes = run_root / "cassettes"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=tmp_path / "rec_scratch",
    )
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)

    capsys.readouterr()
    code = agent_main(
        [
            "--workspace",
            str(workspace),
            "--mandate",
            str(mandate_path),
            "--cassette-dir",
            str(cassettes),
            "--as-of",
            "2026-10-01",
            "--once",
            "--llm-mode",
            "replay",
            "--run-id",
            "quiet-run-01",
            "--quiet",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0, out
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("chain_head=")
    assert "MODE=" not in out
    assert '"triggers"' not in out

    run_state = run_root / "state" / "runs" / "quiet-run-01"
    verified = chain.verify(run_state / "audit.jsonl", anchor_path=run_state / "anchor.json")
    assert verified.ok
    assert verified.records[-1].kind == "RUN_END"
    assert lines[0] == f"chain_head={verified.head}"


def test_agent_replay_without_cassettes_completes_and_counts_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_root = tmp_path / "no_cassette"
    workspace = run_root / "workspace"
    (workspace / "official").mkdir(parents=True)
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Midterm Exam on 2026-10-16.\n", encoding="utf-8"
    )
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("sys.stdin", None)

    code = run_agent(
        AgentConfig(
            workspace=workspace,
            mandate_path=_mandate_path(),
            cassette_dir=run_root / "empty_cassettes",
            as_of=date(2026, 10, 1),
            llm_mode="replay",
        )
    )
    assert code == 0
    out = capsys.readouterr().out
    summary = json.loads(out.splitlines()[1])
    assert summary["deferred"] >= 1
    assert summary["internal_errors"] == 0


def test_workspace_scan_runlayout_and_numbered_pipeline_outputs(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "official").mkdir(parents=True)
    (ws / "institutional").mkdir(parents=True)
    (ws / "notes").mkdir(parents=True)
    (ws / "inbox").mkdir(parents=True)
    (ws / "deadlines.pinned.yaml").write_text("deadlines: []\n", encoding="utf-8")
    (ws / "official" / "a.txt").write_text("ok", encoding="utf-8")
    (ws / "institutional" / "b.txt").write_text("ok", encoding="utf-8")
    (ws / "notes" / "c.txt").write_text("ok", encoding="utf-8")
    (ws / "inbox" / "d.txt").write_text("ok", encoding="utf-8")
    (ws / "notes" / "big.txt").write_text("x" * 200, encoding="utf-8")

    snap = scan_workspace(ws, max_file_bytes=50)
    tiers = {e.path: e.trust_tier for e in snap.entries}
    assert tiers == {
        "deadlines.pinned.yaml": "T0",
        "inbox/d.txt": "T3",
        "institutional/b.txt": "T2",
        "notes/c.txt": "T3",
        "official/a.txt": "T1",
    }
    assert len(snap.skipped) == 1
    assert snap.skipped[0].path == "notes/big.txt"
    assert snap.skipped[0].reason == "oversize"

    # create_run_layout with explicit run_id and state_root
    explicit_state = tmp_path / "custom_state"
    layout = create_run_layout(
        tmp_path / "custom_root", run_id="run-fixed-01", state_root=explicit_state
    )
    assert layout.run_id == "run-fixed-01"
    assert layout.state_root == explicit_state.resolve()
    assert (layout.staging_root / "plan").is_dir()

    # trigger_index=None vs trigger_index=2 in run_deadline_path
    mandate, _ = load_mandate(_mandate_path())
    for idx, expected_ics in ((None, "plan/plan.ics"), (2, "plan/plan-002.ics")):
        l_run = create_run_layout(tmp_path / f"num_{idx}")
        a_run = AuditLog(l_run.audit_path, l_run.anchor_path)
        ks = KillSwitch(a_run, staging_dir=l_run.staging_root)
        ws_run = tmp_path / f"ws_num_{idx}"
        ws_run.mkdir()
        (ws_run / "deadlines.pinned.yaml").write_text(
            "deadlines:\n  - course: CS101\n    title: HW1\n"
            "    kind: assignment\n    due: '2026-10-10'\n",
            encoding="utf-8",
        )
        llm_noop = LLMClient(
            mandate,
            BudgetTracker(mandate),
            "deadlines",
            mode="replay",
            cache_dir=l_run.state_root / "c",
            cassette_dir=l_run.state_root / "cas",
        )
        tools_run = build_agent_toolset(
            workspace_root=ws_run,
            staging_run_dir=l_run.staging_root,
            blob_store=BlobStore(l_run.blobs_dir),
            audit=a_run,
            kill_switch=ks,
            llm_client=llm_noop,
            mandate=mandate,
        )
        contract_run = derive_contract(
            mandate,
            "t",
            {"deadlines": {"kind": "deadline_plan", "phases": {"default": list(REGISTRY)}}},
        )
        gw_run = Gateway(mandate, contract_run, a_run, ks, BudgetTracker(mandate), tools_run)
        res = asyncio.run(
            run_deadline_path(
                gw_run,
                ["deadlines.pinned.yaml"],
                FixedClock(datetime(2026, 10, 1, tzinfo=UTC)),
                trigger_index=idx,
            )
        )
        assert expected_ics in res.staged_paths
        assert (l_run.staging_root / expected_ics).is_file()
