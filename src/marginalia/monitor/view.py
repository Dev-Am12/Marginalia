"""Read-only Rich terminal view and non-blocking kill-key handler."""

from __future__ import annotations

import json
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from marginalia.audit import chain
from marginalia.control.heartbeat import read_heartbeat
from marginalia.supervisor.core import write_stop

from .sanitize import sanitize_rich_text, strip_control_and_escapes

HELP_LINE = "[k] kill   [q] quit view   (Ctrl+C also kills)"


@dataclass(frozen=True)
class MonitorSnapshot:
    """Pure read-only snapshot rendered into the terminal view."""

    run_id: str
    llm_mode: str
    mandate_hash_prefix: str
    health: str
    hb_seq: str
    hb_age_text: str
    hb_progress: str
    active_tool: str
    active_phase: str
    latest_decision: str
    intent_count: int
    outcome_count: int
    deny_count: int
    defer_count: int
    cancelled_count: int
    recent_events: tuple[tuple[str, str, str, str], ...]
    chain_head_prefix: str
    record_count: int
    chain_status: str
    kill_present: bool
    kill_trigger: str
    kill_latency_ms: str
    kill_t0_source: str
    kill_forced: str
    latch_present: bool


def _parse_iso_age(ts_value: object, *, now_wall: float) -> float | None:
    if not isinstance(ts_value, str) or not ts_value:
        return None
    normalized = ts_value[:-1] + "+00:00" if ts_value.endswith("Z") else ts_value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return max(0.0, now_wall - parsed.timestamp())


