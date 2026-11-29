"""Read-only Rich terminal monitor with sanitized rendering and kill key."""

from .sanitize import MAX_DISPLAY_CHARS, sanitize_rich_text, strip_control_and_escapes
from .view import (
    HELP_LINE,
    MonitorSnapshot,
    build_renderable,
    collect_snapshot,
    format_plain_status,
    handle_key_press,
    run_monitor,
)

__all__ = [
    "HELP_LINE",
    "MAX_DISPLAY_CHARS",
    "MonitorSnapshot",
    "build_renderable",
    "collect_snapshot",
    "format_plain_status",
    "handle_key_press",
    "run_monitor",
    "sanitize_rich_text",
    "strip_control_and_escapes",
]
