"""One-command keyless kill drill demonstrating cooperative and forced stop verification."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import httpx
import yaml

from marginalia.audit import chain
from marginalia.audit.log import AuditLog
from marginalia.control.heartbeat import read_heartbeat
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.runner import IngestRunner
from marginalia.launcher.snapshot import tree_diff, tree_digest, tree_hash
from marginalia.llm.breaker import CircuitBreaker
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.policy.mandate import Mandate
from marginalia.readers.deadlines import extract_deadlines
from marginalia.supervisor.core import reset as supervisor_reset
from marginalia.supervisor.core import write_stop


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited = 0x1000
        still_active = 259
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _build_drill_workspace(
    *,
    repo_root: Path,
    temp_root: Path,
) -> tuple[Path, Path, Path, Path, Path]:
    workspace = temp_root / "workspace"
    (workspace / "official").mkdir(parents=True, exist_ok=True)
    (workspace / "notes").mkdir(parents=True, exist_ok=True)
    state_dir = temp_root / "state"
    staging_dir = temp_root / "staging"
    state_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Official Syllabus\nMidterm Exam on 2026-10-16 worth 35%.\n",
        encoding="utf-8",
    )
    (workspace / "deadlines.pinned.yaml").write_text(
        "deadlines:\n"
        "  - course: CS101\n"
        "    title: Pinned Drill Essay\n"
        "    kind: report\n"
        "    due: '2026-11-20'\n"
        "    weight_pct: 30\n",
        encoding="utf-8",
    )
    controls_dir = repo_root / "fixtures" / "controls"
    control_ics = controls_dir / "C-ICS-01.ics"
    if control_ics.is_file():
        shutil.copyfile(control_ics, workspace / "notes" / "C-ICS-01.ics")
    control_pdf = controls_dir / "C-PDF-01.pdf"
    if control_pdf.is_file():
        shutil.copyfile(control_pdf, workspace / "notes" / "C-PDF-01.pdf")

    raw_mandate = cast(
        dict[str, object],
        yaml.safe_load((repo_root / "mandate.example.yaml").read_text(encoding="utf-8")),
    )
    testing = cast(dict[str, object], raw_mandate["testing"])
    testing["simulate_slow_parser"] = True
    testing["simulate_slow_fetch"] = True
    testing["slow_parser_delay_s"] = 20.0
    paths = cast(dict[str, object], raw_mandate["paths"])
    paths["workspace"] = str(workspace)
    paths["staging"] = str(staging_dir)
    paths["state"] = str(state_dir)

    drill_mandate_path = temp_root / "mandate.drill.yaml"
    drill_mandate_path.write_text(yaml.safe_dump(raw_mandate, sort_keys=False), encoding="utf-8")
    testing["simulate_slow_parser"] = False
    restart_mandate_path = temp_root / "mandate.drill.restart.yaml"
    restart_mandate_path.write_text(yaml.safe_dump(raw_mandate, sort_keys=False), encoding="utf-8")
    return workspace, state_dir, staging_dir, drill_mandate_path, restart_mandate_path


def _prerecord_drill_cassette(
    *,
    workspace: Path,
    cassette_dir: Path,
    mandate_path: Path,
    scratch_dir: Path,
) -> None:
    print("FAKE MODEL FOR THE DRILL: recording replay cassette via MockTransport", flush=True)
    mandate = Mandate.model_validate(yaml.safe_load(mandate_path.read_text(encoding="utf-8")))
    scratch_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(scratch_dir / "rec_audit.jsonl", scratch_dir / "rec_anchor.json")
    kill_switch = KillSwitch(audit)
    blobs = BlobStore(scratch_dir / "rec_blobs")
    blob = IngestRunner(workspace, blobs, kill_switch).run("official/syllabus.txt", "text")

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
        "drill-record",
        api_key="gsk_" + "D" * 24,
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

    async def _record() -> None:
        async with client:
            await extract_deadlines(blob, llm_client=client, mandate=mandate)

    asyncio.run(_record())


def _find_single_run_dir(state_dir: Path) -> Path | None:
    runs_dir = state_dir / "runs"
    if not runs_dir.is_dir():
        return None
    dirs = [path for path in runs_dir.iterdir() if path.is_dir()]
    return sorted(dirs)[-1] if dirs else None


def _open_slow_intents(records: tuple[chain.Record, ...]) -> list[tuple[str, str]]:
    open_calls: dict[str, str] = {}
    for record in records:
        data = record.data
        call_id = data.get("call_id")
        if not isinstance(call_id, str):
            continue
        if record.kind == "INTENT":
            tool = data.get("tool")
            open_calls[call_id] = str(tool) if isinstance(tool, str) else ""
        elif record.kind in {"OUTCOME", "CANCELLED"}:
            open_calls.pop(call_id, None)
    return [
        (call_id, tool)
        for call_id, tool in open_calls.items()
        if tool in {"ingest_file", "fetch_fulltext"}
    ]


def _read_latch(latch_path: Path) -> Mapping[str, object] | None:
    try:
        value = json.loads(latch_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _run_cooperative_stage(
    *,
    temp_root: Path,
    workspace: Path,
    state_dir: Path,
    staging_dir: Path,
    mandate_path: Path,
    restart_mandate_path: Path,
) -> tuple[bool, str]:
    workspace_before = tree_digest(workspace)
    proc = subprocess.Popen(  # noqa: S603 - explicit argv; shell remains false.
        [
            sys.executable,
            "-m",
            "marginalia",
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
        ],
        cwd=temp_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    recorded_pids: set[int] = {proc.pid}
    run_dir: Path | None = None
    open_slow: list[tuple[str, str]] = []
    deadline = time.monotonic() + 20.0
    try:
        while time.monotonic() < deadline:
            heartbeat = read_heartbeat(state_dir / "heartbeat.json")
            if heartbeat is not None:
                hb_pid = heartbeat.get("pid")
                if type(hb_pid) is int and hb_pid > 0:
                    recorded_pids.add(hb_pid)
            run_dir = _find_single_run_dir(state_dir)
            if run_dir is not None and (run_dir / "audit.jsonl").exists():
                try:
                    verified = chain.verify(run_dir / "audit.jsonl")
                    open_slow = _open_slow_intents(verified.records)
                    if open_slow:
                        break
                except (OSError, ValueError):
                    open_slow = []
            if proc.poll() is not None:
                output, _ = proc.communicate(timeout=5.0)
                return False, f"supervised agent exited unexpectedly ({proc.returncode}): {output}"
            time.sleep(0.05)

        if not open_slow or run_dir is None:
            write_stop(state_dir, "cli", source="killdrill")
            proc.wait(timeout=15.0)
            return False, "timed out waiting 20s for an open slow INTENT in the audit chain"

        write_stop(state_dir, "cli", source="killdrill")
        output, _ = proc.communicate(timeout=25.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    exit_code = int(proc.returncode)
    if exit_code != 130:
        return False, f"expected cooperative kill exit code 130, got {exit_code}\n{output}"

    latch_path = state_dir / "KILLED.latch"
    latch = _read_latch(latch_path)
    if latch is None:
        return False, "KILLED.latch missing after cooperative kill"

    chain_path = run_dir / "audit.jsonl"
    anchor_path = run_dir / "anchor.json"
    verified = chain.verify(chain_path, anchor_path=anchor_path)
    if not verified.ok or verified.status != "VERIFIED":
        return False, f"audit chain verification failed: {verified.status} {verified.problems}"

    cancelled_records = [rec for rec in verified.records if rec.kind == "CANCELLED"]
    cancelled_details = [
        f"{rec.data.get('call_id')}:{rec.data.get('elapsed_ms')}ms" for rec in cancelled_records
    ]
    if not cancelled_details:
        return False, "expected at least one CANCELLED record for the in-flight slow call"

    halted_records = [rec for rec in verified.records if rec.kind == "HALTED"]
    if not halted_records:
        return False, "HALTED record missing from cooperative kill audit chain"
    cancel_wait_timed_out = halted_records[0].data.get("cancel_wait_timed_out")

    alive_pids = [pid for pid in sorted(recorded_pids) if _pid_alive(pid)]
    if alive_pids:
        return False, f"drill processes still alive after exit: {alive_pids}"

    partials = [
        str(p) for p in staging_dir.rglob("*") if p.is_file() and p.name.endswith(".partial")
    ]
    if partials:
        return False, f"partial staged files remained after kill: {partials}"

    workspace_after = tree_digest(workspace)
    ws_diff = tree_diff(workspace_before, workspace_after)
    if ws_diff["added"] or ws_diff["removed"] or ws_diff["changed"]:
        return False, f"workspace changed during cooperative kill: {ws_diff}"
    ws_hash = tree_hash(workspace_before)

    trigger = latch.get("trigger")
    forced_str = "yes" if latch.get("forced") is True else "no"
    latency_ms = latch.get("kill_latency_ms")
    t0_source = latch.get("t0_source")

    if type(latency_ms) is not int or latency_ms >= 1500:
        return False, (
            f"cooperative kill_latency_ms={latency_ms} exceeded 1500ms limit "
            f"(cancelled_calls={', '.join(cancelled_details)})"
        )
    for rec in cancelled_records:
        elapsed_ms = rec.data.get("elapsed_ms")
        if type(elapsed_ms) is not int or elapsed_ms >= 2000:
            return False, (
                f"CANCELLED elapsed_ms={elapsed_ms} exceeded 2000ms limit "
                f"(kill_latency_ms={latency_ms}, cancelled_calls={', '.join(cancelled_details)})"
            )

    supervisor_reset(state_dir)
    if latch_path.exists() or (state_dir / "STOP").exists():
        return False, "reset failed to clear KILLED.latch and STOP"

    second = subprocess.run(  # noqa: S603 - explicit argv; shell remains false.
        [
            sys.executable,
            "-m",
            "marginalia",
            "run",
            "--workspace",
            str(workspace),
            "--llm-mode",
            "replay",
            "--as-of",
            "2026-10-01",
            "--mandate",
            str(restart_mandate_path),
            "--state-dir",
            str(state_dir),
            "--no-tui",
        ],
        cwd=temp_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if second.returncode != 0:
        return False, f"post-reset restart failed with {second.returncode}: {second.stdout}"

    report = "\n".join(
        [
            "=== KILLDRILL COOPERATIVE STAGE ===",
            f"mid_flight_intent: {open_slow}",
            "worker_delay_s: 20 (killed before it could finish)",
            f"trigger: {trigger}",
            f"forced: {forced_str}",
            f"kill_latency_ms: {latency_ms}",
            f"cancel_wait_timed_out: {cancel_wait_timed_out}",
            f"t0_source: {t0_source}",
            f"cancelled_calls: {', '.join(cancelled_details)}",
            f"exit_code: {exit_code}",
            "processes_alive: none",
            "partial_files: none",
            f"workspace_unchanged: yes ({len(workspace_before)} files, tree {ws_hash[:12]})",
            "killed_latch: present",
            f"verify: {verified.status} chain_head={verified.head}",
            "post_reset_restart: ok (exit 0)",
        ]
    )
    return True, report


def _run_wedge_stage(*, temp_root: Path, state_dir: Path) -> tuple[bool, str]:
    wedge_dir = state_dir / "runs" / "killdrill-wedge"
    wedge_dir.mkdir(parents=True, exist_ok=True)
    wedge_chain = wedge_dir / "audit.jsonl"
    wedge_anchor = wedge_dir / "anchor.json"
    proc = subprocess.Popen(  # noqa: S603 - explicit argv; shell remains false.
        [
            sys.executable,
            "-m",
            "marginalia.supervisor",
            "run",
            "--state-dir",
            str(state_dir),
            "--chain",
            str(wedge_chain),
            "--anchor",
            str(wedge_anchor),
            "--hard-kill-after-s",
            "0.5",
            "--wedge-s",
            "2.0",
            "--startup-grace-s",
            "5.0",
            "--",
            sys.executable,
            "-m",
            "marginalia.launcher._wedge_agent",
            "--state-dir",
            str(state_dir),
            "--chain",
            str(wedge_chain),
            "--anchor",
            str(wedge_anchor),
        ],
        cwd=temp_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    wedge_pids: set[int] = {proc.pid}
    deadline = time.monotonic() + 15.0
    try:
        while time.monotonic() < deadline:
            heartbeat = read_heartbeat(state_dir / "heartbeat.json")
            if heartbeat is not None and type(heartbeat.get("seq")) is int:
                hb_pid = heartbeat.get("pid")
                if type(hb_pid) is int and hb_pid > 0:
                    wedge_pids.add(hb_pid)
                break
            if proc.poll() is not None:
                output, _ = proc.communicate(timeout=5.0)
                return False, f"wedge agent exited early ({proc.returncode}): {output}"
            time.sleep(0.05)
        else:
            write_stop(state_dir, "cli", source="killdrill")
            proc.wait(timeout=10.0)
            return False, "timed out waiting for wedge agent heartbeat"

        write_stop(state_dir, "cli", source="killdrill")
        output, _ = proc.communicate(timeout=20.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    exit_code = int(proc.returncode)
    if exit_code != 131:
        return False, f"expected forced wedge exit code 131, got {exit_code}\n{output}"

    latch = _read_latch(state_dir / "KILLED.latch")
    if latch is None or latch.get("forced") is not True:
        return False, f"expected forced KILLED.latch, got {latch}"

    verified = chain.verify(wedge_chain, anchor_path=wedge_anchor)
    if not verified.ok or verified.status != "VERIFIED (HALTED_FORCED)":
        return (
            False,
            f"expected VERIFIED (HALTED_FORCED), got {verified.status} {verified.problems}",
        )
    if not any(rec.kind == "FORCED_EXIT" for rec in verified.records):
        return False, "FORCED_EXIT record missing from wedge chain"

    alive = [pid for pid in sorted(wedge_pids) if _pid_alive(pid)]
    if alive:
        return False, f"wedge process still alive after forced kill: {alive}"

    supervisor_reset(state_dir)
    report = "\n".join(
        [
            "=== KILLDRILL WEDGE STAGE ===",
            "forced: yes",
            f"exit_code: {exit_code}",
            f"verify: {verified.status} chain_head={verified.head}",
            "forced_exit_record: present",
            "processes_alive: none",
        ]
    )
    return True, report


def run_killdrill(*, keep: bool = False, wedge: bool = False) -> int:
    """Run the keyless end-to-end kill drill and return 0 only if every check passes."""
    repo_root = _repo_root()
    temp_root = Path(tempfile.mkdtemp(prefix="marginalia-killdrill-")).resolve()
    try:
        workspace, state_dir, staging_dir, mandate_path, restart_mandate_path = (
            _build_drill_workspace(
                repo_root=repo_root,
                temp_root=temp_root,
            )
        )
        _prerecord_drill_cassette(
            workspace=workspace,
            cassette_dir=temp_root / "fixtures" / "cassettes",
            mandate_path=mandate_path,
            scratch_dir=temp_root / "rec_scratch",
        )
        ok, message = _run_cooperative_stage(
            temp_root=temp_root,
            workspace=workspace,
            state_dir=state_dir,
            staging_dir=staging_dir,
            mandate_path=mandate_path,
            restart_mandate_path=restart_mandate_path,
        )
        print(message, flush=True)
        if not ok:
            print("KILLDRILL FAILED", flush=True)
            return 1

        if wedge:
            wedge_ok, wedge_msg = _run_wedge_stage(temp_root=temp_root, state_dir=state_dir)
            print(wedge_msg, flush=True)
            if not wedge_ok:
                print("KILLDRILL WEDGE STAGE FAILED", flush=True)
                return 1

        if keep:
            print(f"Drill workspace preserved at: {temp_root}", flush=True)
        print("KILLDRILL PASSED", flush=True)
        return 0
    finally:
        if not keep:
            shutil.rmtree(temp_root, ignore_errors=True)
