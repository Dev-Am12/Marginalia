"""CLI and launcher tests covering run, kill, reset, verify, explain, and tamper detection."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, cast

import pytest

from marginalia.__main__ import main as cli_main
from marginalia.audit import chain
from marginalia.audit.log import AuditLog, EventKind
from marginalia.cli.kill import run_kill
from marginalia.launcher.render import format_status_line, sanitize_terminal_text
from marginalia.launcher.run import _supervisor_popen_kwargs, run_launcher
from tests.support.agent_fixtures import (
    REPO_ROOT,
    populate_agent_workspace,
    prerecord_syllabus_cassette,
)


def _mandate_path() -> Path:
    return REPO_ROOT / "mandate.example.yaml"


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _prepare_replay_root(run_root: Path, scratch_dir: Path) -> tuple[Path, Path, Path]:
    workspace = run_root / "workspace"
    cassettes = run_root / "fixtures" / "cassettes"
    state_dir = run_root / "state"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=scratch_dir,
    )
    return workspace, state_dir, mandate_path


def _find_run_dir(state_dir: Path) -> Path:
    runs_dir = state_dir / "runs"
    run_dirs = sorted(path for path in runs_dir.iterdir() if path.is_dir())
    assert len(run_dirs) == 1
    return run_dirs[0]


def test_supervised_once_run_verify_tamper_and_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_root = tmp_path / "once_root"
    workspace, state_dir, mandate_path = _prepare_replay_root(run_root, tmp_path / "rec")
    monkeypatch.chdir(run_root)

    exit_code = cli_main(
        [
            "run",
            "--workspace",
            str(workspace),
            "--llm-mode",
            "replay",
            "--as-of",
            "2026-10-01",
            "--mandate",
            str(mandate_path),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ]
    )
    assert exit_code == 0

    run_dir = _find_run_dir(state_dir)
    chain_path = run_dir / "audit.jsonl"
    anchor_path = run_dir / "anchor.json"
    staging_run = run_root / "staging" / run_dir.name
    assert chain_path.is_file()
    assert anchor_path.is_file()
    assert (staging_run / "plan" / "plan-001.ics").is_file()

    summary_out = capsys.readouterr().out
    assert f"run_id={run_dir.name}" in summary_out
    assert "chain_head=" in summary_out

    verified_info = chain.verify(chain_path, anchor_path=anchor_path)
    assert verified_info.ok

    # 1. verify returns VERIFIED and --expect-head matches.
    capsys.readouterr()
    assert cli_main(["verify", str(chain_path), "--expect-head", verified_info.head]) == 0
    verify_out = capsys.readouterr().out
    assert verify_out.startswith("VERIFIED ")
    assert f"records={len(verified_info.records)}" in verify_out
    assert f"head={verified_info.head}" in verify_out

    # --expect-head mismatch returns FAILED with exit 1.
    assert cli_main(["verify", str(chain_path), "--expect-head", "0" * 64]) == 1
    mismatch_out = capsys.readouterr().out
    assert mismatch_out.startswith("FAILED:")
    assert "HEAD_MISMATCH" in mismatch_out

    # 2. Flipping one byte in the chain makes verify return FAILED with exit 1.
    tampered_chain = tmp_path / "tampered.jsonl"
    raw_bytes = bytearray(chain_path.read_bytes())
    target_idx = raw_bytes.index(b"RUN_START")
    raw_bytes[target_idx] = ord("X") if raw_bytes[target_idx] != ord("X") else ord("Y")
    tampered_chain.write_bytes(bytes(raw_bytes))

    assert cli_main(["verify", str(tampered_chain), "--anchor", str(anchor_path)]) == 1
    tamper_out = capsys.readouterr().out
    assert tamper_out.startswith("FAILED:")

    # 3. Truncating the last record is caught through the anchor.
    truncated_chain = tmp_path / "truncated.jsonl"
    lines = chain_path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert len(lines) >= 2
    truncated_chain.write_text("".join(lines[:-1]), encoding="utf-8")

    assert cli_main(["verify", str(truncated_chain), "--anchor", str(anchor_path)]) == 1
    truncated_out = capsys.readouterr().out
    assert truncated_out.startswith("FAILED:")
    assert "TAIL_TRUNCATED" in truncated_out


def test_explain_strips_hostile_control_sequences_and_formats_summary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chain_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.json"
    audit = AuditLog(chain_path, anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": "run-explain-1", "llm_mode": "replay"})
    audit.append(
        EventKind.DECISION,
        {
            "action": "DENY",
            "rule_ids": ["M4-PATH"],
            "reason": "\x1b[31mblocked\x1b[0m",
            "call_id": "call-deny-12345678",
            "item_id": "item-1",
            "tool": "stage_note",
        },
    )
    audit.append(
        EventKind.DECISION,
        {
            "action": "DEFER",
            "rule_ids": ["M3-ORIGIN"],
            "reason": "needs human review",
            "call_id": "call-defe-87654321",
            "item_id": "item-1",
            "tool": "stage_report",
        },
    )
    audit.intent("call-ok-99887766", "ingest_file", {"path": "official/syllabus.txt"})
    audit.outcome("call-ok-99887766", "ok", {})

    long_hostile = "\x1b]0;FAKE_TITLE\x07\x1b[2J\x9b31m" + "Line1\r\nLine2\t\x00\x07" + "A" * 160
    audit.append(EventKind.NOTE, {"note": long_hostile})

    audit.intent("call-canc-55443322", "extract_deadlines", {})
    audit.append(
        EventKind.KILL,
        {"trigger": "cli", "reason": "STOP file present", "in_flight": ["call-canc-55443322"]},
    )
    audit.cancelled("call-canc-55443322", {"elapsed_ms": 42})
    audit.append(
        EventKind.HALTED,
        {
            "trigger": "cli",
            "reason": "STOP file present",
            "kill_latency_ms": 88,
            "t0_source": "stop_file_ts_ns",
            "hard_path": False,
        },
    )

    capsys.readouterr()
    assert cli_main(["explain", str(chain_path)]) == 0
    output = capsys.readouterr().out

    # Zero C0/C1 control chars (except \n formatting from explain lines).
    non_newline_controls = [
        ch
        for ch in output
        if ch != "\n" and (ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) <= 0x9F)
    ]
    assert non_newline_controls == []
    assert "\x1b" not in output
    assert "FAKE_TITLE" not in output
    assert "\x9b" not in output
    assert "A" * 121 not in output

    # Blank line before and after KILL and HALTED.
    assert re.search(r"\n\n[^\n]*\bKILL\b[^\n]*\n\n", output)
    assert re.search(r"\n\n[^\n]*\bHALTED\b[^\n]*\n\n", output)

    assert "call=call-ok-" in output
    assert "M4-PATH" in output
    assert "Summary:" in output
    assert "run_id: run-explain-1" in output
    assert "llm_mode: replay" in output
    assert "INTENT: 2" in output
    assert "OUTCOME: 1" in output
    assert "DENY: 1" in output
    assert "DEFER: 1" in output
    assert "ended: HALTED cooperative" in output
    assert "kill_trigger: cli" in output
    assert "kill_latency_ms: 88" in output
    assert "t0_source: stop_file_ts_ns" in output
    assert "CANCELLED: 1" in output


def test_kill_stops_watch_run_and_latch_refuses_until_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_root = tmp_path / "watch_cli_root"
    workspace, state_dir, mandate_path = _prepare_replay_root(run_root, tmp_path / "rec")
    monkeypatch.chdir(run_root)

    run_codes: list[int] = []

    def run_watch_worker() -> None:
        code = cli_main(
            [
                "run",
                "--workspace",
                str(workspace),
                "--watch",
                "--llm-mode",
                "replay",
                "--as-of",
                "2026-10-01",
                "--mandate",
                str(mandate_path),
                "--state-dir",
                str(state_dir),
                "--no-tui",
            ]
        )
        run_codes.append(code)

    worker = threading.Thread(target=run_watch_worker, name="test-watch-launcher")
    worker.start()

    try:
        assert _wait_until(lambda: (state_dir / "heartbeat.json").is_file(), timeout_s=10.0)
        run_dir = _find_run_dir(state_dir)
        chain_path = run_dir / "audit.jsonl"
        assert _wait_until(
            lambda: chain_path.is_file() and len(chain.verify(chain_path).records) >= 2,
            timeout_s=10.0,
        )

        capsys.readouterr()
        kill_code = cli_main(["kill", "--state-dir", str(state_dir), "--source", "operator_panel"])
        kill_out = capsys.readouterr().out
        assert kill_code == 0
        assert "kill requested at " in kill_out
        assert "; waiting" in kill_out
        assert "trigger=cli" in kill_out
        assert "forced=no" in kill_out
        assert "kill_latency_ms=" in kill_out
        assert "t0_source=" in kill_out
        assert "hard_path=False" in kill_out

        stop_payload = json.loads((state_dir / "STOP").read_text(encoding="utf-8"))
        assert stop_payload["trigger"] == "cli"
        assert stop_payload["source"] == "operator_panel"
    finally:
        worker.join(timeout=15.0)
        assert not worker.is_alive()

    assert run_codes == [130]

    # Verify the killed watch run's audit log is valid and explains cleanly.
    run_dir = _find_run_dir(state_dir)
    capsys.readouterr()
    assert cli_main(["verify", str(run_dir / "audit.jsonl")]) == 0
    assert cli_main(["explain", str(run_dir / "audit.jsonl")]) == 0
    explain_out = capsys.readouterr().out
    assert "ended: HALTED cooperative" in explain_out
    assert "kill_trigger: cli" in explain_out

    # Second run refuses while KILLED.latch exists -> exit 3 with reset banner.
    capsys.readouterr()
    refused_code = cli_main(
        [
            "run",
            "--workspace",
            str(workspace),
            "--mandate",
            str(mandate_path),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ]
    )
    refused_out = capsys.readouterr().out
    assert refused_code == 3
    assert "KILLED" in refused_out or "KILL LATCH" in refused_out
    assert "marginalia reset --state-dir" in refused_out

    # Reset clears KILLED.latch and STOP, allowing a fresh run to succeed (exit 0).
    capsys.readouterr()
    assert cli_main(["reset", "--state-dir", str(state_dir)]) == 0
    reset_out = capsys.readouterr().out
    assert "KILLED.latch" in reset_out
    assert not (state_dir / "KILLED.latch").exists()
    assert not (state_dir / "STOP").exists()

    second_code = cli_main(
        [
            "run",
            "--workspace",
            str(workspace),
            "--llm-mode",
            "replay",
            "--as-of",
            "2026-10-01",
            "--mandate",
            str(mandate_path),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ]
    )
    assert second_code == 0


def test_run_passes_through_forced_kill_exit_code_131(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify run_launcher passes through supervisor exit code 131 (unit-test fake process)."""

    class FakeSupervisorProcess:
        def __init__(self, code: int) -> None:
            self.returncode = code
            self._polled = False

        def poll(self) -> int | None:
            return self.returncode if self._polled else None

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self._polled = True
            return self.returncode

        def send_signal(self, sig: int) -> None:
            _ = sig

    run_root = tmp_path / "forced_root"
    workspace = run_root / "workspace"
    workspace.mkdir(parents=True)
    state_dir = run_root / "state"
    monkeypatch.chdir(run_root)
    monkeypatch.setattr(
        "marginalia.launcher.run._spawn_supervisor",
        lambda _argv: cast(object, FakeSupervisorProcess(131)),
    )

    code = cli_main(
        [
            "run",
            "--workspace",
            str(workspace),
            "--mandate",
            str(_mandate_path()),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ]
    )
    out = capsys.readouterr().out
    assert code == 131
    assert "exit_code=131" in out


