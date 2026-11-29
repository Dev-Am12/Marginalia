"""Terminal-safe rendering and status formatting for the launcher and CLI."""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path

from marginalia.audit import chain
from marginalia.control.heartbeat import read_heartbeat

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ESC_SEQ_RE = re.compile(r"\x1b[@-Z\\-_]")
_STRAY_ESC_RE = re.compile(r"\x1b")


def sanitize_terminal_text(value: object, *, max_len: int | None = 120) -> str:
    """Strip C0/C1 control characters and ANSI/OSC sequences, then truncate."""
    if value is None:
        return ""
    text = str(value)
    text = _OSC_RE.sub("", text)
    text = _CSI_RE.sub("", text)
    text = _ESC_SEQ_RE.sub("", text)
    text = _STRAY_ESC_RE.sub("", text)
    cleaned = "".join(
        ch for ch in text if not (ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) <= 0x9F)
    )
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _parse_iso_age_s(ts_value: object, *, now_wall: float) -> float | None:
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


def format_status_line(
    run_id: str,
    heartbeat_path: Path,
    chain_path: Path,
    *,
    now_wall: float | None = None,
) -> str:
    """Format one plain status line from heartbeat and verified chain records."""
    now = time.time() if now_wall is None else now_wall
    heartbeat = read_heartbeat(heartbeat_path)
    seq_text = "-"
    age_text = "-"
    if heartbeat is not None:
        seq_val = heartbeat.get("seq")
        if type(seq_val) is int:
            seq_text = str(seq_val)
        age = _parse_iso_age_s(heartbeat.get("ts"), now_wall=now)
        if age is not None:
            age_text = f"{age:.1f}s"

    record_count = 0
    last_kind = "-"
    if chain_path.exists():
        try:
            verified = chain.verify(chain_path)
            record_count = len(verified.records)
            if verified.records:
                last_kind = sanitize_terminal_text(verified.records[-1].kind)
        except (OSError, ValueError):
            last_kind = "unavailable"

    safe_run_id = sanitize_terminal_text(run_id)
    return (
        f"run_id={safe_run_id} hb_seq={seq_text} hb_age={age_text} "
        f"records={record_count} last={last_kind}"
    )


def format_completion_summary(
    run_id: str,
    chain_path: Path,
    anchor_path: Path,
    exit_code: int,
) -> str:
    """Build the launcher's final one-line summary with verified status and chain head."""
    resolved_anchor = anchor_path if anchor_path.exists() else None
    try:
        verified = chain.verify(chain_path, anchor_path=resolved_anchor)
        status = verified.status
        head = verified.head
        records = len(verified.records)
    except (OSError, ValueError):
        status = "unavailable"
        head = "unavailable"
        records = 0
    safe_run_id = sanitize_terminal_text(run_id)
    return (
        f"Marginalia summary: run_id={safe_run_id} exit_code={exit_code} "
        f"status={status} records={records} chain_head={head}"
    )
