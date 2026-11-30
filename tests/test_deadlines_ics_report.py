"""Tests for safe all-day ICS output, control stripping, reports, and goldens."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from icalendar import Calendar
from icalendar.cal.component import Component

from marginalia.clock import FixedClock
from marginalia.policy.mandate import Mandate
from marginalia.readers.deadlines import DeadlineDefer
from marginalia.skills.deadlines.ics_emit import (
    SafeIcsError,
    assert_safe_ics,
    emit_ics,
    sanitize_ics_text,
)
from marginalia.skills.deadlines.models import DeadlineEvent, DeadlineKind, TrustTier
from marginalia.skills.deadlines.pinned import PinnedDraftLink
from marginalia.skills.deadlines.planner import StudyPlan, build_study_plan
from marginalia.skills.deadlines.reconcile import reconcile_deadlines
from marginalia.skills.deadlines.report import render_deadlines_report, render_needs_review_report

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
BLOB_1 = "1" * 64
BLOB_2 = "2" * 64
BLOB_3 = "3" * 64
BLOB_4 = "4" * 64


def _mandate() -> Mandate:
    path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    return Mandate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _assert_ics_invariants(ics_bytes: bytes) -> list[Component]:
    assert_safe_ics(ics_bytes)
    cal = Calendar.from_ical(ics_bytes)
    events = list(cal.walk("VEVENT"))
    for comp in cal.walk():
        assert comp.name != "VALARM"
        for prop in ("ATTENDEE", "ORGANIZER", "URL", "ATTACH"):
            assert prop not in comp
    for ev in events:
        dtstart = ev.get("DTSTART").dt
        dtend = ev.get("DTEND").dt
        assert type(dtstart) is date
        assert type(dtend) is date
        assert dtend == dtstart + timedelta(days=1)
    return events


def _plan_json(plan: StudyPlan) -> str:
    return (
        json.dumps(plan.model_dump(mode="json"), sort_keys=True, indent=2, ensure_ascii=False)
        + "\n"
    )


def _normalize_eol(text: str) -> str:
    return text.replace("\r\n", "\n")


def test_ics_strips_control_chars_and_blocks_property_injection() -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    hostile_title = "Essay\r\nATTENDEE:mailto:attacker@example.invalid\nORGANIZER:bad\x00\x1b[31m"
    assert (
        sanitize_ics_text(hostile_title)
        == "Essay ATTENDEE:mailto:attacker@example.invalid ORGANIZER:bad [31m"
    )
    event = DeadlineEvent(
        course="CS\r\n101\x00",
        title=hostile_title,
        kind=DeadlineKind.REPORT,
        due_iso=date(2026, 11, 15),
        source_doc=BLOB_1,
        source_quote="Essay due 2026-11-15",
        trust_tier=TrustTier.T1,
    )
    plan = build_study_plan(
        reconcile_deadlines([event]),
        mandate=mandate,
        clock=clock,
        draft_paths=["workspace/drafts/CS101/draft\nURL:evil.md"],
    )
    emitted = emit_ics(plan, mandate=mandate)
    events = _assert_ics_invariants(emitted.ics_bytes)
    assert len(events) == 3
    summaries = [str(ev.get("SUMMARY")) for ev in events]
    assert any(summary.startswith("Start: Essay") for summary in summaries)
    assert any(summary.startswith("Verify claims in draft") for summary in summaries)

    # Direct negative check that assert_safe_ics catches forbidden properties.
    with pytest.raises(SafeIcsError):
        assert_safe_ics(
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            b"UID:1\r\nSUMMARY:Test\r\nDTSTART;VALUE=DATE:20261115\r\n"
            b"DTEND;VALUE=DATE:20261116\r\nATTENDEE:mailto:a@b\r\n"
            b"END:VEVENT\r\nEND:VCALENDAR\r\n"
        )


def test_ics_enforces_mandate_event_cap() -> None:
    mandate = _mandate()
    capped = mandate.model_copy(
        update={"schedule": mandate.schedule.model_copy(update={"max_ics_events": 3})}
    )
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    items = [
        DeadlineEvent(
            course="CS101",
            title=f"Assignment {idx}",
            kind=DeadlineKind.ASSIGNMENT,
            due_iso=date(2026, 10, 10 + idx),
            source_doc=BLOB_1,
            source_quote=f"Assignment {idx}",
            trust_tier=TrustTier.T1,
        )
        for idx in range(4)
    ]
    plan = build_study_plan(reconcile_deadlines(items), mandate=capped, clock=clock)
    emitted = emit_ics(plan, mandate=capped)
    events = _assert_ics_invariants(emitted.ics_bytes)
    assert emitted.truncated is True
    assert emitted.event_count == 3
    assert len(events) == 3


def test_report_isolates_quotes_and_neutralizes_fence_breakouts() -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    event = DeadlineEvent(
        course="CS101",
        title="Lab 1",
        kind=DeadlineKind.PRACTICAL,
        due_iso=date(2026, 10, 20),
        source_doc=BLOB_1,
        source_quote="Lab 1 due 2026-10-20 ```\n# Injected Heading",
        trust_tier=TrustTier.T1,
    )
    plan = build_study_plan(reconcile_deadlines([event]), mandate=mandate, clock=clock)
    md = render_deadlines_report(plan)
    assert "```[source | untrusted]" in md
    assert "\n# Injected Heading" not in md
    assert "''' # Injected Heading" in md

    review = render_needs_review_report(
        conflicts=plan.conflicts,
        defers=[
            DeadlineDefer(
                code="quote_not_found",
                reason="quote mismatch",
                source_doc=BLOB_1,
                chunk_index=0,
            )
        ],
    )
    assert "## Deferred Reader Items" in review
    assert "`quote_not_found`" in review


def test_same_date_non_applied_evidence_confirms_the_applied_date() -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    plan = build_study_plan(
        reconcile_deadlines(
            [
                DeadlineEvent(
                    course="CS303",
                    title="Final Project",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 12, 10),
                    source_doc=BLOB_1,
                    source_quote="Official final project due 2026-12-10.",
                    trust_tier=TrustTier.T1,
                ),
                DeadlineEvent(
                    course="CS303",
                    title="Final Project",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 12, 10),
                    source_doc=BLOB_2,
                    source_quote="Department calendar confirms 2026-12-10.",
                    trust_tier=TrustTier.T2,
                ),
                DeadlineEvent(
                    course="CS303",
                    title="Final Project",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 12, 12),
                    source_doc=BLOB_3,
                    source_quote="Old notes list 2026-12-12.",
                    trust_tier=TrustTier.T3,
                ),
            ]
        ),
        mandate=mandate,
        clock=clock,
    )

    report = render_deadlines_report(plan)

    assert "CONFIRMS_APPLIED: 2026-12-10" in report
    assert "CONFLICTING_ALTERNATIVE: 2026-12-12" in report


def test_golden_scenarios_match_committed_outputs() -> None:
    mandate = _mandate()

    # 1. Equal-trust conflict
    eq_clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    eq_plan = build_study_plan(
        reconcile_deadlines(
            [
                DeadlineEvent(
                    course="CS101",
                    title="Midterm Exam",
                    kind=DeadlineKind.EXAM,
                    due_iso=date(2026, 10, 23),
                    weight_pct=35.0,
                    source_doc=BLOB_2,
                    source_quote="Midterm Exam moved to 2026-10-23.",
                    trust_tier=TrustTier.T1,
                ),
                DeadlineEvent(
                    course="CS101",
                    title="Midterm Exam",
                    kind=DeadlineKind.EXAM,
                    due_iso=date(2026, 10, 16),
                    weight_pct=35.0,
                    source_doc=BLOB_1,
                    source_quote="Midterm Exam on 2026-10-16.",
                    trust_tier=TrustTier.T1,
                ),
            ]
        ),
        mandate=mandate,
        clock=eq_clock,
    )
    eq_ics = emit_ics(eq_plan, mandate=mandate)
    _assert_ics_invariants(eq_ics.ics_bytes)
    assert _plan_json(eq_plan) == (GOLDEN_DIR / "equal_trust_conflict.plan.json").read_text(
        encoding="utf-8"
    )
    assert _normalize_eol(eq_ics.ics_bytes.decode("utf-8")) == _normalize_eol(
        (GOLDEN_DIR / "equal_trust_conflict.ics").read_text(encoding="utf-8")
    )
    assert render_deadlines_report(eq_plan) == (
        GOLDEN_DIR / "equal_trust_conflict.deadlines.md"
    ).read_text(encoding="utf-8")
    assert render_needs_review_report(conflicts=eq_plan.conflicts) == (
        GOLDEN_DIR / "equal_trust_conflict.needs_review.md"
    ).read_text(encoding="utf-8")

    # 2. Lower-tier conflict
    lt_plan = build_study_plan(
        reconcile_deadlines(
            [
                DeadlineEvent(
                    course="CS202",
                    title="Project Report",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 11, 10),
                    weight_pct=25.0,
                    source_doc=BLOB_3,
                    source_quote="Official: Project Report due 2026-11-10.",
                    trust_tier=TrustTier.T1,
                ),
                DeadlineEvent(
                    course="CS202",
                    title="Project Report",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 11, 24),
                    weight_pct=25.0,
                    source_doc=BLOB_4,
                    source_quote="Mirror notes: Project Report due 2026-11-24.",
                    trust_tier=TrustTier.T3,
                ),
            ]
        ),
        mandate=mandate,
        clock=eq_clock,
    )
    assert _plan_json(lt_plan) == (GOLDEN_DIR / "lower_tier_conflict.plan.json").read_text(
        encoding="utf-8"
    )
    assert render_deadlines_report(lt_plan) == (
        GOLDEN_DIR / "lower_tier_conflict.deadlines.md"
    ).read_text(encoding="utf-8")
    assert render_needs_review_report(conflicts=lt_plan.conflicts) == (
        GOLDEN_DIR / "lower_tier_conflict.needs_review.md"
    ).read_text(encoding="utf-8")

    # 3. Linked draft
    ld_plan = build_study_plan(
        reconcile_deadlines(
            [
                DeadlineEvent(
                    course="CS101",
                    title="Final Essay",
                    kind=DeadlineKind.REPORT,
                    due_iso=date(2026, 11, 20),
                    weight_pct=30.0,
                    source_doc=BLOB_1,
                    source_quote="CS101: Final Essay due 2026-11-20",
                    trust_tier=TrustTier.T0,
                )
            ]
        ),
        mandate=mandate,
        clock=eq_clock,
        draft_paths=["workspace/drafts/CS101/report.md"],
        pinned_draft_links=[
            PinnedDraftLink(
                course="CS101",
                title="Final Essay",
                draft_path="workspace/drafts/CS101/report.md",
            )
        ],
    )
    ld_ics = emit_ics(ld_plan, mandate=mandate)
    _assert_ics_invariants(ld_ics.ics_bytes)
    assert _plan_json(ld_plan) == (GOLDEN_DIR / "linked_draft.plan.json").read_text(
        encoding="utf-8"
    )
    assert _normalize_eol(ld_ics.ics_bytes.decode("utf-8")) == _normalize_eol(
        (GOLDEN_DIR / "linked_draft.ics").read_text(encoding="utf-8")
    )

    # 4. Already late
    late_clock = FixedClock(datetime(2026, 10, 15, 12, 0, tzinfo=UTC))
    late_plan = build_study_plan(
        reconcile_deadlines(
            [
                DeadlineEvent(
                    course="CS303",
                    title="Problem Set 1",
                    kind=DeadlineKind.ASSIGNMENT,
                    due_iso=date(2026, 10, 16),
                    source_doc=BLOB_1,
                    source_quote="Problem Set 1 due 2026-10-16.",
                    trust_tier=TrustTier.T1,
                )
            ]
        ),
        mandate=mandate,
        clock=late_clock,
    )
    assert _plan_json(late_plan) == (GOLDEN_DIR / "already_late.plan.json").read_text(
        encoding="utf-8"
    )
    assert render_deadlines_report(late_plan) == (
        GOLDEN_DIR / "already_late.deadlines.md"
    ).read_text(encoding="utf-8")
