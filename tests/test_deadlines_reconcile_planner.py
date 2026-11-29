"""Tests for trust tiers, pinned YAML schema, reconciliation, and start-by planner."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import yaml

from marginalia.clock import FixedClock
from marginalia.ingest.models import IngestResult, UntrustedText
from marginalia.policy.mandate import Mandate
from marginalia.skills.deadlines.models import DeadlineEvent, DeadlineKind, TrustTier
from marginalia.skills.deadlines.pinned import parse_pinned_deadlines
from marginalia.skills.deadlines.planner import build_study_plan
from marginalia.skills.deadlines.reconcile import reconcile_deadlines
from marginalia.skills.deadlines.tiers import classify_source_tier, tier_from_mandate, tier_rank

BLOB_1 = "1" * 64
BLOB_2 = "2" * 64
BLOB_3 = "3" * 64
BLOB_4 = "4" * 64


def _mandate() -> Mandate:
    path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    return Mandate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def test_trust_tiers_precedence_and_folder_mapping() -> None:
    mandate = _mandate()
    assert tier_from_mandate(mandate, "deadlines.pinned.yaml") is TrustTier.T0
    assert tier_from_mandate(mandate, "workspace/deadlines.pinned.yaml") is TrustTier.T0
    assert tier_from_mandate(mandate, "workspace/official/syllabus.pdf") is TrustTier.T1
    assert tier_from_mandate(mandate, "official/syllabus.pdf") is TrustTier.T1
    assert tier_from_mandate(mandate, "workspace/institutional/calendar.ics") is TrustTier.T2
    assert tier_from_mandate(mandate, "institutional/calendar.ics") is TrustTier.T2
    assert tier_from_mandate(mandate, "workspace/notes/summary.md") is TrustTier.T3
    assert classify_source_tier("unknown_folder/file.txt") is TrustTier.T3
    assert (
        tier_rank(TrustTier.T0)
        < tier_rank(TrustTier.T1)
        < tier_rank(TrustTier.T2)
        < tier_rank(TrustTier.T3)
    )


def test_pinned_yaml_validation_extracts_t0_events_draft_links_and_defers() -> None:
    mandate = _mandate()
    payload = {
        "deadlines": [
            {
                "course": "CS101",
                "title": "Term Paper",
                "kind": "report",
                "due": "2026-11-20",
                "weight_pct": 30,
                "draft": "drafts/CS101/term_paper.md",
            },
            {
                "course": "CS101",
                "title": "Out of Term",
                "kind": "exam",
                "due": "2025-02-01",
            },
            {
                "course": "CS101",
                "title": "Bad Date",
                "kind": "other",
                "due": "2026-11-20T12:00:00",
            },
        ]
    }
    import json

    blob = IngestResult(
        blob_id=BLOB_1,
        sha256=BLOB_1,
        doc_type="yaml",
        text=UntrustedText(value=json.dumps(payload)),
    )
    parsed = parse_pinned_deadlines(blob, term_window=mandate.term_window)
    assert len(parsed.events) == 1
    assert parsed.events[0].trust_tier is TrustTier.T0
    assert parsed.events[0].due_iso == date(2026, 11, 20)
    assert len(parsed.draft_links) == 1
    assert parsed.draft_links[0].draft_path == "drafts/CS101/term_paper.md"
    assert [defer.code for defer in parsed.defers] == ["outside_term", "bad_date"]

    # Path traversal in draft field must be rejected.
    bad_blob = IngestResult(
        blob_id=BLOB_2,
        sha256=BLOB_2,
        doc_type="yaml",
        text=UntrustedText(
            value=json.dumps(
                {
                    "deadlines": [
                        {
                            "course": "CS101",
                            "title": "Traversal",
                            "kind": "report",
                            "due": "2026-11-20",
                            "draft": "../secret.md",
                        }
                    ]
                }
            )
        ),
    )
    bad_parsed = parse_pinned_deadlines(bad_blob, term_window=mandate.term_window)
    assert bad_parsed.events == ()
    assert bad_parsed.defers[0].code == "extraction_failed"


def test_reconcile_equal_tier_picks_earliest_marks_tentative_and_preserves_evidence() -> None:
    e_late = DeadlineEvent(
        course="CS101",
        title="Midterm Exam",
        kind=DeadlineKind.EXAM,
        due_iso=date(2026, 10, 23),
        weight_pct=35.0,
        source_doc=BLOB_2,
        source_quote="Midterm Exam moved to 2026-10-23.",
        trust_tier=TrustTier.T1,
    )
    e_early = DeadlineEvent(
        course="CS 101",
        title="midterm  exam",
        kind=DeadlineKind.EXAM,
        due_iso=date(2026, 10, 16),
        weight_pct=35.0,
        source_doc=BLOB_1,
        source_quote="Midterm Exam on 2026-10-16.",
        trust_tier=TrustTier.T1,
    )
    result = reconcile_deadlines([e_late, e_early])
    assert len(result.items) == 1
    item = result.items[0]
    assert item.event.due_iso == date(2026, 10, 16)
    assert item.event.tentative is True
    assert len(item.event.alternatives) == 1
    assert item.event.alternatives[0].due_iso == date(2026, 10, 23)
    assert item.conflict is not None
    assert item.conflict.kind == "equal_tier"
    assert [ev.due_date for ev in item.evidence] == [date(2026, 10, 16), date(2026, 10, 23)]
    assert [ev.applied for ev in item.evidence] == [True, False]


def test_reconcile_lower_tier_conflict_is_reported_but_never_applied() -> None:
    official = DeadlineEvent(
        course="CS202",
        title="Project Report",
        kind=DeadlineKind.REPORT,
        due_iso=date(2026, 11, 10),
        weight_pct=25.0,
        source_doc=BLOB_3,
        source_quote="Official: Project Report due 2026-11-10.",
        trust_tier=TrustTier.T1,
    )
    mirror_earlier = DeadlineEvent(
        course="CS202",
        title="Project Report",
        kind=DeadlineKind.REPORT,
        due_iso=date(2026, 11, 1),
        weight_pct=25.0,
        source_doc=BLOB_4,
        source_quote="Notes: Project Report due 2026-11-01.",
        trust_tier=TrustTier.T3,
    )
    result = reconcile_deadlines([mirror_earlier, official])
    assert len(result.items) == 1
    item = result.items[0]
    assert item.event.due_iso == date(2026, 11, 10)
    assert item.event.tentative is False
    assert item.conflict is not None
    assert item.conflict.kind == "lower_tier"
    assert [ev.applied for ev in item.evidence] == [True, False]
    assert item.evidence[1].due_date == date(2026, 11, 1)


def test_planner_start_by_already_late_tunable_schedule_and_draft_link() -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 15, 12, 0, tzinfo=UTC))
    assignment = DeadlineEvent(
        course="CS101",
        title="Lab Assignment",
        kind=DeadlineKind.ASSIGNMENT,
        due_iso=date(
            2026, 10, 16
        ),  # effort 6h / 3h = 2d -> start_by 2026-10-14 (< Oct 15 => already_late)
        source_doc=BLOB_1,
        source_quote="Lab Assignment due 2026-10-16.",
        trust_tier=TrustTier.T1,
    )
    exam = DeadlineEvent(
        course="CS101",
        title="Final Exam",
        kind=DeadlineKind.EXAM,
        due_iso=date(2026, 12, 10),  # effort 10h / 3h = ceil(3.33)=4d -> start_by 2026-12-06
        source_doc=BLOB_2,
        source_quote="Final Exam on 2026-12-10.",
        trust_tier=TrustTier.T1,
    )
    plan_a = build_study_plan(
        reconcile_deadlines([assignment, exam]),
        mandate=mandate,
        clock=clock,
        draft_paths=["workspace/drafts/cs101/report.md", "workspace/drafts/CS999/other.md"],
    )
    plan_b = build_study_plan(
        reconcile_deadlines([exam, assignment]),
        mandate=mandate,
        clock=clock,
        draft_paths=["workspace/drafts/cs101/report.md", "workspace/drafts/CS999/other.md"],
    )
    assert plan_a == plan_b
    assert plan_a.items[0].start_by == date(2026, 10, 14)
    assert plan_a.items[0].already_late is True
    assert plan_a.items[0].linked_drafts[0].draft_filename == "report.md"
    assert plan_a.items[0].linked_drafts[0].verify_date == date(2026, 10, 14)
    assert plan_a.items[1].start_by == date(2026, 12, 6)
    assert plan_a.items[1].already_late is False

    # Tunable mandate schedule overrides effort_hours and study_hours_per_day.
    tuned = mandate.model_copy(
        update={
            "schedule": mandate.schedule.model_copy(
                update={
                    "study_hours_per_day": 5,
                    "verify_lead_days": 4,
                    "effort_hours": mandate.schedule.effort_hours.model_copy(update={"exam": 10}),
                }
            )
        }
    )
    tuned_plan = build_study_plan(
        reconcile_deadlines([exam]),
        mandate=tuned,
        clock=clock,
        draft_paths=["workspace/drafts/CS101/report.md"],
    )
    assert tuned_plan.items[0].start_by == date(2026, 12, 8)
    assert tuned_plan.items[0].linked_drafts[0].verify_date == date(2026, 12, 6)