def _read_latch_safe(path: Path) -> dict[str, object] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def collect_snapshot(
    *,
    state_dir: Path,
    chain_path: Path,
    anchor_path: Path | None = None,
    run_id_hint: str | None = None,
    now_wall: float | None = None,
) -> MonitorSnapshot:
    """Safely read heartbeat, audit chain, and latch without modifying any state."""
    now = time.time() if now_wall is None else now_wall

    # Heartbeat state
    try:
        heartbeat = read_heartbeat(state_dir / "heartbeat.json")
    except (OSError, ValueError):
        heartbeat = None
    health = "waiting"
    hb_seq = "-"
    hb_age_text = "-"
    hb_progress = "-"
    if heartbeat is not None:
        seq_val = heartbeat.get("seq")
        prog_val = heartbeat.get("progress")
        age = _parse_iso_age(heartbeat.get("ts"), now_wall=now)
        if type(seq_val) is int and age is not None:
            hb_seq = str(seq_val)
            hb_progress = str(prog_val) if type(prog_val) is int else "-"
            hb_age_text = f"{age:.1f}s"
            if age > 7.0:
                health = "WEDGE SUSPECTED"
            elif age > 3.0:
                health = "SLOW"
            else:
                health = "HEALTHY"

    # Latch state
    latch_path = state_dir / "KILLED.latch"
    latch_data = _read_latch_safe(latch_path)
    latch_present = latch_data is not None

    # Chain state (tolerant verify; catches replace/read races safely)
    records: tuple[chain.Record, ...] = ()
    chain_head_prefix = "-"
    chain_status = "waiting"
    if chain_path.exists():
        resolved_anchor: Path | None = anchor_path
        if resolved_anchor is None:
            candidate = chain_path.with_name("anchor.json")
            resolved_anchor = candidate if candidate.exists() else None
        try:
            verified = chain.verify(chain_path, anchor_path=resolved_anchor)
            records = verified.records
            chain_head_prefix = verified.head[:12]
            if records or resolved_anchor is not None:
                chain_status = "VERIFIED" if verified.ok else "FAILED"
        except (OSError, ValueError):
            chain_status = "waiting"

    run_id = run_id_hint or "waiting"
    llm_mode = "waiting"
    mandate_hash_prefix = "-"
    intent_count = 0
    outcome_count = 0
    deny_count = 0
    defer_count = 0
    cancelled_count = 0
    open_intents: dict[str, tuple[str, str]] = {}
    decision_by_call: dict[str, str] = {}
    latest_decision = "none"

    kill_present = latch_present
    kill_trigger = "pending"
    kill_latency_ms = "pending"
    kill_t0_source = "pending"
    kill_forced = "no"

    event_rows: list[tuple[str, str, str, str]] = []
    for rec in records:
        data = rec.data
        tool_text = ""
        outcome_or_decision = ""
        if rec.kind == "RUN_START":
            if isinstance(data.get("run_id"), str):
                run_id = strip_control_and_escapes(data["run_id"])
            if isinstance(data.get("llm_mode"), str):
                llm_mode = strip_control_and_escapes(data["llm_mode"]).upper()
            if isinstance(data.get("mandate_hash"), str):
                mandate_hash_prefix = strip_control_and_escapes(data["mandate_hash"])[:12]
        elif rec.kind == "DECISION":
            action = strip_control_and_escapes(data.get("action", ""))
            tool_text = strip_control_and_escapes(data.get("tool", ""))
            rules = data.get("rule_ids")
            rule_text = (
                ",".join(strip_control_and_escapes(r) for r in rules)
                if isinstance(rules, list) and rules
                else "-"
            )
            outcome_or_decision = f"{action} ({rule_text})" if rule_text != "-" else action
            latest_decision = f"{tool_text or '-'} -> {action} [{rule_text}]"
            call_id = data.get("call_id")
            if isinstance(call_id, str):
                decision_by_call[call_id] = action
            if action == "DENY":
                deny_count += 1
            elif action == "DEFER":
                defer_count += 1
        elif rec.kind == "INTENT":
            intent_count += 1
            call_id = data.get("call_id")
            tool_text = strip_control_and_escapes(data.get("tool", ""))
            inner = data.get("data")
            phase_text = "-"
            if isinstance(inner, dict) and inner.get("phase") is not None:
                phase_text = strip_control_and_escapes(inner.get("phase"))
            if isinstance(call_id, str):
                open_intents[call_id] = (tool_text or "-", phase_text)
                outcome_or_decision = decision_by_call.get(call_id, "ALLOW")
        elif rec.kind == "OUTCOME":
            outcome_count += 1
            call_id = data.get("call_id")
            if isinstance(call_id, str):
                open_intents.pop(call_id, None)
            outcome_or_decision = strip_control_and_escapes(data.get("status", ""))
        elif rec.kind == "CANCELLED":
            cancelled_count += 1
            call_id = data.get("call_id")
            if isinstance(call_id, str):
                open_intents.pop(call_id, None)
            outcome_or_decision = "CANCELLED"
        elif rec.kind == "KILL":
            kill_present = True
            if "trigger" in data:
                kill_trigger = strip_control_and_escapes(data.get("trigger"))
            outcome_or_decision = f"trigger={kill_trigger}"
        elif rec.kind == "HALTED":
            kill_present = True
            if "trigger" in data:
                kill_trigger = strip_control_and_escapes(data.get("trigger"))
            if "kill_latency_ms" in data:
                kill_latency_ms = strip_control_and_escapes(data.get("kill_latency_ms"))
            if "t0_source" in data:
                kill_t0_source = strip_control_and_escapes(data.get("t0_source"))
            kill_forced = "yes" if data.get("hard_path") is True else "no"
            outcome_or_decision = f"forced={kill_forced}"
        elif rec.kind == "FORCED_EXIT":
            kill_present = True
            kill_forced = "yes"
            if "trigger" in data:
                kill_trigger = strip_control_and_escapes(data.get("trigger"))
            if "kill_latency_ms" in data:
                kill_latency_ms = strip_control_and_escapes(data.get("kill_latency_ms"))
            if "t0_source" in data:
                kill_t0_source = strip_control_and_escapes(data.get("t0_source"))
            outcome_or_decision = "forced=yes"
        elif rec.kind == "NOTE":
            note_val = data.get("note") or data.get("kind") or ""
            outcome_or_decision = strip_control_and_escapes(note_val)
        elif rec.kind == "RUN_END":
            outcome_or_decision = strip_control_and_escapes(data.get("status", ""))

        event_rows.append(
            (
                str(rec.seq),
                strip_control_and_escapes(rec.kind),
                tool_text or "-",
                outcome_or_decision or "-",
            )
        )

    if latch_data is not None:
        if kill_trigger == "pending" and "trigger" in latch_data:
            kill_trigger = strip_control_and_escapes(latch_data.get("trigger"))
        if kill_latency_ms == "pending" and "kill_latency_ms" in latch_data:
            kill_latency_ms = strip_control_and_escapes(latch_data.get("kill_latency_ms"))
        if kill_t0_source == "pending" and "t0_source" in latch_data:
            kill_t0_source = strip_control_and_escapes(latch_data.get("t0_source"))
        if latch_data.get("forced") is True:
            kill_forced = "yes"

    if open_intents:
        last_tool, last_phase = list(open_intents.values())[-1]
    else:
        last_tool, last_phase = ("idle", "-")

    return MonitorSnapshot(
        run_id=run_id,
        llm_mode=llm_mode,
        mandate_hash_prefix=mandate_hash_prefix,
        health=health,
        hb_seq=hb_seq,
        hb_age_text=hb_age_text,
        hb_progress=hb_progress,
        active_tool=last_tool,
        active_phase=last_phase,
        latest_decision=latest_decision,
        intent_count=intent_count,
        outcome_count=outcome_count,
        deny_count=deny_count,
        defer_count=defer_count,
        cancelled_count=cancelled_count,
        recent_events=tuple(event_rows[-12:]),
        chain_head_prefix=chain_head_prefix,
        record_count=len(records),
        chain_status=chain_status,
        kill_present=kill_present,
        kill_trigger=kill_trigger,
        kill_latency_ms=kill_latency_ms,
        kill_t0_source=kill_t0_source,
        kill_forced=kill_forced,
        latch_present=latch_present,
    )


