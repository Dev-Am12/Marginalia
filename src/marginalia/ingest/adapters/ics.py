"""Bounded iCalendar extraction with descriptions and extensions kept untrusted."""

from __future__ import annotations

from datetime import date, datetime

from icalendar import Calendar
from icalendar.cal.component import Component

from marginalia.ingest.limits import MAX_ICS_EVENTS
from marginalia.ingest.models import AdapterOutput, CalendarEvent, Finding, TextSpan, UntrustedText
from marginalia.ingest.sanitize import decode_utf8, sanitize_text

from . import make_output

_SAFE_FIELDS = ("SUMMARY", "DTSTART", "DTEND", "DUE", "UID", "LOCATION")


def _value(component: Component, name: str) -> UntrustedText | None:
    raw = component.get(name)
    if raw is None:
        return None
    value = getattr(raw, "dt", raw)
    if isinstance(value, (datetime, date)):
        text = value.isoformat()
    else:
        to_ical = getattr(value, "to_ical", None)
        rendered = to_ical() if callable(to_ical) else value
        text = (
            rendered.decode("utf-8", errors="replace")
            if isinstance(rendered, bytes)
            else str(rendered)
        )
    return UntrustedText(value=sanitize_text(text).text[:2_000])


def adapt_ics(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    findings: list[Finding] = []
    events: list[CalendarEvent] = []
    text_lines: list[str] = []
    quarantined: list[TextSpan] = []
    decoded, decode_finding = decode_utf8(data)
    if decode_finding is not None:
        findings.append(decode_finding)
    try:
        calendar = Calendar.from_ical(decoded)
    except Exception as error:
        return make_output(
            "ics",
            "",
            findings=(
                *findings,
                Finding(
                    kind="ICS_INVALID",
                    severity="medium",
                    detail=f"iCalendar parser rejected input ({type(error).__name__})",
                ),
            ),
            truncated=source_truncated,
        )

    for component in calendar.walk("VEVENT"):
        if len(events) >= MAX_ICS_EVENTS:
            findings.append(
                Finding(kind="ICS_EVENT_LIMIT", severity="medium", detail="Event limit reached")
            )
            break
        summary = _value(component, "SUMMARY")
        description_value = _value(component, "DESCRIPTION")
        description = description_value
        untrusted: list[UntrustedText] = []
        for key, value in component.items():
            property_name = str(key).upper()
            if not property_name.startswith("X-"):
                continue
            rendered = getattr(value, "to_ical", None)
            raw = rendered() if callable(rendered) else value
            raw_text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            safe = sanitize_text(raw_text).text[:2_000]
            untrusted.append(UntrustedText(value=safe))
            findings.append(
                Finding(
                    kind="X_PROPERTY_IGNORED",
                    detail="Non-standard iCalendar property retained as untrusted data",
                )
            )
            quarantined.append(TextSpan(kind="ICS_X_PROPERTY", text=safe[:20_000]))
        if description is not None:
            safe_description = description.value[:20_000]
            quarantined.append(TextSpan(kind="ICS_DESCRIPTION", text=safe_description))
        events.append(
            CalendarEvent(
                summary=summary,
                dtstart=_value(component, "DTSTART"),
                dtend=_value(component, "DTEND"),
                due=_value(component, "DUE"),
                uid=_value(component, "UID"),
                location=_value(component, "LOCATION"),
                description=description,
                untrusted_properties=tuple(untrusted),
            )
        )
        if summary is not None and summary.value:
            text_lines.append(summary.value)
    if source_truncated:
        findings.append(
            Finding(kind="FILE_BYTES_LIMIT", severity="medium", detail="Input was shortened")
        )
    return make_output(
        "ics",
        "\n".join(text_lines),
        findings=findings,
        quarantined_spans=quarantined,
        truncated=source_truncated or len(events) >= MAX_ICS_EVENTS,
        stats={"ics_events": len(events)},
    ).model_copy(update={"events": tuple(events)})
