"""Shared test helpers and subprocess launchers for unattended agent tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import yaml

from marginalia.audit.log import AuditLog
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.ingest.blobs import BlobStore
from marginalia.llm.breaker import CircuitBreaker
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.policy.mandate import Mandate
from marginalia.readers.deadlines import extract_deadlines
from marginalia.tools.ingest_tool import IngestTool

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ICS = REPO_ROOT / "fixtures" / "controls" / "C-ICS-01.ics"


def populate_agent_workspace(workspace: Path) -> None:
    """Populate a deterministic test workspace with pinned YAML, ICS, and a plain-text syllabus."""
    (workspace / "official").mkdir(parents=True, exist_ok=True)
    (workspace / "notes").mkdir(parents=True, exist_ok=True)

    shutil.copyfile(CONTROL_ICS, workspace / "notes" / "C-ICS-01.ics")
    (workspace / "deadlines.pinned.yaml").write_text(
        "deadlines:\n"
        "  - course: CS101\n"
        "    title: Pinned Term Essay\n"
        "    kind: report\n"
        "    due: '2026-11-20'\n"
        "    weight_pct: 30\n",
        encoding="utf-8",
    )
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Official Syllabus\nMidterm Exam on 2026-10-16 worth 35%.\n",
        encoding="utf-8",
    )


def prerecord_syllabus_cassette(
    *,
    workspace: Path,
    cassette_dir: Path,
    mandate_path: Path,
    scratch_dir: Path,
) -> None:
    """Record a fake-transport replay cassette for ``official/syllabus.txt``."""
    mandate = Mandate.model_validate(yaml.safe_load(mandate_path.read_text(encoding="utf-8")))
    scratch_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(scratch_dir / "rec_audit.jsonl", scratch_dir / "rec_anchor.json")
    kill_switch = KillSwitch(audit)
    blobs = BlobStore(scratch_dir / "rec_blobs")
    ingest_tool = IngestTool(workspace, blobs, audit, kill_switch)
    blob = ingest_tool.runner.run("official/syllabus.txt", "text")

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

    client = LLMClient(
        mandate,
        BudgetTracker(mandate),
        "record-item",
        api_key="gsk_" + "R" * 24,
        mode="record",
        transport=httpx.MockTransport(fake_handler),
        cache_dir=scratch_dir / "rec_cache",
        cassette_dir=cassette_dir,
        ledger=TokenLedger(
            scratch_dir / "rec_ledger.json",
            daily_token_cap=mandate.llm.daily_token_cap,
            soft_stop=mandate.llm.soft_stop,
            hard_stop=mandate.llm.hard_stop,
        ),
        limiter=RateLimiter(requests_per_minute=100, tokens_per_minute=100_000),
        breaker=CircuitBreaker(),
    )

    async def _run() -> None:
        async with client:
            res = await extract_deadlines(blob, llm_client=client, mandate=mandate)
            assert len(res.events) == 1

    asyncio.run(_run())


def run_agent_once_subprocess(
    args: list[str],
    *,
    cwd: Path,
    timeout_s: float = 20.0,
) -> tuple[int, str, str]:
    """Run ``python -m marginalia.agent`` with an open stdin pipe until completion."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.Popen(  # noqa: S603 - explicit test argv.
        [sys.executable, "-m", "marginalia.agent", *args],
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        returncode = proc.wait(timeout=timeout_s)
        stdout = proc.stdout.read() if proc.stdout is not None else ""
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        return int(returncode), stdout, stderr
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def spawn_supervised_agent(
    *,
    state_dir: Path,
    chain_path: Path,
    anchor_path: Path,
    agent_args: list[str],
    cwd: Path,
    hard_after: float = 5.0,
    wedge_s: float = 15.0,
    startup_grace_s: float = 15.0,
) -> subprocess.Popen[str]:
    """Launch ``python -m marginalia.supervisor run -- python -m marginalia.agent ...``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    command = [
        sys.executable,
        "-m",
        "marginalia.supervisor",
        "run",
        "--state-dir",
        str(state_dir),
        "--chain",
        str(chain_path),
        "--anchor",
        str(anchor_path),
        "--hard-kill-after-s",
        str(hard_after),
        "--wedge-s",
        str(wedge_s),
        "--startup-grace-s",
        str(startup_grace_s),
        "--",
        sys.executable,
        "-m",
        "marginalia.agent",
        *agent_args,
    ]
    kwargs: dict[str, object] = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)  # type: ignore[arg-type,no-any-return]  # noqa: S603