def test_verify_halted_forced_explain_refuses_tampered_and_kill_timeout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Missing chain fails cleanly.
    assert cli_main(["verify", str(tmp_path / "missing.jsonl")]) == 1
    assert cli_main(["explain", str(tmp_path / "missing.jsonl")]) == 1

    # Chain ending with FORCED_EXIT reports VERIFIED (HALTED_FORCED) with exit 0.
    forced_chain = tmp_path / "forced.jsonl"
    forced_anchor = tmp_path / "anchor.json"
    audit = AuditLog(forced_chain, forced_anchor)
    audit.append(EventKind.RUN_START, {"run_id": "forced-1", "llm_mode": "replay"})
    audit.append(
        EventKind.FORCED_EXIT,
        {
            "trigger": "wedge",
            "reason": "heartbeat stopped",
            "kill_latency_ms": 1200,
            "t0_source": "detected",
            "hard_path": True,
        },
    )
    capsys.readouterr()
    assert cli_main(["verify", str(forced_chain)]) == 0
    verify_forced_out = capsys.readouterr().out
    assert verify_forced_out.startswith("VERIFIED (HALTED_FORCED) ")

    assert cli_main(["explain", str(forced_chain)]) == 0
    explain_forced_out = capsys.readouterr().out
    assert "ended: FORCED_EXIT" in explain_forced_out
    assert "kill_trigger: wedge" in explain_forced_out

    # Tampered chain is refused by explain.
    bad_chain = tmp_path / "bad.jsonl"
    bad_chain.write_bytes(forced_chain.read_bytes().replace(b"wedge", b"wxdge"))
    assert cli_main(["explain", str(bad_chain), "--anchor", str(forced_anchor)]) == 1

    # run_kill times out cleanly (exit 1) if no latch appears, sanitizing source.
    empty_state = tmp_path / "empty_state"
    capsys.readouterr()
    assert run_kill(empty_state, source="bad;source!", timeout_s=0.05) == 1
    timeout_out = capsys.readouterr().out
    assert "Timed out waiting for KILLED.latch" in timeout_out
    stop_data = json.loads((empty_state / "STOP").read_text(encoding="utf-8"))
    assert stop_data["trigger"] == "cli"
    assert stop_data["source"] == "cli"


