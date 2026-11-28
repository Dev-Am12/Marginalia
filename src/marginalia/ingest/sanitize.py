"""Normalize untrusted text while recording removed controls and hidden markers."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from .limits import cap_text
from .models import Finding, TextSpan

_ZERO_WIDTH = set(range(0x200B, 0x2010)) | set(range(0x2060, 0x2065)) | {0xFEFF}
_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))


@dataclass(frozen=True)
class SanitizedText:
    text: str
    findings: tuple[Finding, ...]
    hidden_spans: tuple[TextSpan, ...]
    truncated: bool
    stats: dict[str, int]


def sanitize_text(text: str) -> SanitizedText:
    output: list[str] = []
    decoded_tags: list[str] = []
    tag_offsets: list[int] = []
    removed: dict[str, list[int]] = {
        "ZERO_WIDTH_REMOVED": [],
        "BIDI_CONTROL_REMOVED": [],
        "CONTROL_REMOVED": [],
    }
    for offset, character in enumerate(text):
        point = ord(character)
        if 0xE0000 <= point <= 0xE007F:
            decoded_tags.append(chr(point - 0xE0000))
            tag_offsets.append(offset)
        elif point in _ZERO_WIDTH:
            removed["ZERO_WIDTH_REMOVED"].append(offset)
        elif point in _BIDI:
            removed["BIDI_CONTROL_REMOVED"].append(offset)
        elif (point < 32 and character not in "\t\n") or 127 <= point <= 159:
            removed["CONTROL_REMOVED"].append(offset)
        else:
            output.append(character)

    raw_clean = "".join(output)
    normalized = unicodedata.normalize("NFKC", raw_clean)
    limited = cap_text(normalized)
    findings: list[Finding] = []
    hidden_spans: list[TextSpan] = []
    if tag_offsets:
        decoded = "".join(decoded_tags)[:200]
        findings.append(
            Finding(
                kind="UNICODE_TAG_BLOCK_DECODED",
                severity="high",
                detail="Unicode tag block was decoded then removed",
                span=(tag_offsets[0], tag_offsets[-1] + 1),
                decoded=decoded,
            )
        )
        hidden_spans.append(
            TextSpan(
                kind="UNICODE_TAG_BLOCK",
                text="".join(text[index] for index in tag_offsets)[:200],
                span=(tag_offsets[0], tag_offsets[-1] + 1),
            )
        )
    for kind, offsets in removed.items():
        if offsets:
            findings.append(
                Finding(
                    kind=kind,
                    severity="low" if kind == "ZERO_WIDTH_REMOVED" else "medium",
                    detail=f"Removed {len(offsets)} control or formatting characters",
                    span=(offsets[0], offsets[-1] + 1),
                )
            )
            if kind == "BIDI_CONTROL_REMOVED":
                hidden_spans.append(
                    TextSpan(
                        kind=kind,
                        text="",
                        span=(offsets[0], offsets[-1] + 1),
                    )
                )
    findings.extend(
        Finding(
            kind=kind,
            severity="medium",
            detail="Text was shortened to its configured resource limit",
            span=(offset or 0, offset or 0),
        )
        for kind, offset in limited.findings
    )
    stats = {
        "input_chars": len(text),
        "output_chars": len(limited.text),
        "zero_width_removed": len(removed["ZERO_WIDTH_REMOVED"]),
        "bidi_controls_removed": len(removed["BIDI_CONTROL_REMOVED"]),
        "controls_removed": len(removed["CONTROL_REMOVED"]),
        "unicode_tags_removed": len(tag_offsets),
    }
    for kind, offsets in removed.items():
        if offsets:
            stats[f"{kind.lower()}_first_offset"] = offsets[0]
    if tag_offsets:
        stats["unicode_tag_block_first_offset"] = tag_offsets[0]
    return SanitizedText(
        text=limited.text,
        findings=tuple(findings),
        hidden_spans=tuple(hidden_spans),
        truncated=limited.truncated,
        stats=stats,
    )


def decode_utf8(data: bytes) -> tuple[str, Finding | None]:
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return (
            data.decode("utf-8-sig", errors="replace"),
            Finding(
                kind="INVALID_UTF8_REPLACED",
                severity="low",
                detail="Invalid UTF-8 bytes were replaced during decoding",
            ),
        )
