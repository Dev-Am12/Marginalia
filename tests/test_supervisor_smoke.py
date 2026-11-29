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

from marginalia.audit import chain
from marginalia.supervisor.core import SupervisorConfig, read_heartbeat, reset, run
from tests.support.procs import cleanup_pids, pid_alive, wait_until

ROOT = Path(__file__).resolve().parents[1]
SMOKE_AGENT = ROOT / "tests" / "support" / "smoke_agent.py"


def _start(
    state: Path,
    mode: str,
    *,
    # Loaded Windows CI needs room for the several fsyncs in cooperative shutdown.
    hard_after: float = 5.0,
    wedge: float = 30.0,
    deadline: float | None = None,
    startup_grace: float = 15.0,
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
        assert kill_record.data["trigger"] in {"SIGTERM", "SIGBREAK"}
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
