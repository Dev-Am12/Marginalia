"""Resource ceilings enforced inside the isolated parser worker."""

from __future__ import annotations

from dataclasses import dataclass

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000
MAX_LINE_COUNT = 100_000
MAX_CSV_ROWS = 5_000
MAX_JSON_BYTES = 1_000_000
MAX_JSON_DEPTH = 64
MAX_FINDINGS = 2_000
MAX_ICS_EVENTS = 2_000
MAX_BIB_ENTRIES = 5_000
MAX_BIB_STRINGS = 1_000
MAX_BIB_MACRO_DEPTH = 32
MAX_YAML_BYTES = 1_000_000
MAX_YAML_NODES = 100_000
MAX_PDF_PAGES = 60
MAX_PDF_OBJECTS = 100_000
MAX_PDF_DECOMPRESSED_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class LimitedText:
    text: str
    truncated: bool
    findings: tuple[tuple[str, int | None], ...]


def cap_text(text: str) -> LimitedText:
    findings: list[tuple[str, int | None]] = []
    limited = text
    truncated = False
    if len(limited) > MAX_TEXT_CHARS:
        limited = limited[:MAX_TEXT_CHARS]
        findings.append(("TEXT_CHAR_LIMIT", MAX_TEXT_CHARS))
        truncated = True
    line_count = limited.count("\n") + (0 if not limited or limited.endswith("\n") else 1)
    if line_count > MAX_LINE_COUNT:
        offset = 0
        for _ in range(MAX_LINE_COUNT):
            newline = limited.find("\n", offset)
            if newline < 0:
                offset = len(limited)
                break
            offset = newline + 1
        limited = limited[:offset]
        findings.append(("LINE_COUNT_LIMIT", offset))
        truncated = True
    return LimitedText(limited, truncated, tuple(findings))
