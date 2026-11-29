"""Tests for the read-only Rich terminal monitor, sanitization, resilience, and kill key."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from rich.console import Console

from marginalia.audit.log import AuditLog, EventKind
from marginalia.monitor.__main__ import main as monitor_main
from marginalia.monitor.sanitize import (
    MAX_DISPLAY_CHARS,
    sanitize_rich_text,
    strip_control_and_escapes,
)
from marginalia.monitor.view import (
    HELP_LINE,
    build_renderable,
    collect_snapshot,
    format_plain_status,
    handle_key_press,
    run_monitor,
)


def _ts_offset(now_wall: float, delta_s: float) -> str:
    return (
        datetime.fromtimestamp(now_wall - delta_s, tz=UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _dir_bytes_snapshot(directory: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(directory): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_monitor_hostile_record_sanitized_in_rich_console(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    run_dir = state_dir / "runs" / "run-hostile"
    chain_path = run_dir / "audit.jsonl"
    anchor_path = run_dir / "anchor.json"
    audit = AuditLog(chain_path, anchor_path)
    audit.append(
        EventKind.RUN_START,
        {
            "run_id": "run-hostile",
            "llm_mode": "replay",
            "mandate_hash": "abcdef0123456789",
        },
    )
    hostile_tool = "[bold red]x[/]\x1b[31m\x1b]8;;https://evil.invalid\x07click\x1b]8;;\x07\n"
    hostile_note = "[bold red]x[/]\x1b[2J\x9b31m\r\n" + "Z" * 160
    audit.intent("call-hostile-1", hostile_tool, {"phase": "ingest\n[red]bad[/]"})
    audit.append(EventKind.NOTE, {"note": hostile_note})

    snapshot = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
    )
    console = Console(record=True, width=160, force_terminal=True)
    console.print(build_renderable(snapshot))
    rendered_plain = console.export_text()
    rendered_styled = console.export_text(styles=True)

    # Hostile escape sequences and newlines must not survive as active terminal content.
    assert "\x1b[31m" not in rendered_styled
    assert "\x1b[1;31m" not in rendered_styled
    assert "8;;https://evil.invalid" not in rendered_plain
    assert "\x9b" not in rendered_plain
    assert "Z" * (MAX_DISPLAY_CHARS + 1) not in rendered_plain
    # Markup was escaped, so [bold red]x[/] appears verbatim rather than styled.
    assert "[bold red]x[/]" in rendered_plain
    assert HELP_LINE in rendered_plain
    assert sanitize_rich_text("[red]a[/]", max_len=10) == r"\[red]a\[/]"
    assert len(strip_control_and_escapes("Q" * 200)) == MAX_DISPLAY_CHARS


def test_monitor_health_thresholds_now_table_and_kill_panel(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    chain_path = state_dir / "audit.jsonl"
    anchor_path = state_dir / "anchor.json"
    audit = AuditLog(chain_path, anchor_path)
    audit.append(
        EventKind.RUN_START,
        {"run_id": "run-health", "llm_mode": "record", "mandate_hash": "0123456789abcdef"},
    )
    audit.append(
        EventKind.DECISION,
        {
            "tool": "stage_note",
            "action": "DENY",
            "rule_ids": ["M4"],
            "call_id": "c-deny",
        },
    )
    audit.append(
        EventKind.DECISION,
        {
            "tool": "stage_report",
            "action": "DEFER",
            "rule_ids": ["M3"],
            "call_id": "c-defer",
        },
    )
    for idx in range(12):
        cid = f"c-{idx}"
        audit.intent(cid, "ingest_file", {"phase": "ingest"})
        audit.outcome(cid, "ok", {})

    audit.intent("c-live", "fetch_fulltext", {"phase": "acquire"})

    now_wall = 1_790_812_800.0
    hb_path = state_dir / "heartbeat.json"

    for age_s, expected_health in [(1.0, "HEALTHY"), (4.5, "SLOW"), (8.5, "WEDGE SUSPECTED")]:
        hb_path.write_text(
            json.dumps(
                {
                    "seq": 9,
                    "ts": _ts_offset(now_wall, age_s),
                    "pid": os.getpid(),
                    "progress": 14,
                    "rate_limit_wait": False,
                }
            ),
            encoding="utf-8",
        )
        snap = collect_snapshot(
            state_dir=state_dir,
            chain_path=chain_path,
            anchor_path=anchor_path,
            now_wall=now_wall,
        )
        assert snap.health == expected_health
        assert snap.llm_mode == "RECORD"
        assert snap.mandate_hash_prefix == "0123456789ab"
        assert snap.active_tool == "fetch_fulltext"
        assert snap.active_phase == "acquire"
        assert snap.deny_count == 1
        assert snap.defer_count == 1
        assert len(snap.recent_events) == 12
        assert snap.chain_status == "VERIFIED"
        assert not snap.kill_present

    audit.append(EventKind.KILL, {"trigger": "tui", "reason": "k", "in_flight": ["c-live"]})
    audit.cancelled("c-live", {"elapsed_ms": 50})
    audit.append(
        EventKind.HALTED,
        {
            "trigger": "tui",
            "reason": "k",
            "kill_latency_ms": 95,
            "t0_source": "stop_file_ts_ns",
            "hard_path": False,
        },
    )
    killed_snap = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
        now_wall=now_wall,
    )
    assert killed_snap.kill_present
    assert killed_snap.kill_trigger == "tui"
    assert killed_snap.kill_latency_ms == "95"
    assert killed_snap.kill_t0_source == "stop_file_ts_ns"
    assert killed_snap.cancelled_count == 1
    assert killed_snap.kill_forced == "no"

    console = Console(record=True, width=160)
    console.print(build_renderable(killed_snap))
    text = console.export_text()
    assert "KILL" in text
    assert "trigger=tui" in text
    assert "kill_latency_ms=95" in text
    assert "forced=no" in text


def test_monitor_survives_missing_partial_unreadable_empty_and_replaced_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    chain_path = state_dir / "audit.jsonl"
    anchor_path = state_dir / "anchor.json"

    # 1. Missing heartbeat & missing chain -> waiting, never raises.
    snap_missing = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
        run_id_hint="run-1",
    )
    assert snap_missing.health == "waiting"
    assert snap_missing.chain_status == "waiting"
    assert snap_missing.run_id == "run-1"
    assert "health=waiting" in format_plain_status(snap_missing)

    # 2. Partial heartbeat & empty chain -> waiting, never raises.
    (state_dir / "heartbeat.json").write_text('{"seq": 1, "ts":', encoding="utf-8")
    chain_path.write_text("", encoding="utf-8")
    snap_partial_hb = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
    )
    assert snap_partial_hb.health == "waiting"
    assert snap_partial_hb.record_count == 0

    # 3. Unreadable heartbeat (OSError) & partially written chain tail line.
    audit = AuditLog(chain_path, anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": "run-r", "llm_mode": "replay"})
    with chain_path.open("ab") as fh:
        fh.write(b'{"seq":2,"ts":"2026')  # Unterminated partial line.

    def raise_oserror(_path: Path) -> dict[str, object] | None:
        raise OSError("unreadable heartbeat")

    monkeypatch.setattr("marginalia.monitor.view.read_heartbeat", raise_oserror)
    snap_unreadable = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
    )
    assert snap_unreadable.health == "waiting"
    assert snap_unreadable.record_count == 1
    assert snap_unreadable.run_id == "run-r"

    # 4. Chain file replaced mid-run -> next snapshot reads new chain cleanly.
    replacement = tmp_path / "replacement.jsonl"
    rep_anchor = tmp_path / "rep_anchor.json"
    rep_audit = AuditLog(replacement, rep_anchor)
    rep_audit.append(EventKind.RUN_START, {"run_id": "run-new", "llm_mode": "live"})
    replacement.replace(chain_path)
    rep_anchor.replace(anchor_path)

    snap_replaced = collect_snapshot(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
    )
    assert snap_replaced.run_id == "run-new"
    assert snap_replaced.llm_mode == "LIVE"
    assert snap_replaced.chain_status == "VERIFIED"


def test_monitor_no_write_and_k_handler_writes_stop(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    run_dir = state_dir / "runs" / "r-nowrite"
    chain_path = run_dir / "audit.jsonl"
    anchor_path = run_dir / "anchor.json"
    audit = AuditLog(chain_path, anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": "r-nowrite", "llm_mode": "replay"})
    (state_dir / "heartbeat.json").write_text(
        json.dumps(
            {
                "seq": 2,
                "ts": datetime.fromtimestamp(time.time(), tz=UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z"),
                "pid": os.getpid(),
                "progress": 3,
                "rate_limit_wait": False,
            }
        ),
        encoding="utf-8",
    )

    before = _dir_bytes_snapshot(state_dir)
    console = Console(record=True)
    # Run monitor cleanly for 1 tick in no-live mode via direct call and CLI parser.
    code = run_monitor(
        state_dir=state_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
        no_live=True,
        console=console,
        max_ticks=1,
    )
    assert code == 0
    after = _dir_bytes_snapshot(state_dir)
    assert after == before
    assert "run_id=r-nowrite" in console.export_text()

    # Test 'q' key quits view without writing STOP.
    quit_called = False

    def mark_quit() -> None:
        nonlocal quit_called
        quit_called = True

    assert handle_key_press("q", state_dir=state_dir, on_quit=mark_quit) == "quit"
    assert quit_called
    assert _dir_bytes_snapshot(state_dir) == before

    # Test 'k' key handler writes ONLY state/STOP with trigger="tui", source="monitor".
    kill_notified = False

    def mark_kill() -> None:
        nonlocal kill_notified
        kill_notified = True

    assert (
        handle_key_press(
            "k",
            state_dir=state_dir,
            on_quit=mark_quit,
            on_kill_requested=mark_kill,
        )
        == "kill"
    )
    assert kill_notified
    after_kill = _dir_bytes_snapshot(state_dir)
    assert set(after_kill) - set(before) == {Path("STOP")}
    for existing_rel, content in before.items():
        assert after_kill[existing_rel] == content
    stop_data = json.loads((state_dir / "STOP").read_text(encoding="utf-8"))
    assert stop_data["trigger"] == "tui"
    assert stop_data["source"] == "monitor"

    # CLI entry --help parses monitor flags cleanly without error.
    with pytest.raises(SystemExit) as exc:
        monitor_main(["--help"])
    assert exc.value.code == 0
