"""Unattended agent runtime composing supervisor, kill switch, audit, gateway, and planner."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal, cast

import httpx

from marginalia import __version__
from marginalia.audit.chain import JsonObject
from marginalia.audit.log import AuditLog, AuditStateError, EventKind
from marginalia.clock import Clock, SystemClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolCallable, ToolResult, build_agent_toolset
from marginalia.gateway.mandate_io import effective_mandate, load_mandate
from marginalia.gateway.runlayout import STAGING_SUBDIRS, create_run_layout
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.limits import MAX_FILE_BYTES
from marginalia.llm.client import LLMClient
from marginalia.llm.ledger import TokenLedger
from marginalia.policy.contract import RunContract, derive_contract
from marginalia.policy.mandate import Mandate
from marginalia.policy.types import Proposal
from marginalia.skills.deadlines.pipeline import DeadlinePipelineResult, run_deadline_path

from .stats import AgentStats
from .workspace import WorkspaceSnapshot, scan_workspace

TriggerRunner = Callable[
    [Gateway, list[str], Clock, int],
    Awaitable[DeadlinePipelineResult],
]


@dataclass(frozen=True)
class AgentConfig:
    """Validated runtime configuration for one agent invocation."""

    workspace: Path
    state_dir: Path | None = None
    staging_dir: Path | None = None
    run_id: str | None = None
    chain_path: Path | None = None
    anchor_path: Path | None = None
    mandate_path: Path = Path("mandate.example.yaml")
    llm_mode: Literal["replay", "live", "record"] = "replay"
    cassette_dir: Path = Path("fixtures/cassettes")
    as_of: date | None = None
    watch: bool = False
    poll_s: float = 2.0
    max_runtime_s: float | None = None
    quiet: bool = False


class _CountingGateway(Gateway):
    """Gateway subclass that tracks progress and tool statistics per executed proposal."""

    def __init__(
        self,
        mandate: Mandate,
        contract: RunContract,
        audit: AuditLog,
        kill_switch: KillSwitch,
        budget: BudgetTracker,
        tools: dict[str, ToolCallable],
        *,
        on_result: Callable[[str, ToolResult], None],
        before_execute: Callable[[Proposal], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(mandate, contract, audit, kill_switch, budget, tools)
        self._on_result = on_result
        self._before_execute = before_execute

    async def execute(self, proposal: Proposal, payload: bytes | None = None) -> ToolResult:
        if self._before_execute is not None:
            await self._before_execute(proposal)
        result = await super().execute(proposal, payload=payload)
        self._on_result(proposal.tool, result)
        return result


@dataclass(frozen=True)
class _ResolvedPaths:
    run_id: str
    state_dir: Path
    staging_dir: Path
    chain_path: Path
    anchor_path: Path
    blobs_dir: Path


def _resolve_paths(config: AgentConfig, clock: Clock) -> _ResolvedPaths:
    if config.state_dir is None and config.staging_dir is None:
        layout = create_run_layout(Path.cwd(), clock, run_id=config.run_id)
        return _ResolvedPaths(
            run_id=layout.run_id,
            state_dir=layout.state_root,
            staging_dir=layout.staging_root,
            chain_path=config.chain_path or layout.audit_path,
            anchor_path=config.anchor_path or layout.anchor_path,
            blobs_dir=layout.blobs_dir,
        )

    if config.state_dir is not None and config.staging_dir is None:
        state_root = Path(config.state_dir)
        layout = create_run_layout(
            state_root.parent,
            clock,
            run_id=config.run_id,
            state_root=state_root,
        )
        return _ResolvedPaths(
            run_id=layout.run_id,
            state_dir=layout.state_root,
            staging_dir=layout.staging_root,
            chain_path=config.chain_path or layout.audit_path,
            anchor_path=config.anchor_path or layout.anchor_path,
            blobs_dir=layout.blobs_dir,
        )

    if config.staging_dir is None:
        raise ValueError("staging_dir must not be None")
    staging_dir = Path(config.staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = staging_dir.resolve(strict=True)
    for subdir in STAGING_SUBDIRS:
        (staging_dir / subdir).mkdir(exist_ok=True)

    run_id = config.run_id or staging_dir.name
    state_dir = Path(config.state_dir) if config.state_dir is not None else Path.cwd() / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir = state_dir.resolve(strict=True)
    run_state = state_dir / "runs" / run_id
    run_state.mkdir(parents=True, exist_ok=True)
    chain_path = (
        Path(config.chain_path) if config.chain_path is not None else run_state / "audit.jsonl"
    )
    anchor_path = (
        Path(config.anchor_path) if config.anchor_path is not None else run_state / "anchor.json"
    )
    chain_path.parent.mkdir(parents=True, exist_ok=True)
    anchor_path.parent.mkdir(parents=True, exist_ok=True)
    blobs_dir = chain_path.parent / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    return _ResolvedPaths(
        run_id=run_id,
        state_dir=state_dir,
        staging_dir=staging_dir,
        chain_path=chain_path,
        anchor_path=anchor_path,
        blobs_dir=blobs_dir,
    )


def _derive_trigger_contract(mandate: Mandate, trigger_index: int) -> RunContract:
    item_id = f"deadlines-{trigger_index}"
    return derive_contract(
        mandate,
        f"trigger-{trigger_index}",
        {
            item_id: {
                "kind": "deadline_plan",
                "phases": {
                    "ingest": ["ingest_file"],
                    "extract": ["extract_deadlines"],
                    "stage": ["stage_note", "stage_ics", "stage_report", "defer", "quarantine"],
                },
            }
        },
    )


def _changed_file_count(
    previous: dict[str, tuple[int, int]],
    current: dict[str, tuple[int, int]],
) -> int:
    changed = {path for path, meta in current.items() if previous.get(path) != meta}
    removed = set(previous) - set(current)
    return len(changed | removed)


async def _default_trigger_runner(
    gateway: Gateway,
    files: list[str],
    clock: Clock,
    trigger_index: int,
) -> DeadlinePipelineResult:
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


def _build_clock(as_of: date | None, clock: Clock | None) -> Clock:
    if clock is not None:
        return clock
    if as_of is not None:
        from datetime import UTC, datetime

        from marginalia.clock import FixedClock

        return FixedClock(datetime(as_of.year, as_of.month, as_of.day, tzinfo=UTC))
    return SystemClock()


def _print_banner(llm_mode: str, run_id: str, mandate_hash: str) -> None:
    line = f"MODE={llm_mode} run_id={run_id} mandate_hash={mandate_hash[:12]}"
    if llm_mode == "replay":
        line = f"{line} REPLAY: recorded responses, no live model"
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


async def _run_async(
    config: AgentConfig,
    *,
    mandate: Mandate,
    mandate_hash: str,
    paths: _ResolvedPaths,
    audit: AuditLog,
    kill_switch: KillSwitch,
    clock: Clock,
    transport: httpx.AsyncBaseTransport | None = None,
    trigger_runner: TriggerRunner | None = None,
    before_execute: Callable[[Proposal], Awaitable[None]] | None = None,
    wrap_tool: Callable[[str, ToolCallable], ToolCallable] | None = None,
) -> int:
    """Run the async agent loop.

    ``before_execute`` and ``wrap_tool`` are optional test-only seams for
    deterministic kill-point injection.
    """
    loop = asyncio.get_running_loop()
    kill_switch.start(loop)

    progress_lock = threading.Lock()
    progress_count = 0
    rate_wait_until = 0.0

    def increment_progress() -> None:
        nonlocal progress_count
        with progress_lock:
            progress_count += 1

    def progress_fn() -> int:
        with progress_lock:
            return progress_count

    def on_rate_wait() -> None:
        nonlocal rate_wait_until
        with progress_lock:
            rate_wait_until = time.monotonic() + mandate.kill.rate_wait_beat_s + 1.0

    def rate_wait_fn() -> bool:
        with progress_lock:
            return time.monotonic() < rate_wait_until

    heartbeat = kill_switch.start_heartbeat(
        paths.state_dir / "heartbeat.json",
        progress_fn,
        rate_wait_fn,
    )

    api_key = os.environ.get("GROQ_API_KEY") if config.llm_mode in {"live", "record"} else None
    budget = BudgetTracker(mandate)
    blob_store = BlobStore(paths.blobs_dir)
    ledger = TokenLedger(
        paths.state_dir / "ledger.json",
        daily_token_cap=mandate.llm.daily_token_cap,
        soft_stop=mandate.llm.soft_stop,
        hard_stop=mandate.llm.hard_stop,
        clock=clock,
    )
    llm_client = LLMClient(
        mandate,
        budget,
        "deadlines-1",
        api_key=api_key,
        mode=config.llm_mode,
        transport=transport,
        cache_dir=paths.state_dir / "llm-cache",
        cassette_dir=config.cassette_dir,
        ledger=ledger,
        on_wait=on_rate_wait,
        clock=clock,
    )
    stats = AgentStats()

    def on_tool_result(tool: str, result: ToolResult) -> None:
        stats.record_tool_result(tool, result)
        increment_progress()

    tools = build_agent_toolset(
        workspace_root=config.workspace,
        staging_run_dir=paths.staging_dir,
        blob_store=blob_store,
        audit=audit,
        kill_switch=kill_switch,
        llm_client=llm_client,
        mandate=mandate,
    )
    if wrap_tool is not None:
        tools = {name: wrap_tool(name, fn) for name, fn in tools.items()}
    gateway = _CountingGateway(
        mandate,
        _derive_trigger_contract(mandate, 1),
        audit,
        kill_switch,
        budget,
        tools,
        on_result=on_tool_result,
        before_execute=before_execute,
    )

    logged_oversize: set[tuple[str, int]] = set()
    runner = trigger_runner or _default_trigger_runner

    async def log_skipped(snapshot: WorkspaceSnapshot) -> None:
        for item in snapshot.skipped:
            if item.reason != "oversize":
                continue
            key = (item.path, item.size)
            if key in logged_oversize:
                continue
            logged_oversize.add(key)
            await audit.append_async(
                EventKind.NOTE,
                {
                    "kind": "WORKSPACE_FILE_IGNORED",
                    "path": item.path,
                    "size": item.size,
                    "reason": item.reason,
                },
            )

    async def execute_trigger(trigger_index: int, snapshot: WorkspaceSnapshot) -> None:
        stats.triggers += 1
        gateway.contract = _derive_trigger_contract(mandate, trigger_index)
        llm_client.item_id = f"deadlines-{trigger_index}"
        await log_skipped(snapshot)
        files = [entry.path for entry in snapshot.entries]
        try:
            result = await runner(gateway, files, clock, trigger_index)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            if not isinstance(error, Exception):
                raise
            if kill_switch.is_killed():
                return
            stats.internal_errors += 1
            await audit.append_async(
                EventKind.NOTE,
                {
                    "kind": "INTERNAL_ERROR",
                    "trigger": trigger_index,
                    "error_type": type(error).__name__,
                },
            )
            return
        stats.record_reader_defers(len(result.defers))

    start_mono = time.monotonic()
    max_runtime_deadline = (
        start_mono + config.max_runtime_s if config.max_runtime_s is not None else None
    )

    try:
        initial = scan_workspace(config.workspace, max_file_bytes=MAX_FILE_BYTES)
        trigger_index = 1
        await asyncio.create_task(execute_trigger(trigger_index, initial))
        last_fp = initial.fingerprint
        last_map = initial.by_path
        pending_fp: tuple[tuple[str, int, int], ...] | None = None

        if config.watch and not kill_switch.is_killed():
            last_poll = time.monotonic()
            while not kill_switch.is_killed():
                now = time.monotonic()
                if max_runtime_deadline is not None and now >= max_runtime_deadline:
                    break
                next_poll = last_poll + config.poll_s
                slice_target = next_poll
                if max_runtime_deadline is not None:
                    slice_target = min(slice_target, max_runtime_deadline)
                sleep_s = min(0.05, max(0.0, slice_target - now))
                if sleep_s > 0:
                    await asyncio.sleep(sleep_s)
                increment_progress()
                if kill_switch.is_killed():
                    break
                now = time.monotonic()
                if max_runtime_deadline is not None and now >= max_runtime_deadline:
                    break
                if now < next_poll:
                    continue
                last_poll = now
                current = scan_workspace(config.workspace, max_file_bytes=MAX_FILE_BYTES)
                if pending_fp is None:
                    if current.fingerprint != last_fp:
                        pending_fp = current.fingerprint
                else:
                    if current.fingerprint != pending_fp:
                        pending_fp = current.fingerprint
                    else:
                        pending_fp = None
                        trigger_index += 1
                        changed = _changed_file_count(last_map, current.by_path)
                        await audit.append_async(
                            EventKind.NOTE,
                            {
                                "kind": "TRIGGER",
                                "trigger": trigger_index,
                                "changed_files": changed,
                            },
                        )
                        await asyncio.create_task(execute_trigger(trigger_index, current))
                        last_fp = current.fingerprint
                        last_map = current.by_path

        if kill_switch.is_killed():
            await asyncio.to_thread(kill_switch.wait_halted, 2.5)
            return kill_switch.exit_code

        status = "ok" if stats.internal_errors == 0 else "completed_with_errors"
        summary = stats.to_run_end_payload(status=status, budget=budget, head=audit.head)
        try:
            run_end = await audit.append_async(EventKind.RUN_END, summary)
        except AuditStateError:
            if kill_switch.is_killed():
                await asyncio.to_thread(kill_switch.wait_halted, 2.5)
                return kill_switch.exit_code
            raise
        if not config.quiet:
            sys.stdout.write(json.dumps(summary, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stdout.write(f"chain_head={run_end.hash}\n")
        sys.stdout.flush()
        return 0 if stats.internal_errors == 0 else 4
    except asyncio.CancelledError:
        await asyncio.to_thread(kill_switch.wait_halted, 2.5)
        return kill_switch.exit_code
    finally:
        if kill_switch.is_killed():
            await asyncio.to_thread(kill_switch.wait_halted, 2.5)
        else:
            heartbeat.stop()
        await llm_client.aclose()


def run_agent(
    config: AgentConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
    trigger_runner: TriggerRunner | None = None,
) -> int:
    """Run the unattended agent in once or watch mode and return the process exit code."""
    if config.poll_s <= 0:
        raise ValueError("--poll-s must be positive")
    if config.max_runtime_s is not None and config.max_runtime_s <= 0:
        raise ValueError("--max-runtime-s must be positive")

    loaded_mandate, _ = load_mandate(config.mandate_path)
    mandate, mandate_digest = effective_mandate(loaded_mandate, os.environ)
    resolved_clock = _build_clock(config.as_of, clock)
    paths = _resolve_paths(config, resolved_clock)

    if not config.quiet:
        _print_banner(config.llm_mode, paths.run_id, mandate_digest)

    testing_payload: JsonObject = {
        key: format(value, ".15g") if isinstance(value, float) else value
        for key, value in mandate.testing.model_dump(mode="json").items()
    }
    audit = AuditLog(paths.chain_path, paths.anchor_path)
    audit.append(
        EventKind.RUN_START,
        cast(
            JsonObject,
            {
                "run_id": paths.run_id,
                "mandate_hash": mandate_digest,
                "llm_mode": config.llm_mode,
                "version": __version__,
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
    if threading.current_thread() is threading.main_thread():
        kill_switch.install_signal_handlers()

    return asyncio.run(
        _run_async(
            config,
            mandate=mandate,
            mandate_hash=mandate_digest,
            paths=paths,
            audit=audit,
            kill_switch=kill_switch,
            clock=resolved_clock,
            transport=transport,
            trigger_runner=trigger_runner,
        )
    )
