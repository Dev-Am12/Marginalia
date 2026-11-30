"""Tests for post-run state/runs/<run_id>/RUN_SUMMARY.md generation."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from marginalia.__main__ import main as cli_main
from marginalia.audit import chain
from marginalia.audit.log import AuditLog, EventKind
from marginalia.cli.kill import run_kill
from marginalia.launcher.summary import build_run_summary_markdown
from tests.support.agent_fixtures import (
    REPO_ROOT,
    populate_agent_workspace,
    prerecord_syllabus_cassette,
)


def _mandate_path() -> Path:
    return REPO_ROOT / "mandate.example.yaml"


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _prepare_workspace(run_root: Path, scratch_dir: Path) -> tuple[Path, Path, Path]:
    workspace = run_root / "workspace"
    cassettes = run_root / "fixtures" / "cassettes"
    state_dir = run_root / "state"
    mandate_path = _mandate_path()
    populate_agent_workspace(workspace)
    prerecord_syllabus_cassette(
        workspace=workspace,
        cassette_dir=cassettes,
        mandate_path=mandate_path,
        scratch_dir=scratch_dir,
    )
    return workspace, state_dir, mandate_path


def test_launcher_writes_run_summary_for_normal_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "normal"
    workspace, state_dir, mandate_path = _prepare_workspace(run_root, tmp_path / "rec_normal")
    monkeypatch.chdir(run_root)

    code = cli_main(
        [
            "run",
            "--workspace",
            str(workspace),
            "--llm-mode",
            "replay",
            "--as-of",
            "2026-10-01",
            "--mandate",
            str(mandate_path),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ]
    )
    assert code == 0

    run_dirs = sorted(p for p in (state_dir / "runs").iterdir() if p.is_dir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    summary_path = run_dir / "RUN_SUMMARY.md"
    assert summary_path.is_file()
    staging_dir = run_root / "staging" / run_dir.name
    assert not list(staging_dir.rglob("RUN_SUMMARY.md"))

    verified = chain.verify(run_dir / "audit.jsonl", anchor_path=run_dir / "anchor.json")
    assert verified.ok
    text = summary_path.read_text(encoding="utf-8")
    assert f"run_id: `{run_dir.name}`" in text
    assert "llm_mode: `replay`" in text
    assert "ended: `RUN_END`" in text
    assert "chain_status: `VERIFIED`" in text
    assert f"chain_head: `{verified.head}`" in text
    assert "- INTENT:" in text
    assert "- OUTCOME:" in text
    assert "- DENY:" in text
    assert "- DEFER:" in text
    assert "- CANCELLED:" in text
    assert "`plan/plan-001.ics`" in text
    assert "`plan/plan-001.json`" in text
    assert "`reports/deadlines-001.md`" in text
    assert "`needs_review/needs_review-001.md`" in text
    assert "Midterm Exam on 2026-10-16" not in text


def test_launcher_writes_run_summary_for_killed_watch_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_root = tmp_path / "killed"
    workspace, state_dir, mandate_path = _prepare_workspace(run_root, tmp_path / "rec_killed")
    monkeypatch.chdir(run_root)

    def send_stop_once_started() -> None:
        ready = _wait_until(
            lambda: (
                (state_dir / "runs").is_dir()
                and any((p / "audit.jsonl").is_file() for p in (state_dir / "runs").iterdir())
                and any(
                    any(rec.kind == "OUTCOME" for rec in chain.verify(p / "audit.jsonl").records)
                    for p in (state_dir / "runs").iterdir()
                    if (p / "audit.jsonl").is_file()
                )
            ),
            timeout_s=15.0,
        )
        assert ready
        assert run_kill(state_dir, source="summary-test") == 0

    killer = threading.Thread(target=send_stop_once_started, daemon=True)
    killer.start()
    try:
        code = cli_main(
            [
                "run",
                "--workspace",
                str(workspace),
                "--watch",
                "--llm-mode",
                "replay",
                "--as-of",
                "2026-10-01",
                "--mandate",
                str(mandate_path),
                "--state-dir",
                str(state_dir),
                "--no-tui",
            ]
        )
    finally:
        killer.join(timeout=5.0)
    assert code == 130

    run_dirs = sorted(p for p in (state_dir / "runs").iterdir() if p.is_dir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    summary_path = run_dir / "RUN_SUMMARY.md"
    assert summary_path.is_file()
    verified = chain.verify(run_dir / "audit.jsonl", anchor_path=run_dir / "anchor.json")
    assert verified.ok
    text = summary_path.read_text(encoding="utf-8")
    assert "ended: `HALTED cooperative`" in text
    assert "exit_code: `130`" in text
    assert "chain_status: `VERIFIED`" in text
    assert f"chain_head: `{verified.head}`" in text
    assert "kill_trigger:" in text
    assert "kill_latency_ms:" in text


def test_build_run_summary_sanitizes_control_sequences_and_covers_forced_exit(
    tmp_path: Path,
) -> None:
    chain_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.json"
    staging_dir = tmp_path / "staging"
    (staging_dir / "plan").mkdir(parents=True)
    (staging_dir / "plan" / "plan-001.ics").write_text("secret plan body\n", encoding="utf-8")
    (staging_dir / "plan" / "staged.partial").write_text("partial", encoding="utf-8")

    audit = AuditLog(chain_path, anchor_path)
    audit.append(EventKind.RUN_START, {"run_id": "run-\x1b[31mevil\x1b[0m", "llm_mode": "replay"})
    audit.append(EventKind.INTENT, {"call_id": "call-1", "tool": "ingest_file"})
    audit.append(EventKind.CANCELLED, {"call_id": "call-1", "elapsed_ms": 12})
    audit.append(
        EventKind.DECISION,
        {"call_id": "call-2", "tool": "send_message", "action": "DENY", "rule_ids": ["M1"]},
    )
    audit.append(
        EventKind.DECISION,
        {"call_id": "call-3", "tool": "defer", "action": "DEFER", "rule_ids": ["M4"]},
    )
    audit.append(
        EventKind.FORCED_EXIT,
        {
            "trigger": "wedge\x1b]0;pwn\x07",
            "reason": "hard kill",
            "kill_latency_ms": 1234,
            "t0_source": "stop_file",
            "hard_path": True,
        },
    )

    markdown = build_run_summary_markdown(
        run_id="run-\x1b[31mevil\x1b[0m",
        chain_path=chain_path,
        anchor_path=anchor_path,
        staging_dir=staging_dir,
        exit_code=131,
    )
    assert "\x1b" not in markdown
    assert "\x07" not in markdown
    assert "ended: `FORCED_EXIT`" in markdown
    assert "chain_status: `VERIFIED (HALTED_FORCED)`" in markdown
    assert "INTENT: 1" in markdown
    assert "DENY: 1" in markdown
    assert "DEFER: 1" in markdown
    assert "CANCELLED: 1" in markdown
    assert "kill_latency_ms: `1234`" in markdown
    assert "`plan/plan-001.ics`" in markdown
    assert "staged.partial" not in markdown
    assert "secret plan body" not in markdown
