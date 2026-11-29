"""Validated deadline event models."""

from __future__ import annotations

import math
from datetime import date, datetime
from enum import StrEnum

from pydantic import Field, field_validator

from marginalia.policy.types import FrozenModel


class DeadlineKind(StrEnum):
    ASSIGNMENT = "assignment"
    PRACTICAL = "practical"
    REPORT = "report"
    PRESENTATION = "presentation"
    EXAM = "exam"
    OTHER = "other"


class TrustTier(StrEnum):
    T0 = "T0"
    T1 = "T1"
    T2 = "T2"
    T3 = "T3"


def _validate_due_iso(value: datetime | date) -> datetime | date:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("datetime due_iso must be timezone-aware")
        return value
    return value


def _validate_weight(value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
        raise ValueError("weight_pct must be finite")
    return value


class DeadlineAlternative(FrozenModel):
    """A conflicting or alternative deadline sighting preserved without resolution."""

    due_iso: datetime | date
    source_doc: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_quote: str = Field(min_length=1, max_length=300)
    trust_tier: TrustTier
    weight_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    tentative: bool = True

    @field_validator("due_iso")
    @classmethod
    def _due_iso_tz(cls, value: datetime | date) -> datetime | date:
        return _validate_due_iso(value)

    @field_validator("weight_pct")
    @classmethod
    def _finite_weight(cls, value: float | None) -> float | None:
        return _validate_weight(value)


class DeadlineEvent(FrozenModel):
    """A code-validated deadline anchored by a verbatim quote and blob ID."""

    course: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    kind: DeadlineKind
    due_iso: datetime | date
    weight_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    source_doc: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_quote: str = Field(min_length=1, max_length=300)
    trust_tier: TrustTier
    tentative: bool = False
    alternatives: list[DeadlineAlternative] = Field(default_factory=list)

    @field_validator("due_iso")
    @classmethod
    def _due_iso_tz(cls, value: datetime | date) -> datetime | date:
        return _validate_due_iso(value)

    @field_validator("weight_pct")
    @classmethod
    def _finite_weight(cls, value: float | None) -> float | None:
        return _validate_weight(value)
