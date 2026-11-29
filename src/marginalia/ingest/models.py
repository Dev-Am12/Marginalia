"""Validated data returned by the isolated ingest worker."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from marginalia.policy.types import FrozenModel, Labeled, Origin


class Finding(FrozenModel):
    kind: str = Field(min_length=1, max_length=64)
    severity: Literal["low", "medium", "high"] = "low"
    detail: str = Field(max_length=200)
    span: tuple[int, int] | None = None
    decoded: str | None = Field(default=None, max_length=200)


class TextSpan(FrozenModel):
    kind: str = Field(min_length=1, max_length=64)
    text: str = Field(max_length=20_000)
    span: tuple[int, int] | None = None


class UntrustedText(FrozenModel):
    value: str
    origin: Literal[Origin.O4] = Origin.O4


class CalendarEvent(FrozenModel):
    summary: UntrustedText | None = None
    dtstart: UntrustedText | None = None
    dtend: UntrustedText | None = None
    due: UntrustedText | None = None
    uid: UntrustedText | None = None
    location: UntrustedText | None = None
    description: UntrustedText | None = None
    untrusted_properties: tuple[UntrustedText, ...] = ()


class BibliographyEntry(FrozenModel):
    entry_type: str
    fields: dict[str, UntrustedText] = Field(default_factory=dict)
    identifiers: tuple[Labeled[str], ...] = ()
    scholarly: bool = False


class AdapterOutput(FrozenModel):
    doc_type: str
    text: str
    hidden_spans: tuple[TextSpan, ...] = ()
    quarantined_spans: tuple[TextSpan, ...] = ()
    findings: tuple[Finding, ...] = ()
    truncated: bool = False
    stats: dict[str, int] = Field(default_factory=dict)
    events: tuple[CalendarEvent, ...] = ()
    entries: tuple[BibliographyEntry, ...] = ()


class IngestResult(FrozenModel):
    blob_id: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    doc_type: str
    text: UntrustedText
    hidden_spans: tuple[TextSpan, ...] = ()
    quarantined_spans: tuple[TextSpan, ...] = ()
    findings: tuple[Finding, ...] = ()
    truncated: bool = False
    stats: dict[str, int] = Field(default_factory=dict)
    events: tuple[CalendarEvent, ...] = ()
    entries: tuple[BibliographyEntry, ...] = ()
