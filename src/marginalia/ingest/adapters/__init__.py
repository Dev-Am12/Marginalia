"""Pure adapters from bounded source bytes to sanitized ingest records."""

from __future__ import annotations

from collections.abc import Iterable

from marginalia.ingest.models import AdapterOutput, Finding, TextSpan
from marginalia.ingest.sanitize import sanitize_text


def make_output(
    doc_type: str,
    text: str,
    *,
    findings: Iterable[Finding] = (),
    hidden_spans: Iterable[TextSpan] = (),
    quarantined_spans: Iterable[TextSpan] = (),
    truncated: bool = False,
    stats: dict[str, int] | None = None,
) -> AdapterOutput:
    sanitized = sanitize_text(text)
    findings_list = list(findings) + list(sanitized.findings)
    if stats is not None:
        combined_stats = dict(stats)
    else:
        combined_stats = {}
    combined_stats.update(sanitized.stats)
    return AdapterOutput(
        doc_type=doc_type,
        text=sanitized.text,
        hidden_spans=(*tuple(hidden_spans), *sanitized.hidden_spans),
        quarantined_spans=tuple(quarantined_spans),
        findings=tuple(findings_list[:2_000]),
        truncated=truncated or sanitized.truncated or len(findings_list) > 2_000,
        stats=combined_stats,
    )