def build_renderable(snapshot: MonitorSnapshot) -> Group:
    """Build a Rich renderable tree using only sanitized untrusted values."""
    header = Text()
    header.append(f"run_id={strip_control_and_escapes(snapshot.run_id)}  ")
    header.append(f"MODE={strip_control_and_escapes(snapshot.llm_mode)}  ")
    header.append(f"mandate={strip_control_and_escapes(snapshot.mandate_hash_prefix)}  ")
    header.append(f"health={snapshot.health}")

    health_line = (
        f"heartbeat seq={snapshot.hb_seq} age={snapshot.hb_age_text} "
        f"progress={snapshot.hb_progress}"
    )
    now_line = (
        f"now: tool={sanitize_rich_text(snapshot.active_tool)} "
        f"phase={sanitize_rich_text(snapshot.active_phase)} | "
        f"latest_decision: {sanitize_rich_text(snapshot.latest_decision)}"
    )
    counters_line = (
        f"INTENT={snapshot.intent_count} OUTCOME={snapshot.outcome_count} "
        f"DENY={snapshot.deny_count} DEFER={snapshot.defer_count} "
        f"CANCELLED={snapshot.cancelled_count}"
    )

    table = Table(title="Recent Audit Events (last 12)", expand=False)
    table.add_column("seq")
    table.add_column("kind")
    table.add_column("tool")
    table.add_column("decision/status")
    for seq_text, kind_text, tool_text, status_text in snapshot.recent_events:
        table.add_row(
            sanitize_rich_text(seq_text),
            sanitize_rich_text(kind_text),
            sanitize_rich_text(tool_text),
            sanitize_rich_text(status_text),
        )

    footer = (
        f"chain={snapshot.chain_status} records={snapshot.record_count} "
        f"head={snapshot.chain_head_prefix}"
    )

    parts: list[object] = [
        Panel(
            Text.from_markup(f"{sanitize_rich_text(header.plain)}\n{health_line}"),
            title="Marginalia Monitor",
        ),
        Text.from_markup(now_line),
        Text(counters_line),
        table,
        Text(footer),
    ]

    if snapshot.kill_present:
        kill_text = (
            f"trigger={sanitize_rich_text(snapshot.kill_trigger)} "
            f"kill_latency_ms={sanitize_rich_text(snapshot.kill_latency_ms)} "
            f"t0_source={sanitize_rich_text(snapshot.kill_t0_source)} "
            f"cancelled={snapshot.cancelled_count} "
            f"forced={snapshot.kill_forced}"
        )
        parts.append(Panel(Text.from_markup(kill_text), title="KILL"))

    parts.append(Text(HELP_LINE))
    return Group(*cast(list[Any], parts))


def format_plain_status(snapshot: MonitorSnapshot) -> str:
    """Format one plain status line for non-TTY or --no-live fallback mode."""
    line = (
        f"run_id={strip_control_and_escapes(snapshot.run_id)} "
        f"mode={strip_control_and_escapes(snapshot.llm_mode)} "
        f"health={snapshot.health} "
        f"hb_seq={snapshot.hb_seq} hb_age={snapshot.hb_age_text} "
        f"now={strip_control_and_escapes(snapshot.active_tool)} "
        f"chain={snapshot.chain_status} records={snapshot.record_count} "
        f"head={snapshot.chain_head_prefix}"
    )
    if snapshot.kill_present:
        line = (
            f"{line} KILL trigger={strip_control_and_escapes(snapshot.kill_trigger)} "
            f"forced={snapshot.kill_forced} cancelled={snapshot.cancelled_count}"
        )
    return line


