"""Quarantined deadline extraction with chunking and code-side validation."""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date, datetime
from typing import Literal

import httpx
from pydantic import ValidationError

from marginalia.audit.log import AuditLog, EventKind
from marginalia.ingest.models import IngestResult
from marginalia.llm.client import LLMClient
from marginalia.llm.types import LLMError, LLMRequest
from marginalia.policy.mandate import Mandate
from marginalia.policy.types import FrozenModel
from marginalia.skills.deadlines.models import DeadlineEvent, DeadlineKind, TrustTier

from .privacy import prepare_remote_text
from .prompts import build_deadline_messages, neutralize_delimiters
from .quotes import find_quote, normalize_document_text, quote_matches_date
from .schemas import DeadlineCandidateRaw, DeadlineExtractionResponse

logger = logging.getLogger(__name__)

# Leaves budget headroom inside LLMClient's 3,000-token (~12K UTF-8 bytes) total request cap
# for system instructions, delimiters, strict schema JSON, and JSON escaping.
DEFAULT_CHUNK_CHARS = 8_000
DEFAULT_OVERLAP_LINES = 3

DeferCode = Literal[
    "quote_not_found",
    "outside_term",
    "bad_date",
    "date_not_in_quote",
    "course_not_grounded",
    "title_not_grounded",
    "empty_text",
    "extraction_failed",
]

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)
_COURSE_CODE_RE = re.compile(r"^[A-Za-z]{2,10}[ -]?[0-9]{2,4}[A-Za-z]?$")
_WHITESPACE_RE = re.compile(r"\s+")


class DeadlineDefer(FrozenModel):
    """Structured deferral record for a candidate or chunk that failed code validation."""

    code: DeferCode
    reason: str
    source_doc: str
    chunk_index: int
    candidate: DeadlineCandidateRaw | None = None


class DeadlineExtractionResult(FrozenModel):
    """Code-validated deadlines and logged deferrals for a single ingested blob."""

    blob_id: str
    events: tuple[DeadlineEvent, ...] = ()
    defers: tuple[DeadlineDefer, ...] = ()
    chunks_processed: int = 0


