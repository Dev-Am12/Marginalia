"""Pure, deterministic deadline reconciliation across trust tiers."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Literal

from marginalia.policy.types import FrozenModel
from marginalia.skills.deadlines.models import (
    DeadlineAlternative,
    DeadlineEvent,
    TrustTier,
)

from .tiers import tier_rank

_WHITESPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def normalize_course(course: str) -> str:
    """Normalize a course code for grouping and draft matching."""
    cleaned = _CONTROL.sub("", course)
    return _WHITESPACE.sub("", cleaned.strip()).casefold()


def normalize_title(title: str) -> str:
    """Normalize a deadline title for grouping."""
    cleaned = _CONTROL.sub(" ", title)
    return _WHITESPACE.sub(" ", cleaned.strip()).casefold()


def due_date_of(due_iso: datetime | date) -> date:
    """Extract the calendar date from a date or timezone-aware datetime."""
    return due_iso.date() if isinstance(due_iso, datetime) else due_iso


def _due_sort_key(due_iso: datetime | date) -> tuple[date, str]:
    if isinstance(due_iso, datetime):
        return (due_iso.date(), due_iso.astimezone(UTC).isoformat())
    return (due_iso, "")


class EvidenceRecord(FrozenModel):
    """Provenance record for a deadline sighting considered during reconciliation."""

    due_iso: datetime | date
    due_date: date
    trust_tier: TrustTier
    source_doc: str
    source_quote: str
    applied: bool


class DeadlineConflict(FrozenModel):
    """A detected equal-tier or lower-tier date conflict for a deadline."""

    kind: Literal["equal_tier", "lower_tier"]
    course: str
    title: str
    winning_due: datetime | date
    winning_tier: TrustTier
    evidence: tuple[EvidenceRecord, ...]


class ReconciledDeadline(FrozenModel):
    """Winning deadline event together with its full evidence and optional conflict."""

    event: DeadlineEvent
    evidence: tuple[EvidenceRecord, ...]
    conflict: DeadlineConflict | None = None


class ReconciliationResult(FrozenModel):
    """Complete deterministic output of deadline reconciliation."""

    items: tuple[ReconciledDeadline, ...] = ()
    conflicts: tuple[DeadlineConflict, ...] = ()


def reconcile_deadlines(events: Sequence[DeadlineEvent]) -> ReconciliationResult:
    """Reconcile candidate deadlines deterministically by trust tier and earliest date."""
    grouped: dict[tuple[str, str], list[DeadlineEvent]] = defaultdict(list)
    for event in events:
        grouped[(normalize_course(event.course), normalize_title(event.title))].append(event)

    reconciled_items: list[ReconciledDeadline] = []
    all_conflicts: list[DeadlineConflict] = []

    for group_key in sorted(grouped):
        group = grouped[group_key]
        best_rank = min(tier_rank(item.trust_tier) for item in group)
        top_tier = sorted(
            (item for item in group if tier_rank(item.trust_tier) == best_rank),
            key=lambda item: (*_due_sort_key(item.due_iso), item.source_doc, item.source_quote),
        )
        lower_tier = sorted(
            (item for item in group if tier_rank(item.trust_tier) > best_rank),
            key=lambda item: (
                tier_rank(item.trust_tier),
                *_due_sort_key(item.due_iso),
                item.source_doc,
                item.source_quote,
            ),
        )

        winner = top_tier[0]
        winner_date = due_date_of(winner.due_iso)
        top_dates = {due_date_of(item.due_iso) for item in top_tier}
        top_times = {
            item.due_iso.astimezone(UTC).isoformat()
            for item in top_tier
            if isinstance(item.due_iso, datetime)
        }
        has_equal_conflict = len(top_dates) > 1 or (len(top_dates) == 1 and len(top_times) > 1)
        has_lower_conflict = any(due_date_of(item.due_iso) != winner_date for item in lower_tier)

        evidence_list: list[EvidenceRecord] = []
        alternatives: list[DeadlineAlternative] = list(winner.alternatives)

        for idx, item in enumerate(top_tier):
            is_winner = idx == 0
            evidence_list.append(
                EvidenceRecord(
                    due_iso=item.due_iso,
                    due_date=due_date_of(item.due_iso),
                    trust_tier=item.trust_tier,
                    source_doc=item.source_doc,
                    source_quote=item.source_quote,
                    applied=is_winner,
                )
            )
            if not is_winner and (
                due_date_of(item.due_iso) != winner_date or item.due_iso != winner.due_iso
            ):
                alternatives.append(
                    DeadlineAlternative(
                        due_iso=item.due_iso,
                        source_doc=item.source_doc,
                        source_quote=item.source_quote,
                        trust_tier=item.trust_tier,
                        weight_pct=item.weight_pct,
                        tentative=True,
                    )
                )

        for item in lower_tier:
            evidence_list.append(
                EvidenceRecord(
                    due_iso=item.due_iso,
                    due_date=due_date_of(item.due_iso),
                    trust_tier=item.trust_tier,
                    source_doc=item.source_doc,
                    source_quote=item.source_quote,
                    applied=False,
                )
            )
            if due_date_of(item.due_iso) != winner_date:
                alternatives.append(
                    DeadlineAlternative(
                        due_iso=item.due_iso,
                        source_doc=item.source_doc,
                        source_quote=item.source_quote,
                        trust_tier=item.trust_tier,
                        weight_pct=item.weight_pct,
                        tentative=False,
                    )
                )

        conflict: DeadlineConflict | None = None
        if has_equal_conflict or has_lower_conflict:
            conflict_kind: Literal["equal_tier", "lower_tier"] = (
                "equal_tier" if has_equal_conflict else "lower_tier"
            )
            conflict = DeadlineConflict(
                kind=conflict_kind,
                course=winner.course,
                title=winner.title,
                winning_due=winner.due_iso,
                winning_tier=winner.trust_tier,
                evidence=tuple(evidence_list),
            )
            all_conflicts.append(conflict)

        updated_winner = winner.model_copy(
            update={
                "tentative": winner.tentative or has_equal_conflict,
                "alternatives": alternatives,
            }
        )
        reconciled_items.append(
            ReconciledDeadline(
                event=updated_winner,
                evidence=tuple(evidence_list),
                conflict=conflict,
            )
        )

    reconciled_items.sort(
        key=lambda item: (
            due_date_of(item.event.due_iso),
            normalize_course(item.event.course),
            normalize_title(item.event.title),
        )
    )
    all_conflicts.sort(
        key=lambda item: (
            due_date_of(item.winning_due),
            normalize_course(item.course),
            normalize_title(item.title),
        )
    )
    return ReconciliationResult(
        items=tuple(reconciled_items),
        conflicts=tuple(all_conflicts),
    )
