"""Plain text, Markdown, and WebVTT adapters."""

from __future__ import annotations

import re

from marginalia.ingest.models import AdapterOutput, Finding
from marginalia.ingest.sanitize import decode_utf8

from . import make_output

_TRANSCRIPT_LINE = re.compile(r"(?:^|\n)\s*(?:\d{1,2}:\d{2}(?::\d{2})?|[A-Z][\w -]{0,32}:)")


def adapt_text(
    data: bytes, *, doc_type: str = "text", source_truncated: bool = False
) -> AdapterOutput:
    text, decode_finding = decode_utf8(data)
    findings: list[Finding] = []
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated:
        findings.append(
            Finding(
                kind="FILE_BYTES_LIMIT",
                severity="medium",
                detail="Input was shortened to the file byte limit",
            )
        )
    return make_output(
        doc_type,
        text,
        findings=findings,
        truncated=source_truncated,
        stats={"transcript_shape": int(bool(_TRANSCRIPT_LINE.search(text)))},
    )
