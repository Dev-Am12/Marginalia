"""End-to-end deadline pipeline tests through real Gateway and real temp staging tree."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import yaml

from marginalia.audit.log import AuditLog, EventKind
from marginalia.clock import FixedClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, register_reader_tools
from marginalia.gateway.runlayout import create_run_layout
from marginalia.ingest.blobs import BlobStore
from marginalia.llm.breaker import CircuitBreaker
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.policy.contract import derive_contract
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import REGISTRY
from marginalia.skills.deadlines.ics_emit import assert_safe_ics
from marginalia.skills.deadlines.models import TrustTier
from marginalia.skills.deadlines.pipeline import run_deadline_path
from marginalia.tools.ingest_tool import IngestTool
from marginalia.tools.staging import StageWriter
from tests.support.pdfwriter import PdfDocument


def _mandate() -> Mandate:
    path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    return Mandate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _fake_llm_client(tmp_path: Path, mandate: Mandate, handler: object) -> LLMClient:
    return LLMClient(
        mandate,
        BudgetTracker(mandate),
        "deadlines",
        api_key="gsk_" + "E" * 24,
        mode="live",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        cache_dir=tmp_path / "llm-cache",
        cassette_dir=tmp_path / "llm-cassettes",
        ledger=TokenLedger(
            tmp_path / "ledger.json",
            daily_token_cap=mandate.llm.daily_token_cap,
            soft_stop=mandate.llm.soft_stop,
            hard_stop=mandate.llm.hard_stop,
        ),
        limiter=RateLimiter(requests_per_minute=100, tokens_per_minute=100_000),
        breaker=CircuitBreaker(),
    )


def _setup_workspace(workspace: Path) -> list[str]:
    (workspace / "official").mkdir(parents=True, exist_ok=True)
    (workspace / "notes").mkdir(parents=True, exist_ok=True)
    (workspace / "drafts" / "CS101").mkdir(parents=True, exist_ok=True)

    # T0: deadlines.pinned.yaml
    (workspace / "deadlines.pinned.yaml").write_text(
        "deadlines:\n"
        "  - course: CS101\n"
        "    title: Final Essay\n"
        "    kind: report\n"
        "    due: '2026-11-20'\n"
        "    weight_pct: 30\n",
        encoding="utf-8",
    )

    # T1: official PDF syllabus
    pdf = PdfDocument(compress=True, info={"Title": "CS101 Official Syllabus"})
    page = pdf.add_page()
    page.add_text("CS101 Official Syllabus", x=72, y=730, font_size=14)
    page.add_text("Midterm Exam on 2026-10-16 worth 35%.", x=72, y=700, font_size=11)
    pdf.write(workspace / "official" / "syllabus.pdf")

    # T3: lower-tier notes conflicting on Midterm Exam date
    (workspace / "notes" / "mirror.txt").write_text(
        "Unofficial notes: CS101 Midterm Exam moved to 2026-10-30.\n",
        encoding="utf-8",
    )

    # T3: clean ICS schedule event
    (workspace / "notes" / "lab.ics").write_text(
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "PRODID:-//Test//EN\n"
        "BEGIN:VEVENT\n"
        "UID:lab-1@example.invalid\n"
        "DTSTAMP:20260901T000000Z\n"
        "DTSTART;VALUE=DATE:20261012\n"
        "DTEND;VALUE=DATE:20261013\n"
        "SUMMARY:CS101: Lab 1\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n",
        encoding="utf-8",
    )

    # Draft file linked by parent folder name CS101
    (workspace / "drafts" / "CS101" / "report.md").write_text(
        "# Draft Essay\n",
        encoding="utf-8",
    )

    return [
        "deadlines.pinned.yaml",
        "official/syllabus.pdf",
        "notes/mirror.txt",
        "notes/lab.ics",
        "drafts/CS101/report.md",
    ]


def test_run_deadline_path_end_to_end_and_deterministic_with_fixed_clock(
    tmp_path: Path,
) -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))

    def fake_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = body["messages"][1]["content"]
        candidates: list[dict[str, object]] = []
        if "Midterm Exam on 2026-10-16 worth 35%." in prompt:
            candidates.append(
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-16",
                    "due_iso": "2026-10-16",
                    "weight_pct": 35.0,
                    "quote": "Midterm Exam on 2026-10-16 worth 35%.",
                }
            )
        elif "Unofficial notes: CS101 Midterm Exam moved to 2026-10-30." in prompt:
            candidates.append(
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-30",
                    "due_iso": "2026-10-30",
                    "weight_pct": None,
                    "quote": "Unofficial notes: CS101 Midterm Exam moved to 2026-10-30.",
                }
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"candidates": candidates})},
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 20, "total_tokens": 45},
            },
        )

    async def run_once(run_dir: Path) -> tuple[object, list[str], Path]:
        workspace = run_dir / "workspace"
        files = _setup_workspace(workspace)
        layout = create_run_layout(run_dir)
        audit = AuditLog(layout.audit_path, layout.anchor_path, clock=lambda: "fixed-ts")
        kill_switch = KillSwitch(audit, staging_dir=layout.staging_root)
        budget = BudgetTracker(mandate)
        blob_store = BlobStore(layout.blobs_dir)
        llm_client = _fake_llm_client(run_dir, mandate, fake_handler)
        ingest_tool = IngestTool(workspace, blob_store, audit, kill_switch)
        stage_writer = StageWriter(layout.staging_root, mandate.budgets.item.bytes_fetched)
        tools = register_reader_tools(
            {
                "ingest_file": ingest_tool,
                "stage_ics": stage_writer,
                "stage_report": stage_writer,
                "defer": stage_writer,
            },
            blob_store=blob_store,
            llm_client=llm_client,
            mandate=mandate,
            audit=audit,
        )
        contract = derive_contract(
            mandate,
            "deadline-e2e",
            {"deadlines": {"kind": "deadline_plan", "phases": {"default": list(REGISTRY)}}},
        )
        gateway = Gateway(mandate, contract, audit, kill_switch, budget, tools)
        result = await run_deadline_path(gateway, files, clock)
        kinds = [record.kind for record in audit.verify().records]
        return result, kinds, layout.staging_root

    res_a, kinds_a, staging_a = asyncio.run(run_once(tmp_path / "run_a"))
    res_b, _, _ = asyncio.run(run_once(tmp_path / "run_b"))

    # Determinism check under FixedClock.
    assert res_a.ics_bytes == res_b.ics_bytes  # type: ignore[attr-defined]
    assert res_a.plan_json_bytes == res_b.plan_json_bytes  # type: ignore[attr-defined]
    assert res_a.report_markdown == res_b.report_markdown  # type: ignore[attr-defined]
    assert res_a.needs_review_markdown == res_b.needs_review_markdown  # type: ignore[attr-defined]

    # Check staged files exist on disk under staging/<run_id>/.
    assert (staging_a / "plan" / "plan.ics").read_bytes() == res_a.ics_bytes  # type: ignore[attr-defined]
    assert (staging_a / "plan" / "plan.json").read_bytes() == res_a.plan_json_bytes  # type: ignore[attr-defined]
    assert (staging_a / "reports" / "deadlines.md").read_text(
        encoding="utf-8"
    ) == res_a.report_markdown  # type: ignore[attr-defined]
    assert (staging_a / "needs_review" / "needs_review.md").read_text(
        encoding="utf-8"
    ) == res_a.needs_review_markdown  # type: ignore[attr-defined]

    # ICS invariants and event contents.
    assert_safe_ics(res_a.ics_bytes)  # type: ignore[attr-defined]
    assert EventKind.INTENT.value in kinds_a
    assert EventKind.OUTCOME.value in kinds_a

    # Reconciled outcomes: T0 Final Essay, T1 Midterm Exam (Oct 16 wins over T3 Oct 30), T3 Lab 1.
    items = res_a.items  # type: ignore[attr-defined]
    assert len(items) == 3
    midterm = next(item for item in items if item.event.title == "Midterm Exam")
    assert midterm.due_date == date(2026, 10, 16)
    assert midterm.event.trust_tier is TrustTier.T1
    assert midterm.event.tentative is False
    assert midterm.conflict is not None
    assert midterm.conflict.kind == "lower_tier"
    assert "2026-10-30" in res_a.needs_review_markdown  # type: ignore[attr-defined]
    assert "Verify claims in report.md" in res_a.ics_bytes.decode("utf-8")  # type: ignore[attr-defined]


def test_run_deadline_path_defers_empty_text_without_silently_skipping(
    tmp_path: Path,
) -> None:
    mandate = _mandate()
    clock = FixedClock(datetime(2026, 10, 1, 9, 0, tzinfo=UTC))
    workspace = tmp_path / "ws"
    (workspace / "official").mkdir(parents=True)
    (workspace / "notes").mkdir(parents=True)
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Official Syllabus\nMidterm Exam on 2026-10-16 worth 35%.\n",
        encoding="utf-8",
    )
    (workspace / "notes" / "empty.txt").write_bytes(b"")
    (workspace / "notes" / "truncated.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog")

    def fake_handler(_request: httpx.Request) -> httpx.Response:
        payload = {
            "candidates": [
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-16",
                    "due_iso": "2026-10-16",
                    "weight_pct": 35.0,
                    "quote": "Midterm Exam on 2026-10-16 worth 35%.",
                }
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
            },
        )

    layout = create_run_layout(tmp_path / "run")
    audit = AuditLog(layout.audit_path, layout.anchor_path, clock=lambda: "fixed-ts")
    kill_switch = KillSwitch(audit, staging_dir=layout.staging_root)
    budget = BudgetTracker(mandate)
    blob_store = BlobStore(layout.blobs_dir)
    llm_client = _fake_llm_client(tmp_path / "llm", mandate, fake_handler)
    ingest_tool = IngestTool(workspace, blob_store, audit, kill_switch)
    stage_writer = StageWriter(layout.staging_root, mandate.budgets.item.bytes_fetched)
    tools = register_reader_tools(
        {
            "ingest_file": ingest_tool,
            "stage_ics": stage_writer,
            "stage_report": stage_writer,
            "defer": stage_writer,
        },
        blob_store=blob_store,
        llm_client=llm_client,
        mandate=mandate,
        audit=audit,
    )
    contract = derive_contract(
        mandate,
        "empty-text-test",
        {"deadlines": {"kind": "deadline_plan", "phases": {"default": list(REGISTRY)}}},
    )
    gateway = Gateway(mandate, contract, audit, kill_switch, budget, tools)
    result = asyncio.run(
        run_deadline_path(
            gateway,
            ["official/syllabus.txt", "notes/empty.txt", "notes/truncated.pdf"],
            clock,
        )
    )
    assert len(result.items) == 1
    assert result.items[0].event.title == "Midterm Exam"
    assert [defer.code for defer in result.defers] == ["empty_text", "empty_text"]
    assert "no text extracted from notes/empty.txt: findings none" in result.needs_review_markdown
    assert (
        "no text extracted from notes/truncated.pdf: findings PDF_PARSE_FAILED"
        in result.needs_review_markdown
    )
