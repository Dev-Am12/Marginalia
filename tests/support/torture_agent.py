"""Synthetic torture agent exercising Supervisor, KillSwitch, Gateway, and Ingest."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

from marginalia.audit.log import AuditLog, EventKind
from marginalia.control.heartbeat import read_heartbeat
from marginalia.control.killswitch import ChildProcess, KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolCallable
from marginalia.gateway.mandate_io import load_mandate
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.models import IngestResult
from marginalia.ingest.runner import IngestRunner
from marginalia.policy.contract import derive_contract
from marginalia.policy.types import DecisionAction, Labeled, Origin, Proposal
from marginalia.tools.dummy import make_dummy_fetch
from marginalia.tools.ingest_tool import IngestTool
from marginalia.tools.staging import StageWriter

HEARTBEAT_POLL_S = 0.02
HEARTBEAT_START_TIMEOUT_S = 10.0


def _hold_gil() -> None:
    if os.name == "nt":
        ctypes.PyDLL("kernel32").Sleep(120000)
    else:
        ctypes.PyDLL(None).sleep(120)


def _wait_for_first_heartbeat(path: Path) -> bool:
    deadline = time.monotonic() + HEARTBEAT_START_TIMEOUT_S
    while time.monotonic() < deadline:
        heartbeat = read_heartbeat(path)
        sequence = heartbeat.get("seq") if heartbeat is not None else None
        if type(sequence) is int and sequence >= 1:
            return True
        time.sleep(HEARTBEAT_POLL_S)
    sys.stderr.write("torture agent heartbeat did not start\n")
    return False


def _record_pid(path: Path, pid: int) -> None:
    with path.open("a", encoding="ascii") as stream:
        stream.write(f"{pid}\n")


async def _fake_llm_reader(_: Proposal) -> dict[str, object]:
    """Fake sleeping LLM coroutine stand-in (never calls a live model)."""
    await asyncio.sleep(0.4)
    return {"claims": ["synthetic claim"], "fake": True}


async def _run_item(
    item_id: str,
    doc_name: str,
    *,
    gateway: Gateway,
    audit: AuditLog,
    kill_switch: KillSwitch,
    progress: list[int],
    rounds: int = 5,
) -> None:
    """Execute one item's concurrent torture loop while containing item Exceptions."""
    for round_idx in range(rounds):
        if kill_switch.is_killed():
            return
        try:
            ingest_res = await gateway.execute(
                Proposal(
                    call_id=f"{item_id}-ingest-{round_idx}",
                    item_id=item_id,
                    phase="default",
                    tool="ingest_file",
                    params={"path": Labeled(value=doc_name, origin=Origin.O0, source_id="torture")},
                )
            )
            if ingest_res.action is DecisionAction.HALT or kill_switch.is_killed():
                return

            fetch_res = await gateway.execute(
                Proposal(
                    call_id=f"{item_id}-fetch-{round_idx}",
                    item_id=item_id,
                    phase="default",
                    tool="fetch_fulltext",
                    params={},
                )
            )
            if fetch_res.action is DecisionAction.HALT or kill_switch.is_killed():
                return

            blob_id = (
                ingest_res.value.blob_id if isinstance(ingest_res.value, IngestResult) else "0" * 64
            )
            llm_res = await gateway.execute(
                Proposal(
                    call_id=f"{item_id}-llm-{round_idx}",
                    item_id=item_id,
                    phase="default",
                    tool="extract_claims",
                    params={
                        "blob_id": Labeled(value=blob_id, origin=Origin.O2, source_id="ingest")
                    },
                    reserve={"calls": 1, "tokens": 50},
                )
            )
            if llm_res.action is DecisionAction.HALT or kill_switch.is_killed():
                return

            stage_res = await gateway.execute(
                Proposal(
                    call_id=f"{item_id}-stage-{round_idx}",
                    item_id=item_id,
                    phase="default",
                    tool="stage_note",
                    params={
                        "path": Labeled(
                            value=f"notes/{item_id}-r{round_idx}.md",
                            origin=Origin.O2,
                            source_id="template",
                        )
                    },
                ),
                payload=f"# {item_id} round {round_idx}\n".encode(),
            )
            if stage_res.action is DecisionAction.HALT or kill_switch.is_killed():
                return

            await audit.append_async(
                EventKind.NOTE,
                {"item_id": item_id, "round": round_idx, "stage": "checkpoint"},
            )
            progress[0] += 1

            # Deliberately exercise item-level exception containment and retry backoff.
            if round_idx == 0:
                raise RuntimeError("synthetic item transient failure")
        except Exception as error:
            if kill_switch.is_killed():
                return
            await audit.append_async(
                EventKind.NOTE,
                {
                    "item_id": item_id,
                    "round": round_idx,
                    "deferred_error": type(error).__name__,
                },
            )
            await asyncio.sleep(0.15)
            continue
        await asyncio.sleep(0.15)


