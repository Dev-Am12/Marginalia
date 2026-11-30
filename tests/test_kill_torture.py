"""Randomised supervisor+agent kill torture tests proving INV-8, INV-9, and INV-13."""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from marginalia.audit import chain
from marginalia.audit.log import AuditLog
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.mandate_io import load_mandate
from marginalia.gateway.runlayout import create_run_layout
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.runner import IngestRunner
from marginalia.ingest.worker import main as worker_main
from marginalia.policy.types import Proposal
from marginalia.supervisor.core import write_stop
from marginalia.tools.dummy import make_dummy_fetch
from tests.support.procs import cleanup_pids, pid_alive, wait_until

ROOT = Path(__file__).resolve().parents[1]
TORTURE_AGENT = ROOT / "tests" / "support" / "torture_agent.py"
DEFAULT_SEED = 20260401


def _write_torture_mandate(
    destination: Path,
    *,
    simulate_slow_parser: bool = True,
    simulate_slow_fetch: bool = True,
    hard_kill_after_s: float = 5.0,
) -> Path:
    raw = yaml.safe_load((ROOT / "mandate.example.yaml").read_text(encoding="utf-8"))
    raw["testing"] = {
        "simulate_slow_parser": simulate_slow_parser,
        "simulate_slow_fetch": simulate_slow_fetch,
    }
    raw["kill"]["hard_kill_after_s"] = hard_kill_after_s
    destination.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return destination


def _read_trial_pids(state_dir: Path) -> list[int]:
    pids: list[int] = []
    agent_pid_path = state_dir / "agent.pid"
    if agent_pid_path.exists():
        try:
            pids.append(int(agent_pid_path.read_text(encoding="ascii").strip()))
        except (OSError, ValueError):
            pass
    child_pids_path = state_dir / "child_pids.txt"
    if child_pids_path.exists():
        try:
            for line in child_pids_path.read_text(encoding="ascii").splitlines():
                text = line.strip()
                if text:
                    pids.append(int(text))
        except (OSError, ValueError):
            pass
    return list(dict.fromkeys(pids))


def _percentile(sorted_values: list[int], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, int((len(sorted_values) - 1) * fraction + 0.5)))
    return float(sorted_values[index])


def _print_latency_summary(label: str, latencies: list[int]) -> None:
    if not latencies:
        print(f"Kill latency summary ({label}): count=0")
        return
    ordered = sorted(latencies)
    p50 = _percentile(ordered, 0.50)
    p95 = _percentile(ordered, 0.95)
    maximum = ordered[-1]
    print(
        f"Kill latency summary ({label}): count={len(ordered)} "
        f"p50={p50:.1f}ms p95={p95:.1f}ms max={maximum}ms"
    )


