"""Deterministic start-by planner, late-flag evaluator, and draft verification linker."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

from marginalia.clock import Clock
from marginalia.policy.mandate import Mandate
from marginalia.policy.types import FrozenModel

from .models import DeadlineEvent
from .pinned import PinnedDraftLink
from .reconcile import (
    DeadlineConflict,
    EvidenceRecord,
    ReconciliationResult,
    due_date_of,
    normalize_course,
    normalize_title,
)


class PlannedDraftVerify(FrozenModel):
    """All-day verification event derived from a linked student draft."""

    draft_path: str
    draft_filename: str
    verify_date: date


class PlannedDeadline(FrozenModel):
    """A reconciled deadline enriched with start-by date, late status, and draft verify dates."""

    event: DeadlineEvent
    due_date: date
    start_by: date
    already_late: bool
    effort_hours: int
    evidence: tuple[EvidenceRecord, ...]
    conflict: DeadlineConflict | None = None
    linked_drafts: tuple[PlannedDraftVerify, ...] = ()


class StudyPlan(FrozenModel):
    """Complete deterministic study plan produced from reconciled deadlines."""

    generated_on: date
    items: tuple[PlannedDeadline, ...] = ()
    conflicts: tuple[DeadlineConflict, ...] = ()


def _match_drafts(
    event: DeadlineEvent,
    *,
    draft_paths: Sequence[str],
    pinned_draft_links: Sequence[PinnedDraftLink],
) -> tuple[str, ...]:
    target_course = normalize_course(event.course)
    target_title = normalize_title(event.title)
    matched: list[str] = []
    seen: set[str] = set()

    for link in pinned_draft_links:
        if normalize_course(link.course) != target_course:
            continue
        if link.title and normalize_title(link.title) != target_title:
            continue
        cleaned = link.draft_path.replace("\\", "/")
        if cleaned not in seen:
            seen.add(cleaned)
            matched.append(cleaned)

    for raw_path in sorted(draft_paths):
        cleaned = raw_path.replace("\\", "/")
        parent_name = Path(cleaned).parent.name
        if parent_name and normalize_course(parent_name) == target_course:
            if cleaned not in seen:
                seen.add(cleaned)
                matched.append(cleaned)

    return tuple(matched)


def build_study_plan(
    reconciliation: ReconciliationResult,
    *,
    mandate: Mandate,
    clock: Clock,
    draft_paths: Sequence[str] = (),
    pinned_draft_links: Sequence[PinnedDraftLink] = (),
) -> StudyPlan:
    """Compute deterministic start-by dates, already_late flags, and draft verify events."""
    today = clock.now().date()
    schedule = mandate.schedule
    planned_items: list[PlannedDeadline] = []

    for item in reconciliation.items:
        event = item.event
        due_day = due_date_of(event.due_iso)
        effort_hours = int(getattr(schedule.effort_hours, event.kind.value))
        lead_days = math.ceil(effort_hours / schedule.study_hours_per_day)
        start_by = due_day - timedelta(days=lead_days)
        already_late = start_by < today

        linked = _match_drafts(
            event,
            draft_paths=draft_paths,
            pinned_draft_links=pinned_draft_links,
        )
        verify_date = due_day - timedelta(days=schedule.verify_lead_days)
        verify_events = tuple(
            PlannedDraftVerify(
                draft_path=draft_path,
                draft_filename=Path(draft_path).name,
                verify_date=verify_date,
            )
            for draft_path in linked
        )
        planned_items.append(
            PlannedDeadline(
                event=event,
                due_date=due_day,
                start_by=start_by,
                already_late=already_late,
                effort_hours=effort_hours,
                evidence=item.evidence,
                conflict=item.conflict,
                linked_drafts=verify_events,
            )
        )

    return StudyPlan(
        generated_on=today,
        items=tuple(planned_items),
        conflicts=reconciliation.conflicts,
    )
