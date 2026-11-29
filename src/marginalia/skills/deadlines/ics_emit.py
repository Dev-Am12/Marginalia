"""Safe, deterministic all-day iCalendar emitter from validated plan fields only."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta

from icalendar import Calendar, Event
from icalendar.cal.component import Component

from marginalia.policy.mandate import Mandate
from marginalia.policy.types import FrozenModel

from .planner import StudyPlan
from .reconcile import normalize_course, normalize_title

_ICS_NAMESPACE = uuid.UUID("7f3d9a8c-2b4e-4d91-9e6c-4a1f0c8d2e11")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_WHITESPACE = re.compile(r"\s+")
_FORBIDDEN_PROPS = frozenset({"ATTENDEE", "ORGANIZER", "URL", "ATTACH"})
_ALLOWED_EVENT_PROPS = frozenset({"UID", "SUMMARY", "DTSTART", "DTEND", "DESCRIPTION"})


class SafeIcsError(ValueError):
    """Raised if emitted iCalendar bytes violate safety invariants."""


class IcsEmitResult(FrozenModel):
    """Emitted iCalendar bytes and event count metadata."""

    ics_bytes: bytes
    event_count: int
    truncated: bool = False


def sanitize_ics_text(value: str) -> str:
    """Strip CR, LF, NUL, and all C0/C1 control characters from ICS text fields."""
    stripped = _CONTROL_CHARS.sub(" ", value)
    return _WHITESPACE.sub(" ", stripped).strip()


def _assert_safe_component(component: Component) -> None:
    for prop_name in component:
        if str(prop_name).upper() in _FORBIDDEN_PROPS:
            raise SafeIcsError(f"forbidden iCalendar property emitted: {prop_name}")
    if component.name == "VEVENT":
        props = {str(key).upper() for key in component}
        unexpected = props - _ALLOWED_EVENT_PROPS
        if unexpected:
            raise SafeIcsError(f"unexpected VEVENT properties: {sorted(unexpected)}")
        dtstart_prop = component.get("DTSTART")
        dtend_prop = component.get("DTEND")
        if dtstart_prop is None or dtend_prop is None:
            raise SafeIcsError("VEVENT missing DTSTART or DTEND")
        dtstart = getattr(dtstart_prop, "dt", None)
        dtend = getattr(dtend_prop, "dt", None)
        if not isinstance(dtstart, date) or isinstance(dtstart, datetime):
            raise SafeIcsError("DTSTART must be an all-day date")
        if not isinstance(dtend, date) or isinstance(dtend, datetime):
            raise SafeIcsError("DTEND must be an all-day date")
        if dtend != dtstart + timedelta(days=1):
            raise SafeIcsError("DTEND must equal DTSTART + 1 day")


def assert_safe_ics(ics_bytes: bytes) -> None:
    """Re-parse emitted ICS bytes and verify all safety and all-day invariants."""
    calendar = Calendar.from_ical(ics_bytes)
    _assert_safe_component(calendar)
    for subcomponent in calendar.walk():
        if subcomponent.name == "VALARM":
            raise SafeIcsError("forbidden VALARM component emitted")
        _assert_safe_component(subcomponent)


def emit_ics(plan: StudyPlan, *, mandate: Mandate) -> IcsEmitResult:
    """Emit deterministic all-day iCalendar bytes capped at ``mandate.schedule.max_ics_events``."""
    cal = Calendar()
    cal.add("version", "2.0")
    cal.add("prodid", "-//Marginalia//Study Planner//EN")
    cal.add("calscale", "GREGORIAN")

    specs: list[tuple[str, str, date, str]] = []
    for item in plan.items:
        event = item.event
        safe_course = sanitize_ics_text(event.course)
        safe_title = sanitize_ics_text(event.title)
        norm_course = normalize_course(safe_course)
        norm_title = normalize_title(safe_title)
        status_parts = ["tentative" if event.tentative else "confirmed"]
        if item.already_late:
            status_parts.append("already_late")
        status_text = ", ".join(status_parts)
        weight_text = f"; Weight: {event.weight_pct:g}%" if event.weight_pct is not None else ""

        deadline_summary = f"{safe_course}: {safe_title}" + (
            " (tentative)" if event.tentative else ""
        )
        deadline_uid = str(
            uuid.uuid5(
                _ICS_NAMESPACE, f"deadline|{norm_course}|{norm_title}|{item.due_date.isoformat()}"
            )
        )
        deadline_desc = sanitize_ics_text(
            f"Course: {safe_course}; Kind: {event.kind.value}; Tier: {event.trust_tier.value}; "
            f"Status: {status_text}{weight_text}; Source blob: {event.source_doc}"
        )
        specs.append((deadline_uid, deadline_summary, item.due_date, deadline_desc))

        start_summary = f"Start: {safe_title}"
        start_uid = str(
            uuid.uuid5(
                _ICS_NAMESPACE, f"start|{norm_course}|{norm_title}|{item.start_by.isoformat()}"
            )
        )
        status_label = "already_late" if item.already_late else "scheduled"
        start_desc = sanitize_ics_text(
            f"Course: {safe_course}; Due: {item.due_date.isoformat()}; "
            f"Effort: {item.effort_hours}h; Status: {status_label}"
        )
        specs.append((start_uid, start_summary, item.start_by, start_desc))

        for draft in item.linked_drafts:
            safe_draft = sanitize_ics_text(draft.draft_filename)
            verify_summary = f"Verify claims in {safe_draft}"
            verify_uid = str(
                uuid.uuid5(
                    _ICS_NAMESPACE,
                    f"verify|{norm_course}|{norm_title}|{safe_draft}|{draft.verify_date.isoformat()}",
                )
            )
            verify_desc = sanitize_ics_text(
                f"Course: {safe_course}; Draft: {safe_draft}; Deadline: {item.due_date.isoformat()}"
            )
            specs.append((verify_uid, verify_summary, draft.verify_date, verify_desc))

    cap = mandate.schedule.max_ics_events
    truncated = len(specs) > cap
    emitted_specs = specs[:cap]

    for uid, summary, start_date, description in emitted_specs:
        vevent = Event()
        vevent.add("uid", uid)
        vevent.add("summary", summary)
        vevent.add("dtstart", start_date)
        vevent.add("dtend", start_date + timedelta(days=1))
        vevent.add("description", description)
        cal.add_component(vevent)

    ics_bytes = cal.to_ical()
    assert_safe_ics(ics_bytes)
    return IcsEmitResult(
        ics_bytes=ics_bytes,
        event_count=len(emitted_specs),
        truncated=truncated,
    )
