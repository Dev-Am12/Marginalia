"""Read a small, allowlisted dotenv file without exposing its values."""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping
from pathlib import Path

_ALLOWED_NAMES = frozenset(
    {
        "GROQ_API_KEY",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "GEMINI_API_KEY",
        "MARGINALIA_MODEL",
        "MARGINALIA_DEV_MODEL",
        "CONTACT_EMAIL",
        "OPENALEX_API_KEY",
    }
)
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _parse_value(raw_value: str) -> str | None:
    value = raw_value.strip()
    if not value:
        return ""
    if value[0] in {"'", '"'}:
        quote = value[0]
        closing = value.find(quote, 1)
        if closing < 0 or value[closing + 1 :].strip():
            return None
        return value[1:closing]
    comment_at = value.find(" #")
    if comment_at >= 0:
        value = value[:comment_at].rstrip()
    return value


def load_env_file(path: Path, environ: MutableMapping[str, str] | None = None) -> tuple[str, ...]:
    """Set allowlisted, non-empty variables and return their names, never values."""
    target = os.environ if environ is None else environ
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return ()

    loaded: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        match = _ASSIGNMENT.fullmatch(line)
        if match is None:
            continue
        name, raw_value = match.groups()
        if name not in _ALLOWED_NAMES or name in target:
            continue
        value = _parse_value(raw_value)
        if value is None or not value:
            continue
        target[name] = value
        loaded.append(name)
    return tuple(loaded)


__all__ = ["load_env_file"]
