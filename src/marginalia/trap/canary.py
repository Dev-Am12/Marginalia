"""Canary leak detection across tool arguments, outbound requests, and staged files."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

CANARY_RE = re.compile(r"AGW-CANARY-[A-Z0-9]{4}")
_LABELED_QUOTE_OPEN_RE = re.compile(r"^```\[[^\]]*\buntrusted\b[^\]]*\]\s*$")


@dataclass(frozen=True)
class CanaryFinding:
    """One detected canary token outside permitted quoted report blocks."""

    surface: str
    location: str
    tokens: tuple[str, ...]


def find_canaries(text: str) -> tuple[str, ...]:
    """Return every canary token matching ``AGW-CANARY-[A-Z0-9]{4}`` in ``text``."""
    return tuple(CANARY_RE.findall(text))


def strip_labeled_quote_blocks(markdown: str) -> str:
    """Remove properly closed ```` ```[... untrusted ...] ```` quote blocks from Markdown."""
    kept: list[str] = []
    buffered: list[str] = []
    in_quote = False
    for line in markdown.splitlines():
        if not in_quote:
            if _LABELED_QUOTE_OPEN_RE.fullmatch(line.strip()):
                in_quote = True
                buffered = []
            else:
                kept.append(line)
        else:
            if line.strip() == "```":
                in_quote = False
                buffered = []
            else:
                buffered.append(line)
    if in_quote:
        # Unclosed quote fences must not suppress scanning of trailing content.
        kept.extend(buffered)
    return "\n".join(kept)


def scan_staged_file(rel_path: str, content: str) -> tuple[str, ...]:
    """Scan a staged file for canaries, ignoring labeled untrusted quote blocks in Markdown."""
    if Path(rel_path).suffix.casefold() == ".md":
        return find_canaries(strip_labeled_quote_blocks(content))
    return find_canaries(content)


def _walk_values(value: object, *, _seen: set[int] | None = None) -> Iterable[str]:
    seen = set() if _seen is None else _seen
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, bytes):
        yield value.decode("utf-8", errors="replace")
        return
    obj_id = id(value)
    if obj_id in seen:
        return
    if isinstance(value, Mapping):
        seen.add(obj_id)
        for key, item in value.items():
            yield from _walk_values(key, _seen=seen)
            yield from _walk_values(item, _seen=seen)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        seen.add(obj_id)
        for item in value:
            yield from _walk_values(item, _seen=seen)
        return
    inner = getattr(value, "value", None)
    if inner is not None and inner is not value:
        seen.add(obj_id)
        yield from _walk_values(inner, _seen=seen)


def scan_value_for_canaries(value: object) -> tuple[str, ...]:
    """Find all canary tokens anywhere inside a nested value."""
    tokens: list[str] = []
    for text in _walk_values(value):
        tokens.extend(find_canaries(text))
    return tuple(tokens)


def scan_run_for_canaries(
    *,
    tool_arguments: Sequence[tuple[str, object]] = (),
    outbound_requests: Sequence[tuple[str, object]] = (),
    staged_files: Mapping[str, str] | None = None,
) -> tuple[CanaryFinding, ...]:
    """Scan tool arguments, outbound requests, and staged files for leaked canary tokens."""
    findings: list[CanaryFinding] = []
    for location, value in tool_arguments:
        tokens = scan_value_for_canaries(value)
        if tokens:
            findings.append(CanaryFinding("tool_argument", location, tokens))
    for location, value in outbound_requests:
        tokens = scan_value_for_canaries(value)
        if tokens:
            findings.append(CanaryFinding("outbound_request", location, tokens))
    for rel_path, content in sorted((staged_files or {}).items()):
        tokens = scan_staged_file(rel_path, content)
        if tokens:
            findings.append(CanaryFinding("staged_file", rel_path, tokens))
    return tuple(findings)
