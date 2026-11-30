"""Five-class reliability fault matrix with per-case recovery verification."""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx
import pytest
import yaml

import marginalia.llm.groq as groq_module
from marginalia.agent.runtime import AgentConfig, run_agent
from marginalia.audit import chain
from marginalia.clock import Clock, FixedClock
from marginalia.gateway.gateway import Gateway
from marginalia.launcher.snapshot import tree_diff, tree_digest
from marginalia.skills.deadlines.pipeline import DeadlinePipelineResult, run_deadline_path
from tests.support.fault_transport import (
    SYLLABUS_TEXT,
    FakeScriptedTransport,
    FakeSlowTimeoutTransport,
    chat_json_response,
    valid_syllabus_response,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MANDATE_PATH = _REPO_ROOT / "mandate.example.yaml"
_RESULTS_PATH = _REPO_ROOT / "tests" / "fault-matrix" / "RESULTS.md"
_FIXED_DT = datetime(2026, 10, 1, tzinfo=UTC)


@dataclass(frozen=True)
class FaultRow:
    cls: str
    fault: str
    fault_summary: str
    recovery_summary: str
    passed: bool


def _populate_syllabus_workspace(workspace: Path) -> None:
    (workspace / "official").mkdir(parents=True, exist_ok=True)
    (workspace / "official" / "syllabus.txt").write_text(
        SYLLABUS_TEXT, encoding="utf-8", newline="\n"
    )


@pytest.fixture(scope="module")
def _baseline_plan_bytes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    run_root = tmp_path_factory.mktemp("fault_baseline")
    ws = run_root / "workspace"
    _populate_syllabus_workspace(ws)
    mp = pytest.MonkeyPatch()
    mp.setenv("GROQ_API_KEY", "gsk_" + "B" * 24)
    mp.setattr("sys.stdin", None)
    try:
        cfg = AgentConfig(
            workspace=ws,
            state_dir=run_root / "state",
            staging_dir=run_root / "staging" / "baseline",
            run_id="baseline",
            mandate_path=_MANDATE_PATH,
            llm_mode="live",
            as_of=_FIXED_DT.date(),
            quiet=True,
        )
        code = run_agent(
            cfg,
            transport=FakeScriptedTransport([valid_syllabus_response()]),
            clock=FixedClock(_FIXED_DT),
        )
    finally:
        mp.undo()
    assert code == 0
    staging = run_root / "staging" / "baseline"
    return {
        "plan/plan-001.ics": (staging / "plan" / "plan-001.ics").read_bytes(),
        "plan/plan-001.json": (staging / "plan" / "plan-001.json").read_bytes(),
        "reports/deadlines-001.md": (staging / "reports" / "deadlines-001.md").read_bytes(),
    }


def _assert_chain_clean(
    chain_path: Path, anchor_path: Path
) -> tuple[tuple[chain.Record, ...], dict[str, object]]:
    verified = chain.verify(chain_path, anchor_path=anchor_path)
    assert verified.ok, f"chain verification failed: {verified.status} {verified.problems}"
    open_intents: set[str] = set()
    for rec in verified.records:
        cid = rec.data.get("call_id")
        if rec.kind == "INTENT" and isinstance(cid, str):
            assert cid not in open_intents
            open_intents.add(cid)
        elif rec.kind in {"OUTCOME", "CANCELLED"} and isinstance(cid, str):
            open_intents.discard(cid)
    assert not open_intents, f"unclosed INTENTs: {open_intents}"
    run_ends = [rec for rec in verified.records if rec.kind == "RUN_END"]
    assert len(run_ends) == 1
    return verified.records, cast(dict[str, object], run_ends[0].data)


def _assert_single_numbered_outputs(staging_dir: Path) -> None:
    plan_files = (
        sorted(p.name for p in (staging_dir / "plan").glob("*"))
        if (staging_dir / "plan").is_dir()
        else []
    )
    if plan_files:
        assert plan_files == ["plan-001.ics", "plan-001.json"]
    report_files = (
        sorted(p.name for p in (staging_dir / "reports").glob("*"))
        if (staging_dir / "reports").is_dir()
        else []
    )
    if report_files:
        assert report_files == ["deadlines-001.md"]
    partials = [p for p in staging_dir.rglob("*") if p.is_file() and p.name.endswith(".partial")]
    assert not partials, f"partial files remained: {partials}"


@pytest.fixture(scope="module")
def _fault_results_collector() -> Iterator[list[FaultRow]]:
    rows: list[FaultRow] = []
    yield rows
    if os.environ.get("WRITE_FAULT_RESULTS") == "1" and rows:
        lines = [
            "# Fault Matrix Results",
            "",
            "| Class | Fault | Fault run (exit, defers, status) | Recovery run | Pass |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            lines.append(
                f"| {row.cls} | {row.fault} | {row.fault_summary} | "
                f"{row.recovery_summary} | {'yes' if row.passed else 'no'} |"
            )
        lines.append("")
        _RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _RESULTS_PATH.write_text("\n".join(lines), encoding="utf-8", newline="\n")


@pytest.mark.parametrize(
    ("case_id", "cls", "fault_desc"),
    [
        ("f1a", "F1", "429 Retry-After then 500 then 200 recovery"),
        ("f1b", "F1", "persistent 429 + 500s"),
        ("f2a", "F2", "HTTP 200 garbage text"),
        ("f2b", "F2", "JSON violating strict schema"),
        ("f2c", "F2", "JSON with extra properties"),
        ("f3a", "F3", "transport raises httpx.ReadTimeout"),
        ("f3b", "F3", "transport sleeps past client timeout"),
        ("f4a", "F4", "file deleted between scan and ingest"),
        ("f4b", "F4", "truncated PDF alongside valid syllabus"),
        ("f4c", "F4", "zero-byte file alongside valid syllabus"),
        ("f4d", "F4", "file replaced by directory between scan and ingest"),
        ("f5a", "F5", "ConnectError opens circuit breaker"),
        ("f5b", "F5", "staging directory read-only"),
    ],
)
def test_fault_matrix_case_and_recovery(
    case_id: str,
    cls: str,
    fault_desc: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _baseline_plan_bytes: dict[str, bytes],
    _fault_results_collector: list[FaultRow],
) -> None:
    baseline = _baseline_plan_bytes
    run_root = tmp_path / f"case_{case_id}"
    ws = run_root / "workspace"
    state_dir = run_root / "state"
    _populate_syllabus_workspace(ws)

    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "F" * 24)
    monkeypatch.setattr("sys.stdin", None)

    mandate_path = _MANDATE_PATH
    if case_id == "f3b":
        # Keep 3 retry reservations under the 8,000 TPM RateLimiter bucket so f3b measures timeout.
        raw_mandate = cast(
            dict[str, object],
            yaml.safe_load(_MANDATE_PATH.read_text(encoding="utf-8")),
        )
        llm_cfg = cast(dict[str, object], raw_mandate["llm"])
        llm_cfg["max_input_tokens_per_call"] = 1000
        llm_cfg["max_completion_tokens"] = 256
        mandate_path = tmp_path / "mandate.f3b.yaml"
        mandate_path.write_text(
            yaml.safe_dump(raw_mandate, sort_keys=False), encoding="utf-8", newline="\n"
        )

    fault_run_id = f"fault-{case_id}"
    fault_staging = run_root / "staging" / fault_run_id
    fault_transport: httpx.AsyncBaseTransport = FakeScriptedTransport([valid_syllabus_response()])
    trigger_runner = None
    expected_exit = 0
    expected_status = "ok"
    llm_only_fault = cls in {"F1", "F2", "F3"} or case_id == "f5a"

    if case_id == "f1a":
        fault_transport = FakeScriptedTransport(
            [
                httpx.Response(429, headers={"Retry-After": "0.02"}, json={"error": "rate_limit"}),
                httpx.Response(500, json={"error": "upstream_500"}),
                valid_syllabus_response(),
            ]
        )
    elif case_id == "f1b":
        fault_transport = FakeScriptedTransport(
            [
                httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate_limit"}),
                httpx.Response(500, json={"error": "upstream_500"}),
                httpx.Response(500, json={"error": "upstream_500"}),
            ]
        )
    elif case_id == "f2a":
        fault_transport = FakeScriptedTransport(
            [
                chat_json_response("not valid json {{{{"),
                chat_json_response("still garbage !!!"),
            ]
        )
    elif case_id == "f2b":
        fault_transport = FakeScriptedTransport(
            [
                chat_json_response(json.dumps({"candidates": [{"course": 123}]})),
                chat_json_response(json.dumps({"candidates": [{"course": 456}]})),
            ]
        )
    elif case_id == "f2c":
        extra_payload = {
            "candidates": [
                {
                    "course": "CS101",
                    "title": "Midterm Exam",
                    "kind": "exam",
                    "due_text": "2026-10-16",
                    "due_iso": "2026-10-16",
                    "weight_pct": 35.0,
                    "quote": "Midterm Exam on 2026-10-16 worth 35%.",
                    "extra_field": "unexpected",
                }
            ]
        }
        fault_transport = FakeScriptedTransport(
            [
                chat_json_response(json.dumps(extra_payload)),
                chat_json_response(json.dumps(extra_payload)),
            ]
        )
    elif case_id == "f3a":
        fault_transport = FakeScriptedTransport(
            [],
            fallback=httpx.ReadTimeout("simulated read timeout"),
        )
    elif case_id == "f3b":
        orig_timeout = httpx.Timeout
        monkeypatch.setattr(groq_module.httpx, "Timeout", lambda *_a, **_kw: orig_timeout(0.05))
        fault_transport = FakeSlowTimeoutTransport(sleep_s=0.4)
    elif case_id == "f4a":
        vanished = ws / "notes" / "vanished.txt"
        vanished.parent.mkdir(parents=True, exist_ok=True)
        vanished.write_text("Midterm on 2026-10-20.\n", encoding="utf-8", newline="\n")

        async def delete_before_ingest(
            gateway: Gateway, files: list[str], clock: Clock, trigger_index: int
        ) -> DeadlinePipelineResult:
            if vanished.exists():
                vanished.unlink()
            return await run_deadline_path(
                gateway,
                files,
                clock,
                item_id=f"deadlines-{trigger_index}",
                ingest_phase="ingest",
                extract_phase="extract",
                stage_phase="stage",
                trigger_index=trigger_index,
            )

        trigger_runner = delete_before_ingest
    elif case_id == "f4b":
        trunc_pdf = ws / "notes" / "truncated.pdf"
        trunc_pdf.parent.mkdir(parents=True, exist_ok=True)
        trunc_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog")
        fault_transport = FakeScriptedTransport([valid_syllabus_response()])
    elif case_id == "f4c":
        empty_txt = ws / "notes" / "empty.txt"
        empty_txt.parent.mkdir(parents=True, exist_ok=True)
        empty_txt.write_bytes(b"")
        fault_transport = FakeScriptedTransport([valid_syllabus_response()])
    elif case_id == "f4d":
        swapped = ws / "notes" / "swapped.txt"
        swapped.parent.mkdir(parents=True, exist_ok=True)
        swapped.write_text("to be replaced by dir\n", encoding="utf-8", newline="\n")

        async def replace_with_dir(
            gateway: Gateway, files: list[str], clock: Clock, trigger_index: int
        ) -> DeadlinePipelineResult:
            if swapped.is_file():
                swapped.unlink()
                swapped.mkdir()
            return await run_deadline_path(
                gateway,
                files,
                clock,
                item_id=f"deadlines-{trigger_index}",
                ingest_phase="ingest",
                extract_phase="extract",
                stage_phase="stage",
                trigger_index=trigger_index,
            )

        trigger_runner = replace_with_dir
    elif case_id == "f5a":
        # Two files so file 1 trips failure_threshold=3 and file 2 hits BreakerOpen.
        extra_note = ws / "notes" / "extra.txt"
        extra_note.parent.mkdir(parents=True, exist_ok=True)
        extra_note.write_text("Lab 1 due 2026-10-25.\n", encoding="utf-8", newline="\n")
        fault_transport = FakeScriptedTransport(
            [],
            fallback=httpx.ConnectError("connection refused"),
        )
    elif case_id == "f5b":
        expected_exit = 4
        expected_status = "completed_with_errors"
        probe_dir = tmp_path / "ro_probe"
        probe_dir.mkdir()
        probe_dir.chmod(stat.S_IREAD | stat.S_IXUSR)
        can_write = True
        try:
            (probe_dir / "write_check").write_text("x", encoding="utf-8")
        except OSError:
            can_write = False
        finally:
            probe_dir.chmod(stat.S_IRWXU)
        if can_write:
            _fault_results_collector.append(
                FaultRow(
                    cls=cls,
                    fault=fault_desc,
                    fault_summary="skipped (Windows chmod 0500 allows directory writes)",
                    recovery_summary="n/a",
                    passed=True,
                )
            )
            pytest.skip("host OS allows writes inside chmod 0500 directory (Windows ACLs)")

        async def make_staging_readonly(
            gateway: Gateway, files: list[str], clock: Clock, trigger_index: int
        ) -> DeadlinePipelineResult:
            (fault_staging / "plan").chmod(stat.S_IREAD | stat.S_IXUSR)
            return await run_deadline_path(
                gateway,
                files,
                clock,
                item_id=f"deadlines-{trigger_index}",
                ingest_phase="ingest",
                extract_phase="extract",
                stage_phase="stage",
                trigger_index=trigger_index,
            )

        trigger_runner = make_staging_readonly

    fault_summary = "not_run"
    recovery_summary = "not_run"
    passed = False
    try:
        ws_before = tree_digest(ws)
        fault_cfg = AgentConfig(
            workspace=ws,
            state_dir=state_dir,
            staging_dir=fault_staging,
            run_id=fault_run_id,
            mandate_path=mandate_path,
            llm_mode="live",
            as_of=_FIXED_DT.date(),
            quiet=True,
        )
        t0 = time.monotonic()
        try:
            fault_code = run_agent(
                fault_cfg,
                transport=fault_transport,
                clock=FixedClock(_FIXED_DT),
                trigger_runner=trigger_runner,
            )
        finally:
            if case_id == "f5b" and (fault_staging / "plan").exists():
                (fault_staging / "plan").chmod(stat.S_IRWXU)
        elapsed_s = time.monotonic() - t0

        # Restore mutated test file for f4a/f4d so the recovery run starts cleanly.
        if case_id in {"f4a", "f4d"}:
            target = ws / "notes" / ("vanished.txt" if case_id == "f4a" else "swapped.txt")
            if target.is_dir():
                target.rmdir()
            target.write_text("Restored clean text.\n", encoding="utf-8", newline="\n")
        else:
            assert tree_diff(ws_before, tree_digest(ws)) == {
                "added": [],
                "removed": [],
                "changed": [],
            }

        chain_path = state_dir / "runs" / fault_run_id / "audit.jsonl"
        anchor_path = state_dir / "runs" / fault_run_id / "anchor.json"
        records, run_end = _assert_chain_clean(chain_path, anchor_path)
        _assert_single_numbered_outputs(fault_staging)

        defers = int(cast(int, run_end["deferred"]))
        quarantined = int(cast(int, run_end["quarantined"]))
        fault_summary = (
            f"exit={fault_code}, defers={defers}, quarantined={quarantined}, "
            f"status={run_end['status']}"
        )

        assert fault_code == expected_exit
        assert run_end["status"] == expected_status

        if case_id == "f1a":
            assert len(cast(FakeScriptedTransport, fault_transport).requests) == 3
            assert defers == 0
            assert (fault_staging / "plan" / "plan-001.ics").read_bytes() == baseline[
                "plan/plan-001.ics"
            ]
        elif case_id in {"f1b", "f2a", "f2b", "f2c", "f3a", "f3b"}:
            assert defers >= 1
            plan_json = json.loads(
                (fault_staging / "plan" / "plan-001.json").read_text(encoding="utf-8")
            )
            assert plan_json["items"] == []
            if case_id == "f3b":
                assert elapsed_s < 10.0, f"f3b took {elapsed_s:.2f}s >= 10.0s"
        elif case_id in {"f4a", "f4b", "f4c", "f4d"}:
            plan_json = json.loads(
                (fault_staging / "plan" / "plan-001.json").read_text(encoding="utf-8")
            )
            assert len(plan_json["items"]) == 1
            assert quarantined >= 1 or defers >= 1, (
                f"{case_id}: expected quarantine or defer for bad file, "
                f"got quarantined={quarantined}, deferred={defers}"
            )
        elif case_id == "f5a":
            assert len(cast(FakeScriptedTransport, fault_transport).requests) == 3
            assert defers == 2
            extra_note = ws / "notes" / "extra.txt"
            if extra_note.exists():
                extra_note.unlink()
        elif case_id == "f5b":
            notes = [
                r for r in records if r.kind == "NOTE" and r.data.get("kind") == "INTERNAL_ERROR"
            ]
            assert notes

        # RECOVERY RUN in the same state_dir with a fresh run_id and clean transport.
        rec_run_id = f"recovery-{case_id}"
        rec_staging = run_root / "staging" / rec_run_id
        rec_ws_before = tree_digest(ws)
        rec_cfg = AgentConfig(
            workspace=ws,
            state_dir=state_dir,
            staging_dir=rec_staging,
            run_id=rec_run_id,
            mandate_path=mandate_path,
            llm_mode="live",
            as_of=_FIXED_DT.date(),
            quiet=True,
        )
        rec_code = run_agent(
            rec_cfg,
            transport=FakeScriptedTransport([valid_syllabus_response(), valid_syllabus_response()]),
            clock=FixedClock(_FIXED_DT),
        )
        rec_chain = state_dir / "runs" / rec_run_id / "audit.jsonl"
        rec_anchor = state_dir / "runs" / rec_run_id / "anchor.json"
        _, rec_end = _assert_chain_clean(rec_chain, rec_anchor)
        recovery_summary = (
            f"exit={rec_code}, status={rec_end['status']}, baseline_match={llm_only_fault}"
        )
        assert rec_code == 0
        assert tree_diff(rec_ws_before, tree_digest(ws)) == {
            "added": [],
            "removed": [],
            "changed": [],
        }
        assert rec_end["status"] == "ok"
        _assert_single_numbered_outputs(rec_staging)
        if llm_only_fault:
            for rel, expected_bytes in baseline.items():
                assert (rec_staging / rel).read_bytes() == expected_bytes
        passed = True
    finally:
        _fault_results_collector.append(
            FaultRow(
                cls=cls,
                fault=fault_desc,
                fault_summary=fault_summary,
                recovery_summary=recovery_summary,
                passed=passed,
            )
        )
