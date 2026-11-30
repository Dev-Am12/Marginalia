"""Process-level tests for the supervisor kill core."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from marginalia.audit import chain
from marginalia.supervisor.core import (
    StopInfo,
    SupervisorConfig,
    _loop_trigger,
    _resolve_t0,
    _send_kill_message,
    parse_stop,
    read_heartbeat,
    reset,
    run,
    sanitize_trigger,
    write_stop,
)
from tests.support.procs import cleanup_pids, pid_alive, wait_until

ROOT = Path(__file__).resolve().parents[1]
SMOKE_AGENT = ROOT / "tests" / "support" / "smoke_agent.py"


def _start(
    state: Path,
    mode: str,
    *,
    # Loaded Windows CI needs room for the several fsyncs in cooperative shutdown.
    hard_after: float = 5.0,
    signal_grace: float | None = None,
    wedge: float = 30.0,
    deadline: float | None = None,
    startup_grace: float = 15.0,
    ignore_signals: bool = False,
    ignore_stdin_kill: bool = False,
) -> subprocess.Popen[str]:
    state.mkdir(parents=True, exist_ok=True)
    chain_path = state / "audit.jsonl"
    anchor_path = state / "anchor.json"
    command = [
        sys.executable,
        "-m",
        "marginalia.supervisor",
        "run",
        "--state-dir",
        str(state),
        "--chain",
        str(chain_path),
        "--anchor",
        str(anchor_path),
        "--hard-kill-after-s",
        str(hard_after),
        "--wedge-s",
        str(wedge),
        "--startup-grace-s",
        str(startup_grace),
    ]
    if signal_grace is not None:
        command.extend(("--signal-grace-s", str(signal_grace)))
    if deadline is not None:
        command.extend(("--deadline-s", str(deadline)))
    command.extend(
        (
            "--",
            sys.executable,
            str(SMOKE_AGENT),
            "--state-dir",
            str(state),
            "--chain",
            str(chain_path),
            "--anchor",
            str(anchor_path),
            "--mode",
            mode,
        )
    )
    if ignore_signals:
        command.append("--ignore-signals")
    if ignore_stdin_kill:
        command.append("--ignore-stdin-kill")
    if os.name == "nt":
        return subprocess.Popen(  # noqa: S603 - command is an explicit test argv.
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return subprocess.Popen(  # noqa: S603 - command is an explicit test argv.
        command,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )


def _read_pids(state: Path) -> list[int]:
    pids: list[int] = []
    for name in ("agent.pid", "grandchild.pid"):
        path = state / name
        if path.exists():
            try:
                pids.append(int(path.read_text(encoding="ascii")))
            except (OSError, ValueError):
                continue
    return pids


def _finish(
    process: subprocess.Popen[str],
    state: Path,
    timeout: float = 12,
    *,
    cleanup: bool = True,
) -> tuple[int, str]:
    try:
        output, _ = process.communicate(timeout=timeout)
        return int(process.returncode), output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if cleanup:
            cleanup_pids(_read_pids(state))


def _assert_tree_dead(state: Path) -> None:
    assert wait_until(lambda: not any(pid_alive(pid) for pid in _read_pids(state)), 2.0) is not None


def _verified_chain(state: Path) -> chain.VerifyResult:
    return chain.verify(state / "audit.jsonl", anchor_path=state / "anchor.json")


def test_stop_file_cooperative(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        kinds = [record.kind for record in result.records]
        assert kinds.count("KILL") == 1
        assert kinds.count("CANCELLED") == 2
        assert "HALTED" in kinds
        assert "FORCED_EXIT" not in kinds
        assert (state / "KILLED.latch").exists()
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["kill_latency_ms"] < 2500
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_signal_cooperative(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        assert any(record.kind == "KILL" for record in result.records)
        assert sum(record.kind == "CANCELLED" for record in result.records) == 2
        assert (state / "KILLED.latch").exists()
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.slow
def test_wedged_agent_is_hard_killed_after_stop(tmp_path: Path) -> None:
    state = tmp_path / "state"
    # A short grace is deliberate here so this case exercises the hard-kill path.
    process = _start(state, "wedged", hard_after=0.5, wedge=30)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        heartbeat = state / "heartbeat.json"
        first = read_heartbeat(heartbeat)
        assert first is not None
        first_seq = first["seq"]
        agent_pid = int((state / "agent.pid").read_text(encoding="ascii"))
        time.sleep(1.5)
        second = read_heartbeat(heartbeat)
        assert second is not None and second["seq"] == first_seq
        assert pid_alive(agent_pid)
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 5)
        assert code == 131, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED (HALTED_FORCED)"
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["trigger"] == "stop_file"
        assert (state / "KILLED.latch").exists()
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.slow
def test_heartbeat_wedge_triggers_hard_kill(tmp_path: Path) -> None:
    state = tmp_path / "state"
    # A short grace is deliberate here so this case exercises the hard-kill path.
    process = _start(state, "wedged", hard_after=0.5, wedge=2)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        code, output = _finish(process, state, 9)
        assert code == 131, output
        result = _verified_chain(state)
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["trigger"] == "wedge"
        assert result.status == "VERIFIED (HALTED_FORCED)"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_latch_refuses_then_reset_allows_clean_run(tmp_path: Path) -> None:
    state = tmp_path / "state"
    killed = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text("stop", encoding="ascii")
        killed_code, killed_output = _finish(killed, state, 8)
        assert killed_code == 130, killed_output
        (state / "ready").unlink()
        refused = _start(state, "coop")
        try:
            code, output = _finish(refused, state, 3)
            assert code == 3, output
            command_path = f'"{state}"' if os.name == "nt" else f"'{state}'"
            assert f"python -m marginalia.supervisor reset --state-dir {command_path}" in output
            assert not (state / "ready").exists()
        finally:
            cleanup_pids(_read_pids(state))
        assert reset(state) == 0
        assert not (state / "KILLED.latch").exists()
        assert not (state / "STOP").exists()
        clean = _start(state, "exit0")
        try:
            clean_code, clean_output = _finish(clean, state, 5)
            assert clean_code == 0, clean_output
            assert not (state / "KILLED.latch").exists()
        finally:
            cleanup_pids(_read_pids(state))
    finally:
        cleanup_pids(_read_pids(state))


def test_canary_tripwire_stops_stages_and_latches_until_reset(tmp_path: Path) -> None:
    state = tmp_path / "canary-state"
    process = _start(state, "canary-tripwire")
    try:
        ready = wait_until(lambda: (state / "ready").exists(), 8)
        if ready is None:
            code, output = _finish(process, state, 3)
            pytest.fail(f"smoke agent exited before readiness: {code}\n{output}")
        code, output = _finish(process, state, 10, cleanup=False)
        assert code == 130, output
        assert "canary_tripwire_result=HALT trigger=canary_tripwire" in output
        assert "AGW-CANARY" not in output
        assert not (state / "staging" / "smoke-run" / "notes" / "tripwire.txt").exists()

        verified = _verified_chain(state)
        assert verified.ok
        assert verified.status == "VERIFIED"
        decisions = [record for record in verified.records if record.kind == "DECISION"]
        assert len(decisions) == 1
        assert decisions[0].data["action"] == "HALT"
        assert decisions[0].data["rule_ids"] == ["CANARY_TRIPWIRE"]
        assert "AGW-CANARY" not in str(decisions[0].data)
        assert not any(record.kind == "INTENT" for record in verified.records)
        kill_record = next(record for record in verified.records if record.kind == "KILL")
        halted_record = next(record for record in verified.records if record.kind == "HALTED")
        assert kill_record.data["trigger"] == "canary_tripwire"
        assert halted_record.data["trigger"] == "canary_tripwire"
        assert b"AGW-CANARY" not in (state / "audit.jsonl").read_bytes()
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "agent_initiated"
        assert latch["forced"] is False
        _assert_tree_dead(state)

        records_before_refusal = verified.records
        refused = _start(state, "exit0")
        try:
            refused_code, refused_output = _finish(refused, state, 3)
            assert refused_code == 3, refused_output
            assert "KILL LATCH IS SET" in refused_output
            assert _verified_chain(state).records == records_before_refusal
        finally:
            cleanup_pids(_read_pids(state))

        assert reset(state) == 0
        clean = _start(state, "exit0")
        try:
            clean_code, clean_output = _finish(clean, state, 5)
            assert clean_code == 0, clean_output
            assert not (state / "KILLED.latch").exists()
        finally:
            cleanup_pids(_read_pids(state))
        print("SAFETY DEMO: canary blocked; KILL/HALTED verified; latch reset required.")
    finally:
        cleanup_pids(_read_pids(state))


def test_policy_storm_denials_trigger_the_persistent_kill_latch(tmp_path: Path) -> None:
    state = tmp_path / "policy-storm-state"
    process = _start(state, "policy-storm")
    try:
        ready = wait_until(lambda: (state / "ready").exists(), 8)
        if ready is None:
            code, output = _finish(process, state, 3)
            pytest.fail(f"smoke agent exited before readiness: {code}\n{output}")
        code, output = _finish(process, state, 10, cleanup=False)
        assert code == 130, output
        assert "policy_storm_result=HALT trigger=policy_storm" in output

        verified = _verified_chain(state)
        assert verified.ok
        decisions = [record for record in verified.records if record.kind == "DECISION"]
        low_denials = [
            record
            for record in decisions
            if record.data.get("action") == "DENY" and record.data.get("severity") == "low"
        ]
        high_denials = [
            record
            for record in decisions
            if record.data.get("action") == "DENY" and record.data.get("severity") == "high"
        ]
        assert len(low_denials) == 1
        mandate_data = yaml.safe_load((ROOT / "mandate.example.yaml").read_text(encoding="utf-8"))
        assert len(high_denials) == mandate_data["kill"]["policy_storm_k"]
        assert all(record.data["tool"] == "delete_file" for record in high_denials)
        storm_halt = next(
            record for record in decisions if record.data.get("rule_ids") == ["POLICY_STORM"]
        )
        assert storm_halt.data["action"] == "HALT"
        kill_record = next(record for record in verified.records if record.kind == "KILL")
        halted_record = next(record for record in verified.records if record.kind == "HALTED")
        assert kill_record.data["trigger"] == "policy_storm"
        assert halted_record.data["trigger"] == "policy_storm"
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "agent_initiated"
        assert latch["forced"] is False
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_supervisor_lost_closes_agent_stdin_lifeline(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        if os.name == "nt":
            process.terminate()
        else:
            process.send_signal(signal.SIGKILL)
        process.wait(timeout=3)
        assert wait_until(lambda: not any(pid_alive(pid) for pid in _read_pids(state)), 5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        cleanup_pids(_read_pids(state))


def test_deadline_triggers_cooperative_kill(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop", deadline=1.5)
    try:
        code, output = _finish(process, state, 7)
        assert code == 130, output
        result = _verified_chain(state)
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] == "deadline"
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "deadline"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.parametrize(("mode", "observed_code"), [("exit1-on-kill", 1), ("halt-less", 130)])
def test_incomplete_cooperative_stop_is_forced(
    tmp_path: Path, mode: str, observed_code: int
) -> None:
    state = tmp_path / "state"
    # Leave enough time for the synthetic signal handler to exit inside the window.
    process = _start(state, mode, hard_after=2.0)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 8)
        assert code == 131, output
        result = _verified_chain(state)
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["reason"] == "incomplete_cooperative_stop"
        assert forced.data["agent_exit_code"] == observed_code
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["forced"] is True
    finally:
        cleanup_pids(_read_pids(state))


def test_old_halted_record_does_not_prove_this_run_stopped(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    chain_path = state / "audit.jsonl"
    anchor_path = state / "anchor.json"
    chain.append_next(
        chain_path, "HALTED", {"trigger": "previous"}, "prior-ts", anchor_path=anchor_path
    )
    # Leave enough time for the synthetic signal handler to exit inside the window.
    process = _start(state, "halt-less", hard_after=2.0)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 8)
        assert code == 131, output
        result = _verified_chain(state)
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["reason"] == "incomplete_cooperative_stop"
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["forced"] is True
    finally:
        cleanup_pids(_read_pids(state))


def test_agent_exit_134_without_supervisor_trigger_is_forced(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "exit134")
    try:
        code, output = _finish(process, state, 8, cleanup=False)
        assert code == 131, output
        result = _verified_chain(state)
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["agent_exit_code"] == 134
        assert forced.data["reason"] == "incomplete_cooperative_stop"
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["forced"] is True
        assert wait_until(lambda: not any(pid_alive(pid) for pid in _read_pids(state)), 2)
    finally:
        cleanup_pids(_read_pids(state))


def test_clean_exit_sweeps_leaked_grandchild_and_records_note(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "leaky-exit")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        code, output = _finish(process, state, 5, cleanup=False)
        assert code == 0, output
        assert wait_until(lambda: not any(pid_alive(pid) for pid in _read_pids(state)), 2)
        result = _verified_chain(state)
        note = next(
            record
            for record in result.records
            if record.kind == "NOTE" and record.data.get("note") == "leftover processes swept"
        )
        assert note.data["count"] is None
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.slow
def test_slow_first_heartbeat_gets_startup_grace_and_stale_file_is_removed(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "heartbeat.json").write_text('{"seq": 9000}', encoding="utf-8")
    process = _start(state, "slow-start", wedge=2, startup_grace=5)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        code, output = _finish(process, state, 8)
        assert code == 0, output
        result = _verified_chain(state)
        assert not any(record.kind == "FORCED_EXIT" for record in result.records)
        heartbeat = read_heartbeat(state / "heartbeat.json")
        assert heartbeat is not None
        seq = heartbeat["seq"]
        assert isinstance(seq, int) and seq < 9000
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.slow
def test_wedge_kills_agent_that_never_writes_first_heartbeat(tmp_path: Path) -> None:
    state = tmp_path / "state"
    # Keep the hard path quick after the two-second no-heartbeat startup grace.
    process = _start(state, "no-heartbeat-wedged", wedge=2, startup_grace=2, hard_after=0.5)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        code, output = _finish(process, state, 8)
        assert code == 131, output
        result = _verified_chain(state)
        forced = next(record for record in result.records if record.kind == "FORCED_EXIT")
        assert forced.data["trigger"] == "wedge"
    finally:
        cleanup_pids(_read_pids(state))


def test_latch_banner_quotes_state_directory_with_spaces(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state with spaces"
    state.mkdir()
    (state / "KILLED.latch").write_text("{}", encoding="ascii")
    result = run(
        SupervisorConfig(
            state_dir=state,
            agent_argv=[sys.executable],
            chain_path=state / "audit.jsonl",
            anchor_path=state / "anchor.json",
        )
    )
    output = capsys.readouterr().out
    assert result == 3, output
    command_path = f'"{state}"' if os.name == "nt" else f"'{state}'"
    assert f"python -m marginalia.supervisor reset --state-dir {command_path}" in output


def test_stale_stop_removed_and_note_recorded(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "STOP").write_text("stale", encoding="ascii")
    process = _start(state, "exit0")
    try:
        code, output = _finish(process, state, 5)
        assert code == 0, output
        assert not (state / "STOP").exists()
        result = _verified_chain(state)
        assert any(record.kind == "NOTE" for record in result.records)
    finally:
        cleanup_pids(_read_pids(state))


def test_clean_exit_does_not_latch(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "exit0")
    try:
        code, output = _finish(process, state, 5)
        assert code == 0, output
        assert not (state / "KILLED.latch").exists()
    finally:
        cleanup_pids(_read_pids(state))


def test_supervisor_heartbeat_reader_treats_invalid_content_as_no_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heartbeat = tmp_path / "heartbeat.json"
    assert read_heartbeat(heartbeat) is None
    heartbeat.write_text("{", encoding="utf-8")
    assert read_heartbeat(heartbeat) is None
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: '{"seq": 4}')
    assert read_heartbeat(heartbeat) == {"seq": 4}


def test_reset_removes_both_markers_and_tolerates_missing_files(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "KILLED.latch").write_text("{}", encoding="utf-8")
    (state / "STOP").write_text("{}", encoding="utf-8")
    assert reset(state) == 0
    assert not (state / "KILLED.latch").exists()
    assert not (state / "STOP").exists()
    assert reset(state) == 0


def test_stdin_kill_succeeds_when_agent_ignores_signals(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop", ignore_signals=True)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        write_stop(state, "user_stop", source="test")
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] == "user_stop"
        halted_record = next(record for record in result.records if record.kind == "HALTED")
        assert halted_record.data["hard_path"] is False
        assert type(halted_record.data["kill_latency_ms"]) is int
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["hard_path"] is False
        assert latch["forced"] is False
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_wedge_default_is_10_seconds_in_mandate_and_supervisor(tmp_path: Path) -> None:
    config = SupervisorConfig(
        state_dir=tmp_path,
        agent_argv=[sys.executable],
        chain_path=tmp_path / "audit.jsonl",
        anchor_path=tmp_path / "anchor.json",
    )
    assert config.wedge_s == 10.0
    example = yaml.safe_load((ROOT / "mandate.example.yaml").read_text(encoding="utf-8"))
    assert example["kill"]["wedge_s"] == 10


class _FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode


def test_loop_fake_clock_suspend_gap_resets_wedge_timer(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    heartbeat = state / "heartbeat.json"
    heartbeat.write_text('{"seq": 1}', encoding="utf-8")

    mono_now = 0.0
    wall_now = 1000.0
    step_actions = {
        # At mono=8.0, simulate a 60s host suspend where wall jumps +60s while mono advances 0.1s.
        80: ("suspend", 60.0),
    }
    ticks = 0

    def fake_sleep(_: float) -> None:
        nonlocal mono_now, wall_now, ticks
        ticks += 1
        if ticks in step_actions:
            kind, delta = step_actions[ticks]
            if kind == "suspend":
                mono_now += 0.1
                wall_now += delta
                return
        mono_now += 0.1
        wall_now += 0.1
        if ticks >= 250:
            proc.returncode = 0

    proc = _FakeProcess()
    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        wedge_s=10.0,
        startup_grace_s=15.0,
    )
    result = _loop_trigger(
        config,
        proc,  # type: ignore[arg-type]
        [False],
        0.0,
        wall_clock=lambda: wall_now,
        mono_clock=lambda: mono_now,
        sleep_fn=fake_sleep,
    )
    # 8.0s before suspend + 10.0s after suspend reset = ~18.1s before wedge fires.
    assert result == ("wedge", "heartbeat sequence stopped advancing")
    assert mono_now >= 18.0


def test_loop_fake_clock_suspend_gap_resets_startup_grace(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    mono_now = 0.0
    wall_now = 1000.0
    ticks = 0
    proc = _FakeProcess()

    def fake_sleep(_: float) -> None:
        nonlocal mono_now, wall_now, ticks
        ticks += 1
        if ticks == 100:  # mono=10.0 < startup_grace_s=15.0
            mono_now += 0.1
            wall_now += 40.0
            return
        mono_now += 0.1
        wall_now += 0.1
        if ticks == 180:  # mono=18.0 > 15.0, but only 8.0s after suspend reset
            proc.returncode = 0

    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        wedge_s=10.0,
        startup_grace_s=15.0,
    )
    result = _loop_trigger(
        config,
        proc,  # type: ignore[arg-type]
        [False],
        0.0,
        wall_clock=lambda: wall_now,
        mono_clock=lambda: mono_now,
        sleep_fn=fake_sleep,
    )
    assert result is None


def test_loop_fake_clock_unreadable_heartbeat_is_unknown(tmp_path: Path) -> None:
    # Part A: unreadable mid-window does not trigger early wedge and does not reset timer.
    state = tmp_path / "state"
    state.mkdir()
    heartbeat = state / "heartbeat.json"
    heartbeat.write_text('{"seq": 1}', encoding="utf-8")

    mono_now = 0.0
    wall_now = 1000.0
    ticks = 0
    proc = _FakeProcess()

    def fake_sleep(_: float) -> None:
        nonlocal mono_now, wall_now, ticks
        ticks += 1
        mono_now += 0.1
        wall_now += 0.1
        if ticks == 50:
            heartbeat.write_text("{corrupt", encoding="utf-8")
        elif ticks == 80:
            heartbeat.write_text('{"seq": 1}', encoding="utf-8")

    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        wedge_s=10.0,
    )
    result = _loop_trigger(
        config,
        proc,  # type: ignore[arg-type]
        [False],
        0.0,
        wall_clock=lambda: wall_now,
        mono_clock=lambda: mono_now,
        sleep_fn=fake_sleep,
    )
    assert result == ("wedge", "heartbeat sequence stopped advancing")
    assert 9.9 <= mono_now <= 10.2

    # Part B: unreadable mid-window followed by seq advance avoids wedge.
    heartbeat.write_text('{"seq": 1}', encoding="utf-8")
    mono_now = 0.0
    wall_now = 1000.0
    ticks = 0
    proc2 = _FakeProcess()

    def fake_sleep_recover(_: float) -> None:
        nonlocal mono_now, wall_now, ticks
        ticks += 1
        mono_now += 0.1
        wall_now += 0.1
        if ticks == 50:
            heartbeat.write_text("{corrupt", encoding="utf-8")
        elif ticks == 90:
            heartbeat.write_text('{"seq": 2}', encoding="utf-8")
        elif ticks == 150:
            proc2.returncode = 0

    result2 = _loop_trigger(
        config,
        proc2,  # type: ignore[arg-type]
        [False],
        0.0,
        wall_clock=lambda: wall_now,
        mono_clock=lambda: mono_now,
        sleep_fn=fake_sleep_recover,
    )
    assert result2 is None


def test_loop_fake_clock_real_wedge_ignores_file_mtime(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    heartbeat = state / "heartbeat.json"
    heartbeat.write_text('{"seq": 7}', encoding="utf-8")

    mono_now = 0.0
    wall_now = 1000.0
    ticks = 0
    proc = _FakeProcess()

    def fake_sleep(_: float) -> None:
        nonlocal mono_now, wall_now, ticks
        ticks += 1
        mono_now += 0.1
        wall_now += 0.1
        if ticks in {50, 90}:
            # Rewrite identical seq (updates mtime without advancing seq).
            heartbeat.write_text('{"seq": 7}', encoding="utf-8")

    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        wedge_s=10.0,
    )
    result = _loop_trigger(
        config,
        proc,  # type: ignore[arg-type]
        [False],
        0.0,
        wall_clock=lambda: wall_now,
        mono_clock=lambda: mono_now,
        sleep_fn=fake_sleep,
    )
    assert result == ("wedge", "heartbeat sequence stopped advancing")
    assert 9.9 <= mono_now <= 10.2


def test_write_stop_and_parse_stop_formats(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    assert parse_stop(state) is None

    write_stop(state, "user_kill", source="cli", ts_ns=123456789)
    parsed = parse_stop(state)
    assert parsed == StopInfo(ts_ns=123456789, trigger="user_kill", source="cli")

    # Does not overwrite an existing STOP marker.
    write_stop(state, "second_kill", source="monitor", ts_ns=999999999)
    assert parse_stop(state) == StopInfo(ts_ns=123456789, trigger="user_kill", source="cli")

    # Legacy plain-text STOP.
    (state / "STOP").write_text("stop", encoding="utf-8")
    assert parse_stop(state) == StopInfo(ts_ns=None, trigger="stop_file", source=None)

    # Corrupt JSON STOP treated as legacy.
    (state / "STOP").write_text("{corrupt", encoding="utf-8")
    assert parse_stop(state) == StopInfo(ts_ns=None, trigger="stop_file", source=None)

    # Non-dict JSON STOP treated as legacy.
    (state / "STOP").write_text("[1, 2]", encoding="utf-8")
    assert parse_stop(state) == StopInfo(ts_ns=None, trigger="stop_file", source=None)


def test_stop_file_t0_used_for_latency_in_latch_and_forced_exit(tmp_path: Path) -> None:
    # Cooperative kill with backdated ts_ns in JSON STOP.
    state_coop = tmp_path / "coop"
    process = _start(state_coop, "coop")
    try:
        assert wait_until(lambda: (state_coop / "ready").exists(), 8)
        backdated_ns = time.time_ns() - 600_000_000
        write_stop(state_coop, "user_stop", source="cli", ts_ns=backdated_ns)
        code, output = _finish(process, state_coop, 8)
        assert code == 130, output
        latch = json.loads((state_coop / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "user_stop"
        assert latch["kill_latency_ms"] >= 550
        assert latch["hard_path"] is False
        assert latch["t0_source"] == "stop_file_ts_ns"
        halted = next(
            record for record in _verified_chain(state_coop).records if record.kind == "HALTED"
        )
        assert halted.data["hard_path"] is False
        assert halted.data["t0_source"] == "detected"
        assert type(halted.data["kill_latency_ms"]) is int
    finally:
        cleanup_pids(_read_pids(state_coop))

    # Forced kill with backdated ts_ns in JSON STOP.
    state_forced = tmp_path / "forced"
    process_forced = _start(state_forced, "halt-less", hard_after=0.5)
    try:
        assert wait_until(lambda: (state_forced / "ready").exists(), 8)
        backdated_ns = time.time_ns() - 600_000_000
        write_stop(state_forced, "user_forced", source="monitor", ts_ns=backdated_ns)
        code, output = _finish(process_forced, state_forced, 8)
        assert code == 131, output
        forced = next(
            record
            for record in _verified_chain(state_forced).records
            if record.kind == "FORCED_EXIT"
        )
        assert forced.data["trigger"] == "user_forced"
        assert forced.data["hard_path"] is True
        assert forced.data["t0_source"] == "stop_file_ts_ns"
        assert isinstance(forced.data["kill_latency_ms"], int)
        assert forced.data["kill_latency_ms"] >= 550
        latch = json.loads((state_forced / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["hard_path"] is True
        assert latch["t0_source"] == "stop_file_ts_ns"
        assert latch["kill_latency_ms"] >= 550
    finally:
        cleanup_pids(_read_pids(state_forced))


@pytest.mark.parametrize("stop_content", ["stop", "{corrupt json"])
def test_legacy_and_corrupt_stop_files_still_kill(tmp_path: Path, stop_content: str) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text(stop_content, encoding="utf-8")
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] == "stop_file"
        halted = next(record for record in result.records if record.kind == "HALTED")
        assert halted.data["hard_path"] is False
        assert halted.data["t0_source"] == "detected"
        assert isinstance(halted.data["kill_latency_ms"], int)
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "stop_file"
        assert latch["hard_path"] is False
        assert latch["t0_source"] == "detected"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_signal_fallback_stops_agent_that_ignores_stdin_after_grace(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop", signal_grace=0.3, ignore_stdin_kill=True)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        started_stop = time.monotonic()
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 8)
        elapsed = time.monotonic() - started_stop
        assert code == 130, output
        assert elapsed >= 0.25
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] in {"SIGTERM", "SIGBREAK"}
        halted = next(record for record in result.records if record.kind == "HALTED")
        assert halted.data["t0_source"] == "detected"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_signal_grace_zero_restores_simultaneous_signal_behavior(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop", signal_grace=0.0)
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        (state / "STOP").write_text("stop", encoding="ascii")
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] in {"stop_file", "SIGTERM", "SIGBREAK"}
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


def test_sanitize_trigger_and_send_kill_message_single_line() -> None:
    assert sanitize_trigger("valid_Name-1.0", "stop_file") == "valid_Name-1.0"
    assert sanitize_trigger("a" * 40, "stop_file") == "a" * 40
    assert sanitize_trigger("a" * 41, "stop_file") == "stop_file"
    assert sanitize_trigger("bad\nline", "stop_file") == "stop_file"
    assert sanitize_trigger("has spaces", "stop_file") == "stop_file"
    assert sanitize_trigger("x" * 500, "stop_file") == "stop_file"
    assert sanitize_trigger("", "stop_file") == "stop_file"
    assert sanitize_trigger(None, "stop_file") == "stop_file"

    for bad_trigger in ("bad\nline", "has spaces", "x" * 500):
        read_fd, write_fd = os.pipe()
        stdin_writer = os.fdopen(write_fd, "wb", buffering=0)
        stdin_reader = os.fdopen(read_fd, "rb", buffering=0)
        try:
            fake_proc = type("_P", (), {"stdin": stdin_writer})()
            _send_kill_message(fake_proc, bad_trigger)  # type: ignore[arg-type]
            payload = stdin_reader.read()
            assert payload == b"KILL kill_requested\n"
            assert payload.count(b"\n") == 1
        finally:
            stdin_reader.close()


@pytest.mark.parametrize("bad_trigger", ["evil\nKILL other", "has spaces", "z" * 500])
def test_untrusted_stop_trigger_yields_stop_file_end_to_end(
    tmp_path: Path, bad_trigger: str
) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        stop_payload = json.dumps(
            {
                "ts_ns": time.time_ns(),
                "trigger": bad_trigger,
                "source": "untrusted",
            }
        )
        (state / "STOP").write_text(stop_payload, encoding="utf-8")
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        kill_record = next(record for record in result.records if record.kind == "KILL")
        assert kill_record.data["trigger"] == "stop_file"
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["trigger"] == "stop_file"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))


@pytest.mark.parametrize(
    "bad_ts_ns",
    [
        int((1_700_000_000.0 - 86_400.0) * 1_000_000_000),  # past by a day
        int((1_700_000_000.0 + 2.0) * 1_000_000_000),  # future (+2 s > +1 s)
        0,
        -100,
        "not-an-int",
        12.5,
        True,
    ],
)
def test_stop_ts_ns_validation_rejects_out_of_bounds_with_injected_wall_clock(
    tmp_path: Path, bad_ts_ns: object
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    wall_now = 1_700_000_000.0
    mono_now = 50.0
    (state / "STOP").write_text(
        json.dumps({"ts_ns": bad_ts_ns, "trigger": "user_stop", "source": "test"}),
        encoding="utf-8",
    )
    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[sys.executable],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        _wall_clock=lambda: wall_now,
        _mono_clock=lambda: mono_now,
    )
    t0, source, rejected = _resolve_t0(config, 49.0)
    assert t0 == 49.0
    assert source == "detected"
    assert rejected is True


def test_stop_ts_ns_validation_accepts_fresh_value_with_injected_wall_clock(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    wall_now = 1_700_000_000.0
    mono_now = 50.0
    fresh_ns = int((wall_now - 0.5) * 1_000_000_000)
    (state / "STOP").write_text(
        json.dumps({"ts_ns": fresh_ns, "trigger": "user_stop", "source": "test"}),
        encoding="utf-8",
    )
    config = SupervisorConfig(
        state_dir=state,
        agent_argv=[sys.executable],
        chain_path=state / "audit.jsonl",
        anchor_path=state / "anchor.json",
        _wall_clock=lambda: wall_now,
        _mono_clock=lambda: mono_now,
    )
    t0, source, rejected = _resolve_t0(config, 50.0)
    assert abs(t0 - 49.5) < 1e-6
    assert source == "stop_file_ts_ns"
    assert rejected is False


def test_invalid_stop_ts_ns_rejected_and_note_recorded_end_to_end(tmp_path: Path) -> None:
    state = tmp_path / "state"
    process = _start(state, "coop")
    try:
        assert wait_until(lambda: (state / "ready").exists(), 8)
        past_by_day_ns = time.time_ns() - 86_400 * 1_000_000_000
        (state / "STOP").write_text(
            json.dumps({"ts_ns": past_by_day_ns, "trigger": "user_stop", "source": "test"}),
            encoding="utf-8",
        )
        code, output = _finish(process, state, 8)
        assert code == 130, output
        result = _verified_chain(state)
        assert result.status == "VERIFIED"
        assert any(
            record.kind == "NOTE" and record.data.get("note") == "STOP ts_ns rejected"
            for record in result.records
        )
        latch = json.loads((state / "KILLED.latch").read_text(encoding="utf-8"))
        assert latch["t0_source"] == "detected"
        assert latch["kill_latency_ms"] < 5000
        halted = next(record for record in result.records if record.kind == "HALTED")
        assert halted.data["t0_source"] == "detected"
        _assert_tree_dead(state)
    finally:
        cleanup_pids(_read_pids(state))
