"""Operator kill and reset CLI commands."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path

from marginalia.launcher.render import sanitize_terminal_text
from marginalia.supervisor.core import reset as supervisor_reset
from marginalia.supervisor.core import sanitize_trigger, write_stop


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_latch(latch_path: Path) -> dict[str, object] | None:
    try:
        raw = latch_path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def run_kill(
    state_dir: Path,
    source: str | None = None,
    *,
    timeout_s: float = 10.0,
) -> int:
    """Write the STOP marker, poll for KILLED.latch, and print its summary."""
    resolved_state = Path(state_dir)
    safe_source = "marginalia kill" if source is None else sanitize_trigger(source, "cli")
    requested_at = _iso_now()
    write_stop(resolved_state, "cli", source=safe_source)
    print(f"kill requested at {requested_at}; waiting", flush=True)

    latch_path = resolved_state / "KILLED.latch"
    deadline = time.monotonic() + max(0.0, timeout_s)
    latch_data: dict[str, object] | None = None
    while True:
        if latch_path.exists():
            latch_data = _read_latch(latch_path)
            if latch_data is not None:
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    if latch_data is None:
        print(f"Timed out waiting for KILLED.latch in {sanitize_terminal_text(resolved_state)}")
        return 1

    trigger = sanitize_terminal_text(latch_data.get("trigger", "unknown"))
    forced = "yes" if latch_data.get("forced") is True else "no"
    latency = latch_data.get("kill_latency_ms")
    t0_source = sanitize_terminal_text(latch_data.get("t0_source", "unknown"))
    hard_path = bool(latch_data.get("hard_path"))
    print(
        f"KILLED.latch: trigger={trigger} forced={forced} "
        f"kill_latency_ms={latency} t0_source={t0_source} hard_path={hard_path}",
        flush=True,
    )
    return 0


def run_reset(state_dir: Path) -> int:
    """Clear KILLED.latch and STOP via the supervisor reset helper."""
    return supervisor_reset(Path(state_dir))