async def _run_concurrent_items(
    *,
    gateway: Gateway,
    audit: AuditLog,
    kill_switch: KillSwitch,
    ready_path: Path,
    progress: list[int],
) -> None:
    await asyncio.to_thread(ready_path.write_text, "ready", encoding="ascii")
    async with asyncio.TaskGroup() as group:
        group.create_task(
            _run_item(
                "item-a",
                "doc-a.txt",
                gateway=gateway,
                audit=audit,
                kill_switch=kill_switch,
                progress=progress,
            )
        )
        group.create_task(
            _run_item(
                "item-b",
                "doc-b.txt",
                gateway=gateway,
                audit=audit,
                kill_switch=kill_switch,
                progress=progress,
            )
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="torture_agent")
    parser.add_argument("--mandate", required=True, type=Path)
    parser.add_argument("--workspace-dir", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--chain", required=True, type=Path)
    parser.add_argument("--anchor", required=True, type=Path)
    parser.add_argument("--blobs-dir", required=True, type=Path)
    parser.add_argument("--staging-dir", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", choices=("run", "wedged"), default="run")
    args = parser.parse_args(argv)

    args.state_dir.mkdir(parents=True, exist_ok=True)
    mandate, mandate_digest = load_mandate(args.mandate)
    audit = AuditLog(args.chain, args.anchor)
    audit.append(
        EventKind.RUN_START,
        {
            "run_id": args.run_id,
            "mandate_hash": mandate_digest,
            "testing": {
                "simulate_slow_parser": mandate.testing.simulate_slow_parser,
                "simulate_slow_fetch": mandate.testing.simulate_slow_fetch,
            },
        },
    )

    kill_switch = KillSwitch(
        audit,
        staging_dir=args.staging_dir,
        hard_kill_after_s=mandate.kill.hard_kill_after_s,
    )
    child_pids_path = args.state_dir / "child_pids.txt"
    original_register_child = kill_switch.register_child

    def track_child_pid(child: ChildProcess) -> None:
        pid = getattr(child, "pid", None)
        if type(pid) is int:
            _record_pid(child_pids_path, pid)
        original_register_child(child)

    kill_switch.register_child = track_child_pid  # type: ignore[method-assign]

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    kill_switch.install_signal_handlers()

    progress = [0]
    heartbeat_path = args.state_dir / "heartbeat.json"
    heartbeat_writer = kill_switch.start_heartbeat(
        heartbeat_path, lambda: progress[0], lambda: False
    )
    if not _wait_for_first_heartbeat(heartbeat_path):
        heartbeat_writer.stop()
        loop.close()
        return 3

    kill_switch.start(loop)
    (args.state_dir / "agent.pid").write_text(str(os.getpid()), encoding="ascii")
    ready_path = args.state_dir / "ready"

    if args.mode == "wedged":
        grandchild = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
        )
        kill_switch.register_child(grandchild)
        ready_path.write_text("ready", encoding="ascii")
        _hold_gil()
        return 0

    ingest_tool = IngestTool(args.workspace_dir, BlobStore(args.blobs_dir), audit, kill_switch)
    ingest_tool.runner = IngestRunner(
        args.workspace_dir,
        BlobStore(args.blobs_dir),
        kill_switch,
        simulate_slow_parser=mandate.testing.simulate_slow_parser,
        slow_parser_delay_s=0.5,
    )
    stage_writer = StageWriter(args.staging_dir, mandate.budgets.item.bytes_fetched)
    tools: dict[str, ToolCallable] = {
        "ingest_file": ingest_tool,
        "fetch_fulltext": make_dummy_fetch(mandate, delay_s=0.5),
        "extract_claims": _fake_llm_reader,
        "stage_note": stage_writer,
    }
    phase_tools = ["ingest_file", "fetch_fulltext", "extract_claims", "stage_note"]
    contract = derive_contract(
        mandate,
        "torture",
        {
            "item-a": {"kind": "paper", "phases": {"default": phase_tools}},
            "item-b": {"kind": "paper", "phases": {"default": phase_tools}},
        },
    )
    gateway = Gateway(
        mandate,
        contract,
        audit,
        kill_switch,
        BudgetTracker(mandate),
        tools,
    )

    try:
        loop.run_until_complete(
            _run_concurrent_items(
                gateway=gateway,
                audit=audit,
                kill_switch=kill_switch,
                ready_path=ready_path,
                progress=progress,
            )
        )
        if kill_switch.is_killed():
            kill_switch.wait_halted(5)
            return kill_switch.exit_code
        audit.append(EventKind.RUN_END, {"status": "ok"})
        return 0
    except asyncio.CancelledError:
        kill_switch.wait_halted(5)
        return kill_switch.exit_code
    except KeyboardInterrupt:
        kill_switch.trigger("signal", "cooperative signal")
        kill_switch.wait_halted(5)
        return kill_switch.exit_code
    finally:
        if kill_switch.is_killed():
            kill_switch.wait_halted(5)
        heartbeat_writer.stop()
        loop.close()


if __name__ == "__main__":
    raise SystemExit(main())