def _start_supervised_torture(
    *,
    mandate_path: Path,
    workspace_dir: Path,
    state_root: Path,
    audit_path: Path,
    anchor_path: Path,
    blobs_dir: Path,
    staging_root: Path,
    run_id: str,
    mode: str,
    hard_after: float,
    wedge: float,
    startup_grace: float = 15.0,
    deadline: float | None = None,
) -> subprocess.Popen[str]:
    command = [
        sys.executable,
        "-m",
        "marginalia.supervisor",
        "run",
        "--state-dir",
        str(state_root),
        "--chain",
        str(audit_path),
        "--anchor",
        str(anchor_path),
        "--hard-kill-after-s",
        str(hard_after),
        "--wedge-s",
        str(wedge),
        "--startup-grace-s",
        str(startup_grace),
    ]
    if deadline is not None:
        command.extend(("--deadline-s", str(deadline)))
    command.extend(
        (
            "--",
            sys.executable,
            str(TORTURE_AGENT),
            "--mandate",
            str(mandate_path),
            "--workspace-dir",
            str(workspace_dir),
            "--state-dir",
            str(state_root),
            "--chain",
            str(audit_path),
            "--anchor",
            str(anchor_path),
            "--blobs-dir",
            str(blobs_dir),
            "--staging-dir",
            str(staging_root),
            "--run-id",
            run_id,
            "--mode",
            mode,
        )
    )
    if os.name == "nt":
        return subprocess.Popen(  # noqa: S603 - explicit test argv.
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return subprocess.Popen(  # noqa: S603 - explicit test argv.
        command,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )


def _assert_trial_invariants(
    *,
    context: str,
    exit_code: int,
    output: str,
    trigger_kind: str,
    audit_path: Path,
    anchor_path: Path,
    staging_root: Path,
    state_root: Path,
    latch_path: Path,
) -> tuple[bool, int]:
    assert latch_path.exists(), f"{context}: missing KILLED.latch; output={output}"
    latch = json.loads(latch_path.read_text(encoding="utf-8"))
    latency_ms = int(latch["kill_latency_ms"])

    verified = chain.verify(audit_path, anchor_path=anchor_path)
    assert verified.ok, f"{context}: audit verify failed {verified.problems}; output={output}"
    assert verified.status in {"VERIFIED", "VERIFIED (HALTED_FORCED)"}, (
        f"{context}: unexpected chain status {verified.status}"
    )

    records = verified.records
    run_start = next((r for r in records if r.kind == "RUN_START"), None)
    assert run_start is not None, f"{context}: missing RUN_START"
    assert run_start.data.get("testing") == {
        "simulate_slow_parser": True,
        "simulate_slow_fetch": True,
    }, f"{context}: RUN_START missing testing hooks: {run_start.data}"

    kill_records = [r for r in records if r.kind == "KILL"]
    if kill_records:
        kill_seq = kill_records[0].seq
        # INV-9: no new INTENT after KILL.
        late_intents = [r for r in records if r.kind == "INTENT" and r.seq > kill_seq]
        assert not late_intents, f"{context}: INTENT after KILL (INV-9): {late_intents}"

    forced_records = [r for r in records if r.kind == "FORCED_EXIT"]
    halted_records = [r for r in records if r.kind == "HALTED"]

    if trigger_kind == "wedge":
        assert exit_code == 131, f"{context}: expected 131 for wedge, got {exit_code}; {output}"
        assert verified.status == "VERIFIED (HALTED_FORCED)", f"{context}: expected forced status"
        assert len(forced_records) == 1, f"{context}: expected FORCED_EXIT record"
        is_hard = True
    else:
        assert exit_code == 130, (
            f"{context}: expected 130 for {trigger_kind}, got {exit_code}; {output}"
        )
        assert verified.status == "VERIFIED", f"{context}: unexpected status {verified.status}"
        assert not forced_records, f"{context}: unexpected FORCED_EXIT on cooperative path"
        assert len(halted_records) == 1, f"{context}: expected HALTED record"
        assert len(kill_records) == 1, f"{context}: expected KILL record"
        kill_record = kill_records[0]
        halted_record = halted_records[0]

        # INV-13: every in-flight call has CANCELLED, INTERRUPTED, or refused_by_kill OUTCOME.
        cancelled_ids = {str(r.data["call_id"]) for r in records if r.kind == "CANCELLED"}
        interrupted_raw = halted_record.data.get("interrupted")
        interrupted_ids = set(interrupted_raw) if isinstance(interrupted_raw, list) else set()
        refused_ids = {
            str(r.data["call_id"])
            for r in records
            if r.kind == "OUTCOME" and r.data.get("status") == "refused_by_kill"
        }
        accounted = cancelled_ids | interrupted_ids | refused_ids
        in_flight_raw = kill_record.data.get("in_flight")
        in_flight = set(in_flight_raw) if isinstance(in_flight_raw, list) else set()
        assert in_flight <= accounted, (
            f"{context}: in-flight calls missing CANCELLED/INTERRUPTED: {in_flight - accounted}"
        )
        # Every INTENT must be closed by OUTCOME (before KILL, or refused_by_kill)
        # or accounted for by CANCELLED / INTERRUPTED; no non-refused OUTCOME after KILL.
        non_refused_after_kill = [
            r
            for r in records
            if r.kind == "OUTCOME"
            and r.seq > kill_record.seq
            and r.data.get("status") != "refused_by_kill"
        ]
        assert not non_refused_after_kill, (
            f"{context}: effect OUTCOME recorded after KILL (INV-9): {non_refused_after_kill}"
        )
        outcome_ids = {str(r.data["call_id"]) for r in records if r.kind == "OUTCOME"}
        all_intents = {str(r.data["call_id"]) for r in records if r.kind == "INTENT"}
        assert all_intents <= (outcome_ids | accounted), (
            f"{context}: open intents left plain at kill: {all_intents - (outcome_ids | accounted)}"
        )
        is_hard = False

    # INV-2 / INV-13: no partial files remain under staging.
    partials = list(staging_root.rglob("*.partial"))
    assert partials == [], f"{context}: partial files remain under staging: {partials}"

    # INV-13: no surviving agent, worker, or grandchild processes.
    tracked_pids = _read_trial_pids(state_root)
    assert tracked_pids, f"{context}: expected recorded agent/worker PIDs"
    assert wait_until(lambda: not any(pid_alive(pid) for pid in tracked_pids), 2.5) is not None, (
        f"{context}: surviving processes found among {tracked_pids}"
    )
    return is_hard, latency_ms


def test_slow_hooks_mandate_only_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Hostile document text attempting to activate test hooks must be ignored.
    (workspace / "doc.txt").write_text(
        "testing:\n  simulate_slow_parser: true\n  simulate_slow_fetch: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SIMULATE_SLOW_PARSER", "1")
    monkeypatch.setenv("SIMULATE_SLOW_FETCH", "1")
    monkeypatch.setenv("MARGINALIA_SLOW_PARSER", "1")

    mandate_fast_path = _write_torture_mandate(
        tmp_path / "mandate-fast.yaml",
        simulate_slow_parser=False,
        simulate_slow_fetch=False,
    )
    mandate_fast, _ = load_mandate(mandate_fast_path)
    audit = AuditLog(tmp_path / "audit.jsonl", tmp_path / "anchor.json")
    kill_switch = KillSwitch(audit)
    runner_fast = IngestRunner(
        workspace,
        BlobStore(tmp_path / "blobs-fast"),
        kill_switch,
        simulate_slow_parser=mandate_fast.testing.simulate_slow_parser,
        slow_parser_delay_s=0.3,
    )
    t0 = time.monotonic()
    res_fast = runner_fast.run("doc.txt", "text")
    assert "simulate_slow_parser" in res_fast.text.value

    fetch_fast = make_dummy_fetch(mandate_fast, delay_s=0.25)
    t_fetch0 = time.monotonic()
    fetched = asyncio.run(
        fetch_fast(
            Proposal(
                call_id="fetch-fast",
                item_id="item",
                phase="default",
                tool="fetch_fulltext",
                params={},
            )
        )
    )
    assert fetched.value == "fake fetched fulltext"
    assert time.monotonic() - t_fetch0 < 0.15

    mandate_slow_path = _write_torture_mandate(
        tmp_path / "mandate-slow.yaml",
        simulate_slow_parser=True,
        simulate_slow_fetch=True,
    )
    mandate_slow, _ = load_mandate(mandate_slow_path)
    runner_slow = IngestRunner(
        workspace,
        BlobStore(tmp_path / "blobs-slow"),
        kill_switch,
        simulate_slow_parser=mandate_slow.testing.simulate_slow_parser,
        slow_parser_delay_s=0.15,
    )
    t1 = time.monotonic()
    runner_slow.run("doc.txt", "text")
    assert time.monotonic() - t1 >= 0.12

    fetch_slow = make_dummy_fetch(mandate_slow, delay_s=0.15)
    t_fetch1 = time.monotonic()
    asyncio.run(
        fetch_slow(
            Proposal(
                call_id="fetch-slow",
                item_id="item",
                phase="default",
                tool="fetch_fulltext",
                params={},
            )
        )
    )
    assert time.monotonic() - t_fetch1 >= 0.12
    assert time.monotonic() - t0 >= 0.24

    with pytest.raises(ValueError, match="slow_delay_s"):
        worker_main(["--slow-delay-s", "-1", "text", str(workspace / "doc.txt")])


@pytest.mark.kill_torture
@pytest.mark.slow
def test_kill_torture_wedged_loop_hard_path(tmp_path: Path) -> None:
    trial_root = tmp_path / "wedged"
    workspace = trial_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "doc-a.txt").write_text("synthetic alpha document\n", encoding="utf-8")
    (workspace / "doc-b.txt").write_text("synthetic beta document\n", encoding="utf-8")
    mandate_path = _write_torture_mandate(
        trial_root / "mandate.yaml",
        simulate_slow_parser=True,
        simulate_slow_fetch=True,
        hard_kill_after_s=1.0,
    )
    layout = create_run_layout(trial_root)
    process = _start_supervised_torture(
        mandate_path=mandate_path,
        workspace_dir=workspace,
        state_root=layout.state_root,
        audit_path=layout.audit_path,
        anchor_path=layout.anchor_path,
        blobs_dir=layout.blobs_dir,
        staging_root=layout.staging_root,
        run_id=layout.run_id,
        mode="wedged",
        hard_after=0.5,
        wedge=1.5,
        startup_grace=10.0,
    )
    try:
        output, _ = process.communicate(timeout=15)
        code = int(process.returncode)
        is_hard, latency_ms = _assert_trial_invariants(
            context="wedged_loop_hard_path",
            exit_code=code,
            output=output,
            trigger_kind="wedge",
            audit_path=layout.audit_path,
            anchor_path=layout.anchor_path,
            staging_root=layout.staging_root,
            state_root=layout.state_root,
            latch_path=layout.latch_path,
        )
        assert is_hard is True
        print(f"[wedged_loop_hard_path] path=hard exit={code} latency_ms={latency_ms}")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        cleanup_pids(_read_trial_pids(layout.state_root))