def chunk_document_text(
    text: str,
    *,
    max_chars: int = DEFAULT_CHUNK_CHARS,
    overlap_lines: int = DEFAULT_OVERLAP_LINES,
) -> tuple[str, ...]:
    """Split sanitized text on line boundaries with bounded line overlap."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if overlap_lines < 0:
        raise ValueError("overlap_lines must be non-negative")
    if not text.strip():
        return ()

    raw_lines = text.splitlines()
    lines: list[str] = []
    for raw_line in raw_lines:
        if len(raw_line) <= max_chars:
            lines.append(raw_line)
        else:
            for offset in range(0, len(raw_line), max_chars):
                lines.append(raw_line[offset : offset + max_chars])

    chunks: list[str] = []
    index = 0
    while index < len(lines):
        current: list[str] = []
        current_len = 0
        cursor = index
        while cursor < len(lines):
            line = lines[cursor]
            added_len = len(line) + (1 if current else 0)
            if current and current_len + added_len > max_chars:
                break
            current.append(line)
            current_len += added_len
            cursor += 1
        chunks.append("\n".join(current))
        if cursor >= len(lines):
            break
        if overlap_lines > 0 and len(current) > 1:
            overlap = min(overlap_lines, len(current) - 1)
            next_index = cursor - overlap
            while next_index < cursor and sum(len(x) + 1 for x in lines[next_index:cursor]) > (
                max_chars // 2
            ):
                next_index += 1
            index = max(next_index, index + 1)
        else:
            index = cursor
    return tuple(chunks)


def _parse_due_iso(raw: str) -> datetime | date | None:
    stripped = raw.strip()
    if _ISO_DATE_RE.fullmatch(stripped):
        try:
            return date.fromisoformat(stripped)
        except ValueError:
            return None
    if _ISO_DATETIME_RE.fullmatch(stripped):
        normalized = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed
    return None


def _collapse_casefold(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip().casefold()


def _has_control_or_newline(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" or ch in "\n\r\u2028\u2029" for ch in text)


async def _log_defer(audit: AuditLog | None, defer: DeadlineDefer) -> None:
    logger.info(
        "deadline_defer code=%s blob_id=%s chunk=%s reason=%s",
        defer.code,
        defer.source_doc,
        defer.chunk_index,
        defer.reason,
    )
    if audit is not None:
        await audit.append_async(
            EventKind.NOTE,
            {
                "kind": "READER_DEFER",
                "code": defer.code,
                "blob_id": defer.source_doc,
                "chunk_index": defer.chunk_index,
                "reason": defer.reason,
            },
        )


async def extract_deadlines(
    blob: IngestResult,
    *,
    llm_client: LLMClient,
    mandate: Mandate,
    trust_tier: TrustTier = TrustTier.T3,
    audit: AuditLog | None = None,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    overlap_lines: int = DEFAULT_OVERLAP_LINES,
) -> DeadlineExtractionResult:
    """Chunk sanitized text, call LLMClient per chunk, and validate all candidates in code."""
    prepared = prepare_remote_text(blob.text.value, mandate.privacy.remote_llm_private_text)
    doc_text = neutralize_delimiters(prepared.text)
    chunks = chunk_document_text(doc_text, max_chars=chunk_chars, overlap_lines=overlap_lines)
    if not chunks:
        return DeadlineExtractionResult(blob_id=blob.blob_id, chunks_processed=0)

    raw_candidates: list[tuple[int, DeadlineCandidateRaw]] = []
    defers: list[DeadlineDefer] = []
    seen_candidates: set[tuple[str, str, str, str, str]] = set()

    for chunk_index, chunk in enumerate(chunks):
        request = LLMRequest(
            purpose="extract_deadlines",
            messages=build_deadline_messages(blob.blob_id, chunk),
            schema=DeadlineExtractionResponse,
        )
        try:
            llm_result = await llm_client.complete_json(request)
            response = (
                llm_result.parsed
                if isinstance(llm_result.parsed, DeadlineExtractionResponse)
                else DeadlineExtractionResponse.model_validate(llm_result.parsed)
            )
        except (LLMError, ValidationError, ValueError, TypeError, httpx.HTTPError) as error:
            defer = DeadlineDefer(
                code="extraction_failed",
                reason=f"chunk {chunk_index} extraction failed: {type(error).__name__}",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        for candidate in response.candidates:
            dedupe_key = (
                candidate.course.strip(),
                candidate.title.strip(),
                str(candidate.kind),
                candidate.due_iso.strip(),
                normalize_document_text(candidate.quote),
            )
            if dedupe_key in seen_candidates:
                continue
            seen_candidates.add(dedupe_key)
            raw_candidates.append((chunk_index, candidate))

    events: list[DeadlineEvent] = []
    term_start = mandate.term_window.start
    term_end = mandate.term_window.end
    folded_doc = _collapse_casefold(normalize_document_text(doc_text))

    for chunk_index, candidate in raw_candidates:
        try:
            kind = DeadlineKind(candidate.kind)
        except ValueError:
            defer = DeadlineDefer(
                code="extraction_failed",
                reason="invalid deadline kind",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        if find_quote(doc_text, candidate.quote) is None:
            defer = DeadlineDefer(
                code="quote_not_found",
                reason="quote is not verbatim in normalized document text",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        parsed_due = _parse_due_iso(candidate.due_iso)
        if parsed_due is None:
            defer = DeadlineDefer(
                code="bad_date",
                reason="due_iso is not a valid ISO date or timezone-aware datetime",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        due_date = parsed_due.date() if isinstance(parsed_due, datetime) else parsed_due
        if not (term_start <= due_date <= term_end):
            defer = DeadlineDefer(
                code="outside_term",
                reason=f"due date {due_date.isoformat()} outside mandate term window",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        if not quote_matches_date(candidate.quote, due_date):
            defer = DeadlineDefer(
                code="date_not_in_quote",
                reason=f"due date {due_date.isoformat()} not found in verified quote",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        course_label = candidate.course.strip()
        if (
            not _COURSE_CODE_RE.fullmatch(course_label)
            or _collapse_casefold(course_label) not in folded_doc
        ):
            defer = DeadlineDefer(
                code="course_not_grounded",
                reason="course code failed validation or is not in document text",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        title_label = candidate.title.strip()
        if (
            not (1 <= len(title_label) <= 120)
            or _has_control_or_newline(candidate.title)
            or _collapse_casefold(normalize_document_text(title_label)) not in folded_doc
        ):
            defer = DeadlineDefer(
                code="title_not_grounded",
                reason="title failed bounds/sanitization or is not verbatim in document text",
                source_doc=blob.blob_id,
                chunk_index=chunk_index,
                candidate=candidate,
            )
            defers.append(defer)
            await _log_defer(audit, defer)
            continue

        events.append(
            DeadlineEvent(
                course=course_label,
                title=title_label,
                kind=kind,
                due_iso=parsed_due,
                weight_pct=candidate.weight_pct,
                source_doc=blob.blob_id,
                source_quote=normalize_document_text(candidate.quote),
                trust_tier=trust_tier,
                tentative=False,
                alternatives=[],
            )
        )

    return DeadlineExtractionResult(
        blob_id=blob.blob_id,
        events=tuple(events),
        defers=tuple(defers),
        chunks_processed=len(chunks),
    )
