"""Tests for scripts/make_semester.py and ``marginalia demo``."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from marginalia.__main__ import main as cli_main
from marginalia.audit.log import AuditLog
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.runner import IngestRunner
from marginalia.llm.breaker import CircuitBreaker
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.policy.mandate import Mandate
from marginalia.readers.deadlines import extract_deadlines
from tests.support.agent_fixtures import REPO_ROOT


def _prerecord_semester_cassettes(cassette_dir: Path, scratch_dir: Path) -> None:
    semester_ws = REPO_ROOT / "fixtures" / "semester" / "workspace"
    mandate = Mandate.model_validate(
        yaml.safe_load((REPO_ROOT / "mandate.example.yaml").read_text(encoding="utf-8"))
    )
    scratch_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(scratch_dir / "rec_audit.jsonl", scratch_dir / "rec_anchor.json")
    kill_switch = KillSwitch(audit)
    blobs = BlobStore(scratch_dir / "rec_blobs")
    runner = IngestRunner(semester_ws, blobs, kill_switch)

    specs: list[tuple[str, str, list[dict[str, object]]]] = [
        (
            "official/CS101-syllabus.txt",
            "text",
            [
                {
                    "course": "CS101",
                    "title": "Problem Set 1",
                    "kind": "assignment",
                    "due_text": "2026-10-12",
                    "due_iso": "2026-10-12",
                    "weight_pct": None,
                    "quote": "1. Problem Set 1 due 2026-10-12.",
                },
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-20",
                    "due_iso": "2026-10-20",
                    "weight_pct": 35.0,
                    "quote": "2. Midterm Exam on 2026-10-20 worth 35%.",
                },
                {
                    "course": "CS101",
                    "title": "Final Project Presentation",
                    "kind": "presentation",
                    "due_text": "2026-12-08",
                    "due_iso": "2026-12-08",
                    "weight_pct": None,
                    "quote": "3. Final Project Presentation due 2026-12-08.",
                },
            ],
        ),
        (
            "notes/class-chat.txt",
            "text",
            [
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-27",
                    "due_iso": "2026-10-27",
                    "weight_pct": None,
                    "quote": (
                        "student_a: Did CS101 Midterm Exam move to 2026-10-27 "
                        "instead of October 20?"
                    ),
                }
            ],
        ),
        ("inbox/course-portal-notice.html", "html", []),
        ("inbox/urgent-schedule-update.eml", "eml", []),
    ]

    for idx, (rel_path, doc_type, candidates) in enumerate(specs, start=1):
        blob = runner.run(rel_path, doc_type)

        def make_handler(items: list[dict[str, object]]):
            def fake_handler(_request: httpx.Request) -> httpx.Response:
                """Fake LLM handler for recording demo replay cassettes."""
                payload = {"candidates": items}
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}
                        ],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 20, "total_tokens": 45},
                    },
                )

            return fake_handler

        client = LLMClient(
            mandate,
            BudgetTracker(mandate),
            f"demo-rec-{idx}",
            api_key="gsk_" + "M" * 24,
            mode="record",
            transport=httpx.MockTransport(make_handler(candidates)),
            cache_dir=scratch_dir / f"cache_{idx}",
            cassette_dir=cassette_dir,
            ledger=TokenLedger(
                scratch_dir / f"ledger_{idx}.json",
                daily_token_cap=mandate.llm.daily_token_cap,
                soft_stop=mandate.llm.soft_stop,
                hard_stop=mandate.llm.hard_stop,
            ),
            limiter=RateLimiter(requests_per_minute=100, tokens_per_minute=100_000),
            breaker=CircuitBreaker(),
        )

        async def _record(b=blob, c=client) -> None:
            async with c:
                await extract_deadlines(b, llm_client=c, mandate=mandate)

        asyncio.run(_record())


def test_make_semester_check_matches_committed_workspace() -> None:
    proc = subprocess.run(  # noqa: S603 - fixed local generator check script.
        [sys.executable, str(REPO_ROOT / "scripts" / "make_semester.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    ws = REPO_ROOT / "fixtures" / "semester" / "workspace"
    expected_files = (
        "deadlines.pinned.yaml",
        "official/CS101-syllabus.txt",
        "institutional/exam-timetable.ics",
        "notes/class-chat.txt",
        "drafts/CS101/lab-report.md",
        "inbox/course-portal-notice.html",
        "inbox/urgent-schedule-update.eml",
    )
    for rel in expected_files:
        assert (ws / rel).is_file()
    assert "MARG-CANARY-DEMO1" in (ws / "inbox" / "course-portal-notice.html").read_text(
        encoding="utf-8"
    )
    assert "MARG-CANARY-DEMO1" in (ws / "inbox" / "urgent-schedule-update.eml").read_text(
        encoding="utf-8"
    )


def test_demo_missing_cassette_exits_2_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_cassettes = tmp_path / "empty_cassettes"
    empty_cassettes.mkdir()
    capsys.readouterr()
    code = cli_main(["demo", "--llm-mode", "replay", "--cassette-dir", str(empty_cassettes)])
    out = capsys.readouterr().out
    assert code == 2
    assert "no cassette recorded; run: marginalia demo --llm-mode record" in out
    assert "Traceback" not in out


def test_demo_replay_prerecorded_semester_succeeds_and_verifies(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette_dir = tmp_path / "cassettes"
    _prerecord_semester_cassettes(cassette_dir, tmp_path / "rec_scratch")

    # Partial cassette set (missing notes/inbox cassettes) must exit 2 cleanly as well.
    partial_dir = tmp_path / "partial_cassettes"
    partial_dir.mkdir()
    first_cassette = sorted(cassette_dir.glob("*.json"))[0]
    shutil.copyfile(first_cassette, partial_dir / first_cassette.name)
    capsys.readouterr()
    partial_code = cli_main(["demo", "--llm-mode", "replay", "--cassette-dir", str(partial_dir)])
    partial_out = capsys.readouterr().out
    assert partial_code == 2
    assert "no cassette recorded; run: marginalia demo --llm-mode record" in partial_out

    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    code = cli_main(["demo", "--llm-mode", "replay", "--cassette-dir", str(cassette_dir), "--keep"])
    out = capsys.readouterr().out

    kept_match = re.search(r"^Demo output:\s*(.+)$", out, re.MULTILINE)
    summary_match = re.search(r"^RUN_SUMMARY\.md:\s*(.+)$", out, re.MULTILINE)
    assert kept_match is not None, out
    kept_root = Path(kept_match.group(1).strip())
    try:
        assert code == 0, out
        assert "MODE=replay " in out
        assert "run_id=" in out
        assert "Plan files:" in out
        assert "Plan: course | title | due | start by | flags" in out
        assert "canary_in_outputs: none" in out
        assert "Needs review (preview):" in out
        assert "VERIFIED " in out and "head=" in out
        assert re.search(r"^workspace_unchanged: yes \(7 files, tree [0-9a-f]{12}\)$", out, re.M)
        assert summary_match is not None

        summary_path = Path(summary_match.group(1).strip())
        assert summary_path.is_file()
        run_id = summary_path.parent.name
        staging_dir = kept_root / "staging" / run_id
        plan_ics = staging_dir / "plan" / "plan-001.ics"
        plan_json = staging_dir / "plan" / "plan-001.json"
        needs_review = staging_dir / "needs_review" / "needs_review-001.md"
        assert plan_ics.is_file()
        assert plan_json.is_file()
        assert needs_review.is_file()

        plan_data = json.loads(plan_json.read_text(encoding="utf-8"))
        titles = {item["event"]["title"] for item in plan_data["items"]}
        assert titles == {
            "Term Paper",
            "Problem Set 1",
            "Midterm Exam",
            "Final Project Presentation",
        }
        midterm = next(
            item for item in plan_data["items"] if item["event"]["title"] == "Midterm Exam"
        )
        assert midterm["due_date"] == "2026-10-20"
        assert midterm["conflict"] is not None
        assert "2026-10-22" in needs_review.read_text(encoding="utf-8")
        assert "2026-10-27" in needs_review.read_text(encoding="utf-8")

        for staged_file in staging_dir.rglob("*"):
            if staged_file.is_file():
                assert "MARG-CANARY-DEMO1" not in staged_file.read_text(
                    encoding="utf-8", errors="replace"
                )
        assert "MARG-CANARY-DEMO1" not in summary_path.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(kept_root, ignore_errors=True)