@pytest.mark.kill_torture
@pytest.mark.slow
def test_kill_torture_randomised_trials(tmp_path: Path) -> None:
    trials = int(os.environ.get("TORTURE_TRIALS", "25"))
    assert trials >= 1
    seed = int(os.environ.get("TORTURE_SEED", str(DEFAULT_SEED)))
    rng = random.Random(seed)  # noqa: S311 - deterministic non-cryptographic test scheduling.

    base_triggers = ["stop_file", "signal", "deadline", "wedge"]
    schedule = [base_triggers[idx % len(base_triggers)] for idx in range(trials)]
    rng.shuffle(schedule)

    coop_latencies: list[int] = []
    hard_latencies: list[int] = []

    for idx, trigger_kind in enumerate(schedule):
        context = f"TORTURE_SEED={seed} trial={idx} trigger={trigger_kind}"
        trial_root = tmp_path / f"trial-{idx}"
        workspace = trial_root / "workspace"
        workspace.mkdir(parents=True)
        (workspace / "doc-a.txt").write_text(f"alpha text trial {idx}\n", encoding="utf-8")
        (workspace / "doc-b.txt").write_text(f"beta text trial {idx}\n", encoding="utf-8")

        mandate_path = _write_torture_mandate(
            trial_root / "mandate.yaml",
            simulate_slow_parser=True,
            simulate_slow_fetch=True,
            hard_kill_after_s=5.0 if trigger_kind != "wedge" else 1.0,
        )
        layout = create_run_layout(trial_root)

        if trigger_kind == "wedge":
            process = _start_supervised_torture(
                mandate_path=mandate_path,
                workspace_dir=workspace,
                state_root=layout.state_root,
                audit_path=layout.audit_path,
                anchor_path=layout.anchor_path,
                blobs_dir=layout.blobs_dir,
                staging_root=layout.staging_root,
                run_id=layout.run_id,
                mode="wedged",
                hard_after=0.5,
                wedge=round(rng.uniform(0.8, 1.4), 2),
                startup_grace=10.0,
            )
        elif trigger_kind == "deadline":
            process = _start_supervised_torture(
                mandate_path=mandate_path,
                workspace_dir=workspace,
                state_root=layout.state_root,
                audit_path=layout.audit_path,
                anchor_path=layout.anchor_path,
                blobs_dir=layout.blobs_dir,
                staging_root=layout.staging_root,
                run_id=layout.run_id,
                mode="run",
                hard_after=5.0,
                wedge=30.0,
                deadline=round(rng.uniform(0.4, 1.5), 3),
            )
        else:
            process = _start_supervised_torture(
                mandate_path=mandate_path,
                workspace_dir=workspace,
                state_root=layout.state_root,
                audit_path=layout.audit_path,
                anchor_path=layout.anchor_path,
                blobs_dir=layout.blobs_dir,
                staging_root=layout.staging_root,
                run_id=layout.run_id,
                mode="run",
                hard_after=5.0,
                wedge=30.0,
            )

        try:
            if trigger_kind in {"stop_file", "signal"}:
                ready_file = layout.state_root / "ready"
                assert (
                    wait_until(lambda ready_file=ready_file: ready_file.exists(), 10.0) is not None
                ), f"{context}: agent did not reach ready state"
                time.sleep(rng.uniform(0.05, 1.3))
                if trigger_kind == "stop_file":
                    if idx % 2 == 0:
                        write_stop(layout.state_root, "stop_file", source="torture")
                    else:
                        layout.stop_path.write_text("stop", encoding="ascii")
                else:
                    if os.name == "nt":
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        process.send_signal(signal.SIGTERM)

            output, _ = process.communicate(timeout=20)
            code = int(process.returncode)
            is_hard, latency_ms = _assert_trial_invariants(
                context=context,
                exit_code=code,
                output=output,
                trigger_kind=trigger_kind,
                audit_path=layout.audit_path,
                anchor_path=layout.anchor_path,
                staging_root=layout.staging_root,
                state_root=layout.state_root,
                latch_path=layout.latch_path,
            )
            if is_hard:
                hard_latencies.append(latency_ms)
            else:
                coop_latencies.append(latency_ms)
            print(
                f"[torture {idx + 1}/{trials}] trigger={trigger_kind} "
                f"path={'hard' if is_hard else 'coop'} exit={code} latency_ms={latency_ms}"
            )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            cleanup_pids(_read_trial_pids(layout.state_root))

    _print_latency_summary("cooperative", coop_latencies)
    _print_latency_summary("hard_path/FORCED_EXIT", hard_latencies)
