"""Synthetic GIL-wedging agent script started ONLY by ``marginalia killdrill --wedge``.

Never imported or invoked by the normal production agent (`marginalia.agent`).
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from marginalia.audit.log import AuditLog, EventKind
from marginalia.control.heartbeat import HeartbeatWriter, read_heartbeat


def _hold_gil() -> None:
    if sys.platform == "win32":
        ctypes.PyDLL("kernel32").Sleep(120_000)
    else:
        ctypes.PyDLL(None).sleep(120)


def main(argv: Sequence[str] | None = None) -> int:
    """Emit RUN_START and an initial heartbeat, then wedge holding the GIL."""
    parser = argparse.ArgumentParser(prog="python -m marginalia.launcher._wedge_agent")
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--chain", required=True, type=Path)
    parser.add_argument("--anchor", required=True, type=Path)
    args = parser.parse_args(argv)

    args.state_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(args.chain, args.anchor)
    audit.append(
        EventKind.RUN_START,
        {"run_id": "killdrill-wedge", "llm_mode": "replay", "wedge_agent": True},
    )

    hb_path = args.state_dir / "heartbeat.json"
    writer = HeartbeatWriter(
        hb_path,
        interval_s=0.1,
        progress_fn=lambda: 1,
        rate_wait_fn=lambda: False,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        snapshot = read_heartbeat(hb_path)
        seq = snapshot.get("seq") if snapshot is not None else None
        if type(seq) is int and seq >= 1:
            break
        time.sleep(0.02)
    writer.stop()
    _hold_gil()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
