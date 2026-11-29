"""Strict JSON output schemas for quarantined LLM readers."""

from __future__ import annotations

from pydantic import Field

from marginalia.llm.schema import strict_schema
from marginalia.policy.types import FrozenModel
from marginalia.skills.deadlines.models import DeadlineKind

MAX_DEADLINE_CANDIDATES = 40


class DeadlineCandidateRaw(FrozenModel):
    """Untrusted candidate record emitted by the quarantined deadline reader."""

    course: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    kind: DeadlineKind
    due_text: str = Field(min_length=1, max_length=120)
    due_iso: str = Field(min_length=1, max_length=64)
    weight_pct: float | None = Field(ge=0.0, le=100.0)
    quote: str = Field(min_length=1, max_length=300)


class DeadlineExtractionResponse(FrozenModel):
    """Strict wrapper schema for extract_deadlines LLM responses."""

    candidates: list[DeadlineCandidateRaw] = Field(max_length=MAX_DEADLINE_CANDIDATES)


DEADLINE_EXTRACTION_STRICT_SCHEMA: dict[str, object] = strict_schema(DeadlineExtractionResponse)
