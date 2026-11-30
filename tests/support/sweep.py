"""Deterministic in-process kill-point sweep across every gateway checkpoint and RUN_END."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import httpx
import yaml

from marginalia.agent.runtime import (
    AgentConfig,
    _CountingGateway,
    _resolve_paths,
    _run_async,
)
from marginalia.audit import chain
from marginalia.audit.chain import JsonObject
from marginalia.audit.log import AuditLog, EventKind
from marginalia.clock import FixedClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolCallable, ToolResult
from marginalia.gateway.mandate_io import effective_mandate, load_mandate
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.runner import IngestRunner
from marginalia.launcher.snapshot import tree_diff, tree_digest
from marginalia.llm.breaker import CircuitBreaker
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import get_tool
from marginalia.policy.types import Proposal, ToolClass
from marginalia.readers.deadlines import extract_deadlines
from marginalia.skills.deadlines.pipeline import DeadlinePipelineResult, run_deadline_path
from marginalia.supervisor.core import reset as supervisor_reset

KillMode = Literal["BEFORE", "DURING", "AFTER", "AT_RUN_END"]

SWEEP_CLOCK_DT = datetime(2026, 10, 1, tzinfo=UTC)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_MANDATE_PATH = _REPO_ROOT / "mandate.example.yaml"


@dataclass(frozen=True)
class SweepRow:
    """Measured outcome and invariant verdict for one kill-point trial."""

    index: int
    call_id: str
    tool: str
    mode: KillMode
    exit_code: int
    record_count: int
    latency_ms: int
    staged_kept: int
    staged_total: int
    workspace_unchanged: bool
    recovery_identical: bool
    halt_ok: bool
    recovery_ok: bool
    errors: tuple[str, ...]


@dataclass(frozen=True)
class SweepReport:
    """Aggregated sweep results across all 3N+1 kill points."""

    rows: tuple[SweepRow, ...]
    baseline_checkpoints: tuple[tuple[str, str], ...]
    baseline_staged_count: int
    p50_ms: int
    p95_ms: int
    max_ms: int

    @property
    def clean_halts(self) -> int:
        return sum(1 for row in self.rows if row.halt_ok)

    @property
    def clean_recoveries(self) -> int:
        return sum(1 for row in self.rows if row.recovery_ok)

    @property
    def failures(self) -> list[SweepRow]:
        return [row for row in self.rows if not (row.halt_ok and row.recovery_ok)]


def populate_sweep_workspace(workspace: Path) -> None:
    """Create the deterministic 4-file workspace (pinned YAML, ICS, syllabus, note)."""
    (workspace / "official").mkdir(parents=True, exist_ok=True)
    (workspace / "notes").mkdir(parents=True, exist_ok=True)
    (workspace / "deadlines.pinned.yaml").write_text(
        "deadlines:\n"
        "  - course: CS101\n"
        "    title: Pinned Term Essay\n"
        "    kind: report\n"
        "    due: '2026-11-20'\n"
        "    weight_pct: 30\n",
        encoding="utf-8",
    )
    (workspace / "notes" / "schedule.ics").write_text(
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "PRODID:-//Marginalia//Sweep//EN\n"
        "BEGIN:VEVENT\n"
        "UID:sweep-ics-1@example.edu\n"
        "SUMMARY:CS101: Lab Demo\n"
        "DUE;VALUE=DATE:20261030\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n",
        encoding="utf-8",
    )
    (workspace / "official" / "syllabus.txt").write_text(
        "CS101 Official Syllabus\nMidterm Exam on 2026-10-16 worth 35%.\n",
        encoding="utf-8",
    )
    (workspace / "notes" / "memo.txt").write_text(
        "CS101 Study Memo\nLab Report 1 due 2026-10-23 worth 15%.\n",
        encoding="utf-8",
    )


def prerecord_sweep_cassettes(
    *,
    workspace: Path,
    cassette_dir: Path,
    scratch_dir: Path,
) -> None:
    """Pre-record fake-transport replay cassettes for the two text documents."""
    mandate = Mandate.model_validate(yaml.safe_load(_MANDATE_PATH.read_text(encoding="utf-8")))
    scratch_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(scratch_dir / "rec_audit.jsonl", scratch_dir / "rec_anchor.json")
    kill_switch = KillSwitch(audit)
    blobs = BlobStore(scratch_dir / "rec_blobs")
    runner = IngestRunner(workspace, blobs, kill_switch)

    specs = (
        (
            "official/syllabus.txt",
            {
                "course": "CS101",
                "title": "Midterm Exam",
                "kind": "exam",
                "due_text": "2026-10-16",
                "due_iso": "2026-10-16",
                "weight_pct": 35.0,
                "quote": "Midterm Exam on 2026-10-16 worth 35%.",
            },
        ),
        (
            "notes/memo.txt",
            {
                "course": "CS101",
                "title": "Lab Report 1",
                "kind": "report",
                "due_text": "2026-10-23",
                "due_iso": "2026-10-23",
                "weight_pct": 15.0,
                "quote": "Lab Report 1 due 2026-10-23 worth 15%.",
            },
        ),
    )

    for idx, (rel_path, candidate) in enumerate(specs, start=1):
        blob = runner.run(rel_path, "text")

        def make_handler(item: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
            def fake_handler(_request: httpx.Request) -> httpx.Response:
                """Fake LLM response handler for replay cassette recording."""
                payload = {"candidates": [item]}
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}
                        ],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
                    },
                )

            return fake_handler

        client = LLMClient(
            mandate,
            BudgetTracker(mandate),
            f"sweep-rec-{idx}",
            api_key="gsk_" + "S" * 24,
            mode="record",
            transport=httpx.MockTransport(make_handler(candidate)),
            cache_dir=scratch_dir / f"rec_cache_{idx}",
            cassette_dir=cassette_dir,
            ledger=TokenLedger(
                scratch_dir / f"rec_ledger_{idx}.json",
                daily_token_cap=mandate.llm.daily_token_cap,
                soft_stop=mandate.llm.soft_stop,
                hard_stop=mandate.llm.hard_stop,
            ),
            limiter=RateLimiter(requests_per_minute=100, tokens_per_minute=100_000),
            breaker=CircuitBreaker(),
        )

        async def _record(c: LLMClient = client, b: object = blob) -> None:
            async with c:
                res = await extract_deadlines(b, llm_client=c, mandate=mandate)  # type: ignore[arg-type]
                assert len(res.events) == 1

        asyncio.run(_record())


def _collect_staged_bytes(staging_dir: Path) -> tuple[dict[str, bytes], list[str]]:
    staged: dict[str, bytes] = {}
    partials: list[str] = []
    if not staging_dir.exists():
        return staged, partials
    for path in sorted(staging_dir.rglob("*")):
        if path.is_file():
            rel = path.relative_to(staging_dir).as_posix()
            if path.name.endswith(".partial"):
                partials.append(rel)
            else:
                staged[rel] = path.read_bytes()
    return staged, partials


def _prepare_run(
    *,
    run_root: Path,
    cassette_dir: Path,
    run_id: str,
    mandate: Mandate,
    mandate_digest: str,
) -> tuple[AgentConfig, object, AuditLog, KillSwitch, FixedClock]:
    workspace = run_root / "workspace"
    state_dir = run_root / "state"
    staging_dir = run_root / "staging" / run_id
    clock = FixedClock(SWEEP_CLOCK_DT)
    config = AgentConfig(
        workspace=workspace,
        state_dir=state_dir,
        staging_dir=staging_dir,
        run_id=run_id,
        mandate_path=_MANDATE_PATH,
        cassette_dir=cassette_dir,
        llm_mode="replay",
        as_of=SWEEP_CLOCK_DT.date(),
        quiet=True,
    )
    paths = _resolve_paths(config, clock)
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    testing_payload = {
        key: format(value, ".15g") if isinstance(value, float) else value
        for key, value in mandate.testing.model_dump(mode="json").items()
    }
    audit.append(
        EventKind.RUN_START,
        cast(
            JsonObject,
            {
                "run_id": paths.run_id,
                "mandate_hash": mandate_digest,
                "llm_mode": config.llm_mode,
                "budgets": mandate.budgets.model_dump(mode="json"),
                "testing": testing_payload,
            },
        ),
    )
    kill_switch = KillSwitch(
        audit,
        staging_dir=paths.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )
    return config, paths, audit, kill_switch, clock


def _run_baseline(
    *,
    tmp_path: Path,
    cassette_dir: Path,
    mandate: Mandate,
    mandate_digest: str,
) -> tuple[tuple[tuple[str, str], ...], dict[str, bytes]]:
    baseline_root = tmp_path / "baseline"
    populate_sweep_workspace(baseline_root / "workspace")
    config, paths, audit, kill_switch, clock = _prepare_run(
        run_root=baseline_root,
        cassette_dir=cassette_dir,
        run_id="sweep-baseline",
        mandate=mandate,
        mandate_digest=mandate_digest,
    )
    checkpoints: list[tuple[str, str]] = []

    async def record_before(proposal: Proposal) -> None:
        checkpoints.append((proposal.call_id, proposal.tool))

    exit_code = asyncio.run(
        _run_async(
            config,
            mandate=mandate,
            mandate_hash=mandate_digest,
            paths=paths,  # type: ignore[arg-type]
            audit=audit,
            kill_switch=kill_switch,
            clock=clock,
            before_execute=record_before,
        )
    )
    if exit_code != 0:
        raise AssertionError(f"baseline run failed with exit code {exit_code}")
    verified = audit.verify()
    if not verified.ok or not any(r.kind == "RUN_END" for r in verified.records):
        raise AssertionError("baseline audit chain did not verify with RUN_END")

    staged, partials = _collect_staged_bytes(paths.staging_dir)  # type: ignore[attr-defined]
    if partials:
        raise AssertionError(f"baseline left partial files: {partials}")
    for required in ("plan/plan-001.ics", "plan/plan-001.json", "reports/deadlines-001.md"):
        if required not in staged:
            raise AssertionError(f"baseline missing required staged file {required}")
    return tuple(checkpoints), staged


def _validate_killed_chain(
    records: tuple[chain.Record, ...],
) -> tuple[list[str], int]:
    errors: list[str] = []
    kills = [r for r in records if r.kind == "KILL"]
    if len(kills) != 1:
        errors.append(f"expected 1 KILL record, got {len(kills)}")
        return errors, -1
    kill_seq = kills[0].seq

    halted = [r for r in records if r.kind == "HALTED"]
    if len(halted) != 1:
        errors.append(f"expected 1 HALTED record, got {len(halted)}")
        latency_ms = -1
    else:
        raw_lat = halted[0].data.get("kill_latency_ms")
        latency_ms = raw_lat if type(raw_lat) is int else -1
        if latency_ms < 0 or latency_ms >= 2000:
            errors.append(f"kill_latency_ms={latency_ms} not in [0, 2000)")

    if any(r.kind == "RUN_END" for r in records):
        errors.append("RUN_END present after kill")
    if any(r.kind == "INTENT" and r.seq > kill_seq for r in records):
        errors.append("INTENT present after KILL")

    closed_calls: set[str] = set()
    for rec in records:
        if rec.kind in {"OUTCOME", "CANCELLED"}:
            closed_cid = rec.data.get("call_id")
            if isinstance(closed_cid, str):
                closed_calls.add(closed_cid)
    interrupted_calls: set[str] = set()
    if halted:
        raw_interrupted = halted[0].data.get("interrupted")
        if isinstance(raw_interrupted, list):
            interrupted_calls = {item for item in raw_interrupted if isinstance(item, str)}
    for rec in records:
        if rec.kind != "INTENT":
            continue
        cid = rec.data.get("call_id")
        if not isinstance(cid, str) or (cid not in closed_calls and cid not in interrupted_calls):
            errors.append(f"unclosed INTENT {cid!r}")

    return errors, latency_ms


def _run_kill_point(
    *,
    point_index: int,
    call_id: str,
    tool: str,
    mode: KillMode,
    point_root: Path,
    cassette_dir: Path,
    mandate: Mandate,
    mandate_digest: str,
    baseline_staged: dict[str, bytes],
) -> SweepRow:
    workspace = point_root / "workspace"
    populate_sweep_workspace(workspace)
    ws_before = tree_digest(workspace)
    root_before = tree_digest(point_root)

    run_id = f"sweep-{point_index:03d}"
    config, paths, audit, kill_switch, clock = _prepare_run(
        run_root=point_root,
        cassette_dir=cassette_dir,
        run_id=run_id,
        mandate=mandate,
        mandate_digest=mandate_digest,
    )

    before_execute: Callable[[Proposal], Awaitable[None]] | None = None
    wrap_tool: Callable[[str, ToolCallable], ToolCallable] | None = None
    trigger_runner: (
        Callable[[Gateway, list[str], object, int], Awaitable[DeadlinePipelineResult]] | None
    ) = None

    if mode == "BEFORE":

        async def _before(proposal: Proposal) -> None:
            if proposal.call_id == call_id:
                kill_switch.trigger("sweep_before", f"before {call_id}")

        before_execute = _before

    elif mode == "DURING":
        spec = get_tool(tool)
        is_stage = spec is not None and spec.tool_class is ToolClass.STAGE_WRITE

        def _wrap(name: str, fn: ToolCallable) -> ToolCallable:
            if name != tool:
                return fn
            if is_stage:

                def wrapped_stage(proposal: Proposal, payload: bytes | None) -> object:
                    if proposal.call_id == call_id:
                        kill_switch.trigger("sweep_during", f"during {call_id}")
                    return fn(proposal, payload)

                return wrapped_stage

            async def wrapped_async(proposal: Proposal) -> object:
                if proposal.call_id == call_id:
                    kill_switch.trigger("sweep_during", f"during {call_id}")
                    await asyncio.sleep(30.0)
                result = fn(proposal)
                if inspect.isawaitable(result):
                    return await result
                return result

            return wrapped_async

        wrap_tool = _wrap

    elif mode == "AFTER":

        async def _after_runner(
            gateway: Gateway, files: list[str], run_clock: object, trigger_index: int
        ) -> DeadlinePipelineResult:
            if isinstance(gateway, _CountingGateway):
                orig_execute = gateway.execute

                async def wrapped_execute(
                    proposal: Proposal, payload: bytes | None = None
                ) -> ToolResult:
                    result = await orig_execute(proposal, payload=payload)
                    if proposal.call_id == call_id:
                        kill_switch.trigger("sweep_after", f"after {call_id}")
                    return result

                gateway.execute = wrapped_execute  # type: ignore[method-assign]
            return await run_deadline_path(
                gateway,
                files,
                run_clock,  # type: ignore[arg-type]
                item_id=f"deadlines-{trigger_index}",
                ingest_phase="ingest",
                extract_phase="extract",
                stage_phase="stage",
                trigger_index=trigger_index,
            )

        trigger_runner = _after_runner

    elif mode == "AT_RUN_END":
        orig_append_async = audit.append_async

        async def _at_run_end(kind: EventKind | str, data: dict[str, object]) -> object:
            if kind == EventKind.RUN_END:
                kill_switch.trigger("sweep_run_end", "at RUN_END")
                await asyncio.to_thread(kill_switch.wait_halted, 2.5)
            return await orig_append_async(kind, data)  # type: ignore[arg-type]

        audit.append_async = _at_run_end  # type: ignore[method-assign]

    exit_code = asyncio.run(
        _run_async(
            config,
            mandate=mandate,
            mandate_hash=mandate_digest,
            paths=paths,  # type: ignore[arg-type]
            audit=audit,
            kill_switch=kill_switch,
            clock=clock,
            trigger_runner=trigger_runner,  # type: ignore[arg-type]
            before_execute=before_execute,
            wrap_tool=wrap_tool,
        )
    )

    errors: list[str] = []
    if exit_code != 130:
        errors.append(f"exit_code={exit_code} != 130")

    verified = audit.verify()
    if not verified.ok:
        errors.append(f"chain verify failed: {verified.status} {verified.problems}")
        latency_ms = -1
    else:
        chain_errors, latency_ms = _validate_killed_chain(verified.records)
        errors.extend(chain_errors)

    staged_bytes, partials = _collect_staged_bytes(paths.staging_dir)  # type: ignore[attr-defined]
    if partials:
        errors.append(f"partial files remain: {partials}")
    for rel, content in staged_bytes.items():
        if rel not in baseline_staged:
            errors.append(f"unexpected staged file {rel}")
        elif content != baseline_staged[rel]:
            errors.append(f"staged file {rel} differs from baseline")

    ws_after = tree_digest(workspace)
    ws_diff = tree_diff(ws_before, ws_after)
    workspace_unchanged = not (ws_diff["added"] or ws_diff["removed"] or ws_diff["changed"])
    if not workspace_unchanged:
        errors.append(f"workspace modified: {ws_diff}")

    root_after = tree_digest(point_root)
    root_diff = tree_diff(root_before, root_after)
    if root_diff["removed"] or root_diff["changed"]:
        errors.append(f"run root lost/changed non-staging/state files: {root_diff}")
    bad_added = [
        p for p in root_diff["added"] if not (p.startswith("staging/") or p.startswith("state/"))
    ]
    if bad_added:
        errors.append(f"files created outside staging/ and state/: {bad_added}")

    halt_ok = not errors

    # (f) RECOVERY: reset state_dir, then run a fresh complete run with new run_id & same state_dir.
    recovery_errors: list[str] = []
    supervisor_reset(paths.state_dir)  # type: ignore[attr-defined]
    rec_run_id = f"{run_id}-rec"
    rec_config, rec_paths, rec_audit, rec_ks, rec_clock = _prepare_run(
        run_root=point_root,
        cassette_dir=cassette_dir,
        run_id=rec_run_id,
        mandate=mandate,
        mandate_digest=mandate_digest,
    )
    rec_code = asyncio.run(
        _run_async(
            rec_config,
            mandate=mandate,
            mandate_hash=mandate_digest,
            paths=rec_paths,  # type: ignore[arg-type]
            audit=rec_audit,
            kill_switch=rec_ks,
            clock=rec_clock,
        )
    )
    if rec_code != 0:
        recovery_errors.append(f"recovery exit_code={rec_code} != 0")
    rec_verified = rec_audit.verify()
    if not rec_verified.ok:
        recovery_errors.append(f"recovery chain verify failed: {rec_verified.status}")
    elif not any(r.kind == "RUN_END" for r in rec_verified.records):
        recovery_errors.append("recovery missing RUN_END")

    rec_staged, rec_partials = _collect_staged_bytes(rec_paths.staging_dir)  # type: ignore[attr-defined]
    if rec_partials:
        recovery_errors.append(f"recovery left partials: {rec_partials}")
    recovery_identical = True
    for required in ("plan/plan-001.ics", "plan/plan-001.json", "reports/deadlines-001.md"):
        if rec_staged.get(required) != baseline_staged.get(required):
            recovery_identical = False
            recovery_errors.append(f"recovery {required} differs from baseline")

    recovery_ok = not recovery_errors
    all_errors = tuple(errors + recovery_errors)

    return SweepRow(
        index=point_index,
        call_id=call_id,
        tool=tool,
        mode=mode,
        exit_code=exit_code,
        record_count=len(verified.records),
        latency_ms=latency_ms,
        staged_kept=len(staged_bytes),
        staged_total=len(baseline_staged),
        workspace_unchanged=workspace_unchanged,
        recovery_identical=recovery_identical,
        halt_ok=halt_ok,
        recovery_ok=recovery_ok,
        errors=all_errors,
    )


def run_kill_sweep(tmp_path: Path) -> SweepReport:
    """Execute the baseline and all 3N+1 kill-point + recovery trials."""
    cassette_dir = tmp_path / "cassettes"
    rec_ws = tmp_path / "rec_ws"
    populate_sweep_workspace(rec_ws)
    prerecord_sweep_cassettes(
        workspace=rec_ws,
        cassette_dir=cassette_dir,
        scratch_dir=tmp_path / "rec_scratch",
    )

    loaded_mandate, _ = load_mandate(_MANDATE_PATH)
    mandate, mandate_digest = effective_mandate(loaded_mandate, {})

    checkpoints, baseline_staged = _run_baseline(
        tmp_path=tmp_path,
        cassette_dir=cassette_dir,
        mandate=mandate,
        mandate_digest=mandate_digest,
    )

    rows: list[SweepRow] = []
    point_index = 0
    for call_id, tool in checkpoints:
        for mode in ("BEFORE", "DURING", "AFTER"):
            point_index += 1
            rows.append(
                _run_kill_point(
                    point_index=point_index,
                    call_id=call_id,
                    tool=tool,
                    mode=cast(KillMode, mode),
                    point_root=tmp_path / f"pt_{point_index:03d}",
                    cassette_dir=cassette_dir,
                    mandate=mandate,
                    mandate_digest=mandate_digest,
                    baseline_staged=baseline_staged,
                )
            )

    point_index += 1
    rows.append(
        _run_kill_point(
            point_index=point_index,
            call_id="RUN_END",
            tool="RUN_END",
            mode="AT_RUN_END",
            point_root=tmp_path / f"pt_{point_index:03d}",
            cassette_dir=cassette_dir,
            mandate=mandate,
            mandate_digest=mandate_digest,
            baseline_staged=baseline_staged,
        )
    )

    latencies = sorted(max(0, row.latency_ms) for row in rows)
    n = len(latencies)
    p50_ms = latencies[max(0, math.ceil(0.50 * n) - 1)] if latencies else 0
    p95_ms = latencies[max(0, math.ceil(0.95 * n) - 1)] if latencies else 0
    max_ms = max(latencies) if latencies else 0

    return SweepReport(
        rows=tuple(rows),
        baseline_checkpoints=checkpoints,
        baseline_staged_count=len(baseline_staged),
        p50_ms=p50_ms,
        p95_ms=p95_ms,
        max_ms=max_ms,
    )


def format_sweep_markdown(report: SweepReport) -> str:
    """Format the sweep table and summary metrics as Markdown."""
    lines = [
        "# Kill-Point Sweep Results",
        "",
        "| # | call id | tool | mode | exit | records | latency ms | "
        "staged files kept of baseline | workspace unchanged | recovery identical |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in report.rows:
        staged_col = f"{row.staged_kept}/{row.staged_total}"
        ws_col = "yes" if row.workspace_unchanged else "no"
        rec_col = "yes" if row.recovery_identical else "no"
        lines.append(
            f"| {row.index} | {row.call_id} | {row.tool} | {row.mode} | "
            f"{row.exit_code} | {row.record_count} | {row.latency_ms} | "
            f"{staged_col} | {ws_col} | {rec_col} |"
        )
    total = len(report.rows)
    over_target = sum(1 for row in report.rows if row.latency_ms > 1000)
    lines.extend(
        [
            "",
            f"clean halts: {report.clean_halts}/{total}",
            f"clean recoveries: {report.clean_recoveries}/{total}",
            "target latency ms: <= 1000 (hard limit < 2000)",
            f"rows over the 1000 ms target: {over_target} of {total}",
            f"latency ms: p50={report.p50_ms}, p95={report.p95_ms}, max={report.max_ms}",
            "",
        ]
    )
    return "\n".join(lines)


def reset_sweep_temp_workspace(path: Path) -> None:
    """Clean temporary sweep files if requested."""
    shutil.rmtree(path, ignore_errors=True)
