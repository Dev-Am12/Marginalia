"""Untrusted-text sanitization for the Rich terminal monitor."""

from __future__ import annotations

import re

from rich.markup import escape as escape_markup

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ESC_SEQ_RE = re.compile(r"\x1b[@-Z\\-_]")
_STRAY_ESC_RE = re.compile(r"\x1b")

MAX_DISPLAY_CHARS = 120


def strip_control_and_escapes(value: object, *, max_len: int = MAX_DISPLAY_CHARS) -> str:
    """Strip ANSI/OSC escape sequences and C0/C1 control chars, then truncate."""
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
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def sanitize_rich_text(value: object, *, max_len: int = MAX_DISPLAY_CHARS) -> str:
    """Sanitize untrusted text for safe Rich rendering (escape markup after stripping controls)."""
    plain = strip_control_and_escapes(value, max_len=max_len)
    return escape_markup(plain)
