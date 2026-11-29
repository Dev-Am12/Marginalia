"""Validation and conversion of user-pinned deadlines (T0)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime

from pydantic import Field, ValidationError, field_validator

from marginalia.ingest.models import IngestResult
from marginalia.policy.mandate import TermWindow
from marginalia.policy.types import FrozenModel
from marginalia.readers.deadlines import DeadlineDefer
from marginalia.skills.deadlines.models import DeadlineEvent, DeadlineKind, TrustTier

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _valid_draft_relpath(value: str) -> bool:
    if not value or value.startswith(("/", "\\")) or "\\" in value or ":" in value:
        return False
    segments = value.split("/")
    return not any(not segment or segment in {".", ".."} for segment in segments)


def _parse_due(raw: str) -> datetime | date | None:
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


class PinnedDeadlineEntry(FrozenModel):
    """Schema for one item in ``deadlines.pinned.yaml``."""

    course: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    kind: DeadlineKind
    due: str = Field(min_length=1, max_length=64)
    weight_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    draft: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("draft")
    @classmethod
    def _check_draft_path(cls, value: str | None) -> str | None:
        if value is not None and not _valid_draft_relpath(value):
            raise ValueError("draft must be a safe relative path")
        return value


class PinnedDeadlinesDocument(FrozenModel):
    """Top-level schema for ``deadlines.pinned.yaml``."""

    deadlines: list[PinnedDeadlineEntry] = Field(default_factory=list, max_length=200)


class PinnedDraftLink(FrozenModel):
    """Course/title-to-draft link declared in ``deadlines.pinned.yaml``."""

    course: str
    title: str
    draft_path: str


class PinnedParseResult(FrozenModel):
    """Parsed T0 pinned deadlines, explicit draft links, and any validation deferrals."""

    events: tuple[DeadlineEvent, ...] = ()
    draft_links: tuple[PinnedDraftLink, ...] = ()
    defers: tuple[DeadlineDefer, ...] = ()


def parse_pinned_deadlines(
    blob: IngestResult,
    *,
    term_window: TermWindow | None = None,
) -> PinnedParseResult:
    """Validate ingested ``deadlines.pinned.yaml`` JSON payload into T0 DeadlineEvents."""
    raw_text = blob.text.value.strip()
    if not raw_text or raw_text == "null":
        return PinnedParseResult()
    try:
        loaded = json.loads(raw_text)
        document = PinnedDeadlinesDocument.model_validate(loaded)
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as error:
        return PinnedParseResult(
            defers=(
                DeadlineDefer(
                    code="extraction_failed",
                    reason=f"pinned deadlines YAML schema invalid: {type(error).__name__}",
                    source_doc=blob.blob_id,
                    chunk_index=0,
                ),
            )
        )

    events: list[DeadlineEvent] = []
    draft_links: list[PinnedDraftLink] = []
    defers: list[DeadlineDefer] = []
    for index, entry in enumerate(document.deadlines):
        parsed_due = _parse_due(entry.due)
        if parsed_due is None:
            defers.append(
                DeadlineDefer(
                    code="bad_date",
                    reason=f"pinned deadline entry {index} has invalid due date",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue
        due_date = parsed_due.date() if isinstance(parsed_due, datetime) else parsed_due
        if term_window is not None and not (term_window.start <= due_date <= term_window.end):
            defers.append(
                DeadlineDefer(
                    code="outside_term",
                    reason=f"pinned deadline {due_date.isoformat()} outside mandate term window",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue
        course = entry.course.strip()
        title = entry.title.strip()
        quote = f"{course}: {title} due {entry.due.strip()}"[:300]
        events.append(
            DeadlineEvent(
                course=course,
                title=title,
                kind=entry.kind,
                due_iso=parsed_due,
                weight_pct=entry.weight_pct,
                source_doc=blob.blob_id,
                source_quote=quote,
                trust_tier=TrustTier.T0,
                tentative=False,
                alternatives=[],
            )
        )
        if entry.draft is not None:
            draft_links.append(
                PinnedDraftLink(course=course, title=title, draft_path=entry.draft.strip())
            )
    return PinnedParseResult(
        events=tuple(events),
        draft_links=tuple(draft_links),
        defers=tuple(defers),
    )