def test_render_status_and_sanitizer_unit_checks(tmp_path: Path) -> None:
    cleaned = sanitize_terminal_text("\x1b]8;;https://evil\x07\x1b[31mHi\x07\x9b0m" + "x" * 150)
    assert "\x1b" not in cleaned
    assert "\x07" not in cleaned
    assert "\x9b" not in cleaned
    assert len(cleaned) == 120

    hb_path = tmp_path / "heartbeat.json"
    chain_path = tmp_path / "audit.jsonl"
    hb_path.write_text(
        json.dumps({"seq": 4, "ts": "2026-10-01T00:00:00Z", "pid": os.getpid()}),
        encoding="utf-8",
    )
    chain.append_next(chain_path, "RUN_START", {"run_id": "r1"}, "2026-10-01T00:00:00Z")
    line = format_status_line("r1", hb_path, chain_path, now_wall=1790812805.0)
    assert "run_id=r1" in line
    assert "hb_seq=4" in line
    assert "hb_age=5.0s" in line
    assert "records=1" in line
    assert "last=RUN_START" in line


def test_run_launcher_forwards_ctrl_c_once_per_press(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSupervisorProc:
        def __init__(self) -> None:
            self.wait_calls = 0
            self.signals: list[int] = []
            self.returncode = 130

        def poll(self) -> int | None:
            return self.returncode if self.wait_calls >= 3 else None

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self.wait_calls += 1
            if self.wait_calls == 1:
                handler = signal.getsignal(signal.SIGINT)
                assert callable(handler)
                handler(signal.SIGINT, None)
                raise subprocess.TimeoutExpired(cmd="supervisor", timeout=0.25)
            if self.wait_calls == 2:
                raise subprocess.TimeoutExpired(cmd="supervisor", timeout=0.25)
            return self.returncode

        def send_signal(self, sig: int) -> None:
            self.signals.append(sig)

    run_root = tmp_path / "ctrl_c_root"
    workspace = run_root / "workspace"
    workspace.mkdir(parents=True)
    state_dir = run_root / "state"
    fake_proc = FakeSupervisorProc()
    monkeypatch.chdir(run_root)
    monkeypatch.setattr(
        "marginalia.launcher.run._spawn_supervisor",
        lambda _argv: cast(object, fake_proc),
    )

    code = run_launcher(
        workspace=workspace,
        mandate_path=_mandate_path(),
        state_dir=state_dir,
        no_tui=True,
    )
    assert code == 130
    assert len(fake_proc.signals) == 1


def test_supervisor_popen_kwargs_and_tui_console_log_redirection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain_win = _supervisor_popen_kwargs(platform="win32")
    assert plain_win["stdin"] == subprocess.DEVNULL
    assert "stdout" not in plain_win
    assert "stderr" not in plain_win
    assert "creationflags" in plain_win

    plain_linux = _supervisor_popen_kwargs(platform="linux")
    assert plain_linux["stdin"] == subprocess.DEVNULL
    assert "stdout" not in plain_linux
    assert "stderr" not in plain_linux
    assert plain_linux["start_new_session"] is True

    sentinel_stream = cast(IO[bytes], object())
    tui_win = _supervisor_popen_kwargs(platform="win32", log_stream=sentinel_stream)
    assert tui_win["stdout"] is sentinel_stream
    assert tui_win["stderr"] == subprocess.STDOUT
    assert "creationflags" in tui_win

    tui_linux = _supervisor_popen_kwargs(platform="linux", log_stream=sentinel_stream)
    assert tui_linux["stdout"] is sentinel_stream
    assert tui_linux["stderr"] == subprocess.STDOUT
    assert tui_linux["start_new_session"] is True

    class FakeProc:
        def __init__(self, code: int = 0) -> None:
            self.returncode = code
            self._done = False

        def poll(self) -> int | None:
            return self.returncode if self._done else None

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self._done = True
            return self.returncode

        def terminate(self) -> None:
            self._done = True

        def kill(self) -> None:
            self._done = True

        def send_signal(self, sig: int) -> None:
            _ = sig

    captured_log_streams: list[IO[bytes] | None] = []

    def fake_spawn_supervisor(
        argv: list[str], *, log_stream: IO[bytes] | None = None
    ) -> subprocess.Popen[bytes]:
        _ = argv
        captured_log_streams.append(log_stream)
        return cast(subprocess.Popen[bytes], FakeProc(0))

    run_root = tmp_path / "tui_log_root"
    workspace = run_root / "workspace"
    workspace.mkdir(parents=True)
    state_dir = run_root / "state"
    monkeypatch.chdir(run_root)
    monkeypatch.setattr("marginalia.launcher.run._spawn_supervisor", fake_spawn_supervisor)
    monkeypatch.setattr(
        "marginalia.launcher.run._spawn_monitor_if_present",
        lambda **_kwargs: cast(subprocess.Popen[bytes], FakeProc(0)),
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    code = run_launcher(
        workspace=workspace,
        mandate_path=_mandate_path(),
        state_dir=state_dir,
        no_tui=False,
    )
    assert code == 0
    assert len(captured_log_streams) == 1
    assert captured_log_streams[0] is not None
    log_files = list((state_dir / "runs").glob("*/console.log"))
    assert len(log_files) == 1

    # Without TUI, no log stream is passed and no console.log is created.
    captured_log_streams.clear()
    code_no_tui = run_launcher(
        workspace=workspace,
        mandate_path=_mandate_path(),
        state_dir=tmp_path / "state_no_tui",
        no_tui=True,
    )
    assert code_no_tui == 0
    assert captured_log_streams == [None]
    assert list((tmp_path / "state_no_tui" / "runs").glob("*/console.log")) == []
