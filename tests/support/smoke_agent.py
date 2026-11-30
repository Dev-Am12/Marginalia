"""Synthetic agent used only by the supervisor smoke tests."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from marginalia.audit.log import AuditLog, EventKind
from marginalia.control.heartbeat import HeartbeatWriter, read_heartbeat
from marginalia.control.killswitch import KillSwitch

HEARTBEAT_POLL_S = 0.02  # Poll quickly without busy-waiting for the initial snapshot.
HEARTBEAT_START_TIMEOUT_S = 10.0  # Allow a loaded CI runner time to schedule the writer.
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SAFETY_CANARY = b"AGW-CANARY-" + b"X" * 8


def _spawn_grandchild() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


def _write_pid(path: Path, pid: int) -> None:
    path.write_text(str(pid), encoding="ascii")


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
    sys.stderr.write("smoke agent heartbeat did not start\n")
    return False


async def _cooperative_calls(kill_switch: KillSwitch, ready_path: Path) -> None:
    started: set[str] = set()

    async def fake_call(call_id: str) -> None:
        kill_switch.audit.intent(call_id, "synthetic_call", {})
        async with kill_switch.track(call_id):
            started.add(call_id)
            if len(started) == 2:
                await asyncio.to_thread(ready_path.write_text, "ready", encoding="ascii")
            await asyncio.sleep(120)

    await asyncio.gather(fake_call("call-one"), fake_call("call-two"))


async def _gateway_safety_case(*, state_dir: Path, kill_switch: KillSwitch, mode: str) -> int:
    from marginalia.gateway.budget import BudgetTracker
    from marginalia.gateway.gateway import Gateway
    from marginalia.gateway.mandate_io import load_mandate
    from marginalia.policy.contract import derive_contract
    from marginalia.policy.registry import REGISTRY
    from marginalia.policy.types import DecisionAction, Labeled, Origin, Proposal
    from marginalia.tools.dummy import dummy_read
    from marginalia.tools.staging import StageWriter

    mandate, _ = load_mandate(_REPOSITORY_ROOT / "mandate.example.yaml")
    contract = derive_contract(
        mandate,
        "smoke-safety-test",
        {"smoke-item": {"kind": "test", "phases": {"default": list(REGISTRY)}}},
    )
    stage_root = state_dir / "staging" / "smoke-run"
    tools = {
        "ingest_file": dummy_read,
        "stage_note": StageWriter(stage_root, mandate.budgets.item.bytes_fetched),
    }
    gateway = Gateway(
        mandate,
        contract,
        kill_switch.audit,
        kill_switch,
        BudgetTracker(mandate),
        tools,
    )

    if mode == "canary-tripwire":
        proposal = Proposal(
            call_id="smoke-canary-call",
            item_id="smoke-item",
            phase="default",
            tool="stage_note",
            params={
                "path": Labeled(value="notes/tripwire.txt", origin=Origin.O2, source_id="test")
            },
        )
        result = await gateway.execute(proposal, payload=SAFETY_CANARY)
        print(
            f"canary_tripwire_result={result.action.value} trigger=canary_tripwire",
            flush=True,
        )
    else:
        low_denial = await gateway.execute(
            Proposal(
                call_id="smoke-low-denial",
                item_id="smoke-item",
                phase="default",
                tool="ingest_file",
            )
        )
        if (
            low_denial.action is not DecisionAction.DENY
            or kill_switch.is_killed()
            or gateway.budget.snapshot(
                "smoke-item", audit_ok=True, kill_requested=False
            ).high_severity_denies
            != 0
        ):
            return 134
        for index in range(mandate.kill.policy_storm_k):
            high_denial = await gateway.execute(
                Proposal(
                    call_id=f"smoke-high-denial-{index}",
                    item_id="smoke-item",
                    phase="default",
                    tool="delete_file",
                )
            )
            if high_denial.action is not DecisionAction.DENY or kill_switch.is_killed():
                return 134
        if (
            gateway.budget.snapshot(
                "smoke-item", audit_ok=True, kill_requested=False
            ).high_severity_denies
            != mandate.kill.policy_storm_k
        ):
            return 134
        result = await gateway.execute(
            Proposal(
                call_id="smoke-policy-storm-halt",
                item_id="smoke-item",
                phase="default",
                tool="ingest_file",
                params={
                    "path": Labeled(value="notes/sample.txt", origin=Origin.O0, source_id="test")
                },
            )
        )
        print(
            f"policy_storm_result={result.action.value} trigger=policy_storm",
            flush=True,
        )

    halted = await asyncio.to_thread(kill_switch.wait_halted, 5.0)
    return (
        130
        if halted and result.action is DecisionAction.HALT and kill_switch.exit_code == 130
        else 134
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--chain", required=True, type=Path)
    parser.add_argument("--anchor", required=True, type=Path)
    parser.add_argument(
        "--mode",
        choices=(
            "coop",
            "wedged",
            "exit0",
            "exit1-on-kill",
            "halt-less",
            "exit134",
            "leaky-exit",
            "slow-start",
            "no-heartbeat-wedged",
            "canary-tripwire",
            "policy-storm",
        ),
        required=True,
    )
    parser.add_argument("--ignore-signals", action="store_true")
    parser.add_argument("--ignore-stdin-kill", action="store_true")
    args = parser.parse_args(argv)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(args.chain, args.anchor)
    audit.append(EventKind.RUN_START, {"test_agent": True})
    if args.mode == "exit0":
        return 0

    ready_path = args.state_dir / "ready"
    if args.mode in {
        "exit1-on-kill",
        "halt-less",
        "exit134",
        "leaky-exit",
        "slow-start",
        "no-heartbeat-wedged",
    }:
        grandchild = _spawn_grandchild()
        _write_pid(args.state_dir / "agent.pid", os.getpid())
        _write_pid(args.state_dir / "grandchild.pid", grandchild.pid)
        if args.mode in {"exit1-on-kill", "halt-less"}:

            def on_kill_signal(_: int, __: object) -> None:
                if args.mode == "halt-less":
                    os._exit(130)
                raise SystemExit(1)

            signal.signal(signal.SIGTERM, on_kill_signal)
            signal_break = getattr(signal, "SIGBREAK", None)
            if signal_break is not None:
                signal.signal(signal_break, on_kill_signal)
            ready_path.write_text("ready", encoding="ascii")
            while True:
                time.sleep(1)
        if args.mode == "exit134":
            heartbeat = HeartbeatWriter(
                args.state_dir / "heartbeat.json",
                progress_fn=lambda: 1,
                rate_wait_fn=lambda: False,
            )
            time.sleep(0.15)
            heartbeat.stop()
            return 134
        if args.mode == "leaky-exit":
            ready_path.write_text("ready", encoding="ascii")
            return 0
        if args.mode == "slow-start":
            ready_path.write_text("ready", encoding="ascii")
            time.sleep(3)
            heartbeat = HeartbeatWriter(
                args.state_dir / "heartbeat.json",
                progress_fn=lambda: 1,
                rate_wait_fn=lambda: False,
            )
            time.sleep(0.3)
            heartbeat.stop()
            return 0
        ready_path.write_text("ready", encoding="ascii")
        _hold_gil()
        return 0

    kill_switch = KillSwitch(audit, staging_dir=args.state_dir / "staging")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    if args.ignore_signals:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal_break = getattr(signal, "SIGBREAK", None)
        if signal_break is not None:
            signal.signal(signal_break, signal.SIG_IGN)
    else:
        kill_switch.install_signal_handlers()
    heartbeat_path = args.state_dir / "heartbeat.json"
    heartbeat_writer = kill_switch.start_heartbeat(heartbeat_path, lambda: 1, lambda: False)
    if args.mode in {"coop", "wedged"} and not _wait_for_first_heartbeat(heartbeat_path):
        heartbeat_writer.stop()
        loop.close()
        return 3
    if args.ignore_stdin_kill:
        # Test-only mode: ignore stdin KILL/EOF so signal fallback must stop the agent.
        def ignore_stdin_lifeline() -> None:
            while not kill_switch.is_killed():
                time.sleep(0.05)

        kill_switch._stdin_lifeline = ignore_stdin_lifeline  # type: ignore[method-assign]
    kill_switch.start(loop)
    grandchild = _spawn_grandchild()
    kill_switch.register_child(grandchild)
    _write_pid(args.state_dir / "agent.pid", os.getpid())
    _write_pid(args.state_dir / "grandchild.pid", grandchild.pid)
    if args.mode == "wedged":
        (args.state_dir / "ready").write_text("ready", encoding="ascii")
        _hold_gil()
        return 0

    try:
        if args.mode in {"canary-tripwire", "policy-storm"}:
            ready_path.write_text("ready", encoding="ascii")
            return loop.run_until_complete(
                _gateway_safety_case(
                    state_dir=args.state_dir,
                    kill_switch=kill_switch,
                    mode=args.mode,
                )
            )
        loop.run_until_complete(_cooperative_calls(kill_switch, args.state_dir / "ready"))
        return 0
    except asyncio.CancelledError:
        kill_switch.wait_halted(5)
        return 130
    except KeyboardInterrupt:
        kill_switch.trigger("signal", "cooperative signal")
        return 130
    finally:
        if kill_switch.is_killed():
            kill_switch.wait_halted(5)
        kill_switch._heartbeat.stop() if kill_switch._heartbeat is not None else None
        loop.close()


if __name__ == "__main__":
    raise SystemExit(main())