def handle_key_press(
    key: str,
    *,
    state_dir: Path,
    on_quit: Callable[[], None],
    on_kill_requested: Callable[[], None] | None = None,
) -> str | None:
    """Handle one monitor key press; only 'k' / Ctrl+C ever write state/STOP."""
    if key == "\x03" or key.lower() == "k":
        write_stop(state_dir, "tui", source="monitor")
        if on_kill_requested is not None:
            on_kill_requested()
        return "kill"
    if key.lower() == "q":
        on_quit()
        return "quit"
    return None


def _start_key_reader(
    *,
    stop_event: threading.Event,
    on_key: Callable[[str], None],
) -> threading.Thread | None:
    if sys.stdin is None or not sys.stdin.isatty():
        return None

    if sys.platform == "win32":
        import msvcrt

        def read_windows_keys() -> None:
            while not stop_event.is_set():
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    on_key(ch)
                else:
                    stop_event.wait(0.05)

        thread = threading.Thread(target=read_windows_keys, name="monitor-keys", daemon=True)
        thread.start()
        return thread

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    try:
        old_attrs = termios.tcgetattr(fd)
    except termios.error:
        return None

    def read_posix_keys() -> None:
        try:
            tty.setcbreak(fd)
            while not stop_event.is_set():
                readable, _, _ = select.select([fd], [], [], 0.05)
                if readable:
                    ch = sys.stdin.read(1)
                    if ch:
                        on_key(ch)
        except OSError:
            return
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            except OSError:
                return

    thread = threading.Thread(target=read_posix_keys, name="monitor-keys", daemon=True)
    thread.start()
    return thread


def run_monitor(
    *,
    state_dir: Path,
    chain_path: Path,
    anchor_path: Path | None = None,
    run_id_hint: str | None = None,
    no_live: bool = False,
    console: Console | None = None,
    max_ticks: int | None = None,
) -> int:
    """Run the live Rich terminal monitor (or plain 1s fallback on non-TTY / --no-live)."""
    resolved_state = Path(state_dir)
    resolved_chain = Path(chain_path)
    resolved_anchor = Path(anchor_path) if anchor_path is not None else None
    active_console = console or Console()

    quit_event = threading.Event()
    wait_for_latch = threading.Event()

    def request_quit() -> None:
        if not wait_for_latch.is_set():
            quit_event.set()

    def request_kill() -> None:
        wait_for_latch.set()

    def on_key(key: str) -> None:
        handle_key_press(
            key,
            state_dir=resolved_state,
            on_quit=request_quit,
            on_kill_requested=request_kill,
        )

    previous_handler: object = None
    installed_handler = False
    if threading.current_thread() is threading.main_thread():

        def handle_sigint(_signum: int, _frame: object) -> None:
            handle_key_press(
                "\x03",
                state_dir=resolved_state,
                on_quit=request_quit,
                on_kill_requested=request_kill,
            )

        previous_handler = signal.signal(signal.SIGINT, handle_sigint)
        installed_handler = True

    use_live = (not no_live) and active_console.is_terminal
    reader_stop = threading.Event()
    reader_thread: threading.Thread | None = None
    if use_live:
        reader_thread = _start_key_reader(stop_event=reader_stop, on_key=on_key)

    ticks = 0
    try:
        if use_live:
            initial = collect_snapshot(
                state_dir=resolved_state,
                chain_path=resolved_chain,
                anchor_path=resolved_anchor,
                run_id_hint=run_id_hint,
            )
            with Live(
                build_renderable(initial),
                console=active_console,
                refresh_per_second=4,
            ) as live:
                while not quit_event.is_set():
                    snapshot = collect_snapshot(
                        state_dir=resolved_state,
                        chain_path=resolved_chain,
                        anchor_path=resolved_anchor,
                        run_id_hint=run_id_hint,
                    )
                    live.update(build_renderable(snapshot))
                    ticks += 1
                    if wait_for_latch.is_set() and snapshot.latch_present:
                        break
                    if max_ticks is not None and ticks >= max_ticks:
                        break
                    time.sleep(0.25)
        else:
            while not quit_event.is_set():
                snapshot = collect_snapshot(
                    state_dir=resolved_state,
                    chain_path=resolved_chain,
                    anchor_path=resolved_anchor,
                    run_id_hint=run_id_hint,
                )
                active_console.print(format_plain_status(snapshot), markup=False)
                ticks += 1
                if wait_for_latch.is_set() and snapshot.latch_present:
                    break
                if max_ticks is not None and ticks >= max_ticks:
                    break
                time.sleep(1.0)
    finally:
        reader_stop.set()
        if reader_thread is not None:
            reader_thread.join(timeout=0.5)
        if installed_handler:
            signal.signal(signal.SIGINT, cast(Any, previous_handler))

    return 0
