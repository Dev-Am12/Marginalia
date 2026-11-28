"""Kill-capable process supervisor for the Marginalia agent."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import marginalia.audit.chain as chain
from marginalia.supervisor import procs


@dataclass(frozen=True)
class SupervisorConfig:
    """Runtime paths, command, and kill timing for one supervised agent."""

    state_dir: Path
    agent_argv: list[str]
    chain_path: Path
    anchor_path: Path
    stop_poll_ms: int = 100
    hard_kill_after_s: float = 3.0
    wedge_s: float = 5.0
    deadline_s: float | None = None
    startup_grace_s: float = 15.0


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def read_heartbeat(path: Path) -> dict[str, object] | None:
    """Read a complete heartbeat; missing or partial content is no new information."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _atomic_json(path: Path, value: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_path.replace(path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _append_note(config: SupervisorConfig, note: str) -> None:
    chain.append_next(
        config.chain_path,
        "NOTE",
        {"note": note},
        _timestamp(),
        anchor_path=config.anchor_path,
    )


def _append_sweep_note(config: SupervisorConfig, leftovers: bool | None) -> None:
    if leftovers is not True:
        return
    try:
        chain.append_next(
            config.chain_path,
            "NOTE",
            {"note": "leftover processes swept", "count": None},
            _timestamp(),
            anchor_path=config.anchor_path,
        )
    except (OSError, ValueError):
        return


def _write_stop(state_dir: Path, trigger: str) -> None:
    stop_path = state_dir / "STOP"
    if not stop_path.exists():
        _atomic_json(stop_path, {"trigger": trigger, "ts": _timestamp()})


def _install_signal_handlers() -> tuple[dict[int, object], list[bool]]:
    old_handlers: dict[int, object] = {}
    requested = [False]

    def handler(_: int, __: object) -> None:
        requested[0] = True

    signal_numbers = [signal.SIGINT, signal.SIGTERM]
    signal_break = getattr(signal, "SIGBREAK", None)
    if signal_break is not None:
        signal_numbers.append(signal_break)
    for number in signal_numbers:
        old_handlers[number] = signal.signal(number, handler)
    return old_handlers, requested


def _restore_signal_handlers(old_handlers: dict[int, object]) -> None:
    for number, previous in old_handlers.items():
        signal.signal(number, cast(Any, previous))


def _spawn(config: SupervisorConfig) -> tuple[subprocess.Popen[bytes], procs.JobObject | None]:
    if os.name == "nt":
        process = subprocess.Popen(  # noqa: S603 - explicit argv; shell remains false.
            config.agent_argv,
            stdin=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        process = subprocess.Popen(  # noqa: S603 - explicit argv; shell remains false.
            config.agent_argv,
            stdin=subprocess.PIPE,
            start_new_session=True,
        )
    if os.name == "nt":
        job = procs.JobObject(process.pid)
        return process, job
    return process, None


def _cooperative_signal(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)
    except (OSError, ValueError):
        return


def _tree_state(process: subprocess.Popen[bytes], job: procs.JobObject | None) -> bool | None:
    if os.name == "nt":
        if job is None:
            return None
        active = job.active_processes()
        return None if active is None else active > 0
    return procs.posix_group_exists(process.pid)


def _kill_tree(
    process: subprocess.Popen[bytes], job: procs.JobObject | None
) -> tuple[bool | None, bool]:
    leftovers = _tree_state(process, job)
    fallback = False
    if os.name == "nt":
        if job is not None and job.terminate():
            return leftovers, fallback
        fallback = True
        procs.taskkill_tree(process.pid)
    else:
        procs.terminate_posix_group(process.pid)
    return leftovers, fallback


def _wait_tree_dead(process: subprocess.Popen[bytes], job: procs.JobObject | None) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _tree_state(process, job) is True:
        time.sleep(0.02)


def _wait_reap(process: subprocess.Popen[bytes], timeout_s: float = 1.0) -> int:
    try:
        return int(process.wait(timeout=timeout_s))
    except subprocess.TimeoutExpired:
        process.kill()
        return int(process.wait())


def _latch(
    config: SupervisorConfig,
    *,
    trigger: str,
    started_at: float,
    forced: bool,
    exit_code: int,
    process: subprocess.Popen[bytes],
    job: procs.JobObject | None,
) -> None:
    latency_ms = int((time.monotonic() - started_at) * 1000)
    _atomic_json(
        config.state_dir / "KILLED.latch",
        {
            "trigger": trigger,
            "ts": _timestamp(),
            "forced": forced,
            "kill_latency_ms": latency_ms,
            "agent_exit_code": exit_code,
        },
    )
    try:
        verified = chain.verify(config.chain_path, anchor_path=config.anchor_path)
        head = verified.head if verified.ok else "unavailable"
    except (OSError, ValueError):
        head = "unavailable"
    leftovers = _tree_state(process, job)
    print(
        f"Marginalia stopped: trigger={trigger} latency_ms={latency_ms} "
        f"forced={'yes' if forced else 'no'} leftovers={leftovers} chain_head={head}"
    )


def _hard_exit_record(
    config: SupervisorConfig,
    *,
    trigger: str,
    reason: str,
    hard_after_ms: int,
    process: subprocess.Popen[bytes],
    leftovers: bool | None,
    fallback: bool,
    observed_exit_code: int | None = None,
) -> None:
    payload = cast(
        chain.JsonObject,
        {
            "trigger": trigger,
            "reason": reason,
            "hard_after_ms": hard_after_ms,
            "agent_pid": process.pid,
            "agent_exit_code": (
                process.returncode if observed_exit_code is None else observed_exit_code
            ),
            "leftovers": leftovers,
            "fallback": fallback,
        },
    )
    try:
        chain.recover_tail(config.chain_path)
        chain.append_next(
            config.chain_path,
            "FORCED_EXIT",
            payload,
            _timestamp(),
            anchor_path=config.anchor_path,
        )
    except (OSError, ValueError):
        _atomic_json(config.state_dir / "FORCED_EXIT.json", payload)


def _chain_length(config: SupervisorConfig) -> int:
    if not config.chain_path.exists():
        return 0
    try:
        result = chain.verify(config.chain_path, anchor_path=config.anchor_path)
    except Exception:
        return 0
    return max((record.seq for record in result.records), default=0)


def _has_verified_halted(config: SupervisorConfig, after_seq: int) -> bool:
    try:
        result = chain.verify(config.chain_path, anchor_path=config.anchor_path)
    except Exception:
        return False
    return result.ok and any(
        record.kind == "HALTED" and record.seq > after_seq for record in result.records
    )


def _loop_trigger(
    config: SupervisorConfig,
    process: subprocess.Popen[bytes],
    signal_requested: list[bool],
    started_at: float,
) -> tuple[str, str] | None:
    heartbeat_path = config.state_dir / "heartbeat.json"
    last_seq: int | None = None
    heartbeat_changed_at = time.monotonic()
    first_heartbeat_deadline = heartbeat_changed_at + config.startup_grace_s
    heartbeat_seen = False
    previous_iteration = heartbeat_changed_at
    deadline_at = started_at + config.deadline_s if config.deadline_s is not None else None
    poll_s = config.stop_poll_ms / 1000
    while process.poll() is None:
        iteration_at = time.monotonic()
        if iteration_at - previous_iteration > 2.0:
            current = read_heartbeat(heartbeat_path)
            seq = current.get("seq") if current is not None else None
            if type(seq) is int:
                heartbeat_seen = True
                last_seq = seq
            heartbeat_changed_at = iteration_at
            first_heartbeat_deadline = iteration_at + config.startup_grace_s
        previous_iteration = iteration_at
        if (config.state_dir / "STOP").exists():
            return "stop_file", "STOP file present"
        if signal_requested[0]:
            return "signal", "supervisor signal received"
        if deadline_at is not None and iteration_at >= deadline_at:
            return "deadline", "deadline reached"
        heartbeat = read_heartbeat(heartbeat_path)
        seq = heartbeat.get("seq") if heartbeat is not None else None
        if type(seq) is int and seq != last_seq:
            heartbeat_seen = True
            last_seq = seq
            heartbeat_changed_at = iteration_at
        elif heartbeat_seen and iteration_at - heartbeat_changed_at >= config.wedge_s:
            return "wedge", "heartbeat sequence stopped advancing"
        elif not heartbeat_seen and iteration_at >= first_heartbeat_deadline:
            return "wedge", "heartbeat sequence stopped advancing"
        time.sleep(poll_s)
    return None


def run(config: SupervisorConfig) -> int:
    """Run one agent, then return its clean, cooperative, or forced exit code."""
    config.state_dir.mkdir(parents=True, exist_ok=True)
    latch_path = config.state_dir / "KILLED.latch"
    if latch_path.exists():
        quoted_state_dir = _quote_state_dir(config.state_dir)
        command = f"python -m marginalia.supervisor reset --state-dir {quoted_state_dir}"
        print(f"*** MARGINALIA KILL LATCH IS SET; REFUSING TO START ***\nReset with: {command}")
        return 3
    stale_stop = config.state_dir / "STOP"
    if stale_stop.exists():
        stale_stop.unlink()
        _append_note(config, "removed stale STOP file at startup")
    (config.state_dir / "heartbeat.json").unlink(missing_ok=True)

    old_handlers: dict[int, object] = {}
    process: subprocess.Popen[bytes] | None = None
    job: procs.JobObject | None = None
    trigger: str | None = None
    reason = ""
    trigger_at: float | None = None
    hard_after_ms = 0
    hard = False
    leftovers: bool | None = None
    fallback = False
    exit_code = 2
    chain_length_before_run = 0
    try:
        old_handlers, signal_requested = _install_signal_handlers()
        chain_length_before_run = _chain_length(config)
        process, job = _spawn(config)
        started_at = time.monotonic()
        try:
            event = _loop_trigger(config, process, signal_requested, started_at)
            if event is None:
                exit_code = int(process.wait())
                if exit_code in {130, 134}:
                    trigger = "agent_initiated"
                    reason = "agent returned kill-related exit code"
                    trigger_at = time.monotonic()
                else:
                    leftovers, fallback = _kill_tree(process, job)
                    _wait_tree_dead(process, job)
                    _append_sweep_note(config, leftovers)
                    return exit_code
            else:
                trigger, reason = event
                trigger_at = time.monotonic()
                if trigger != "wedge":
                    _write_stop(config.state_dir, trigger)
                    _cooperative_signal(process)
                    hard_deadline = time.monotonic() + config.hard_kill_after_s
                    while process.poll() is None and time.monotonic() < hard_deadline:
                        time.sleep(0.02)
                    hard = process.poll() is None
                    hard_after_ms = int((time.monotonic() - trigger_at) * 1000)
                else:
                    hard = True
            if process.poll() is None or hard:
                if trigger_at is None:
                    trigger_at = time.monotonic()
                leftovers, fallback = _kill_tree(process, job)
                exit_code = _wait_reap(process)
                _wait_tree_dead(process, job)
                _hard_exit_record(
                    config,
                    trigger=trigger or "unexpected",
                    reason=reason or "supervisor hard path",
                    hard_after_ms=hard_after_ms,
                    process=process,
                    leftovers=leftovers,
                    fallback=fallback,
                )
                _append_sweep_note(config, leftovers)
                _latch(
                    config,
                    trigger=trigger or "unexpected",
                    started_at=trigger_at,
                    forced=True,
                    exit_code=exit_code,
                    process=process,
                    job=job,
                )
                return 131

            # A dead agent may still have descendants in its process group or Job Object.
            leftovers, fallback = _kill_tree(process, job)
            exit_code = int(process.wait())
            _wait_tree_dead(process, job)
            _append_sweep_note(config, leftovers)
            if trigger is None:
                trigger = "agent_initiated"
                trigger_at = time.monotonic()
            if exit_code != 130 or not _has_verified_halted(config, chain_length_before_run):
                _hard_exit_record(
                    config,
                    trigger=trigger,
                    reason="incomplete_cooperative_stop",
                    hard_after_ms=hard_after_ms,
                    process=process,
                    leftovers=leftovers,
                    fallback=fallback,
                    observed_exit_code=exit_code,
                )
                _latch(
                    config,
                    trigger=trigger,
                    started_at=trigger_at or time.monotonic(),
                    forced=True,
                    exit_code=exit_code,
                    process=process,
                    job=job,
                )
                return 131
            _latch(
                config,
                trigger=trigger,
                started_at=trigger_at or time.monotonic(),
                forced=False,
                exit_code=exit_code,
                process=process,
                job=job,
            )
            return 130
        except BaseException as error:
            trigger = trigger or "supervisor_error"
            reason = type(error).__name__
            trigger_at = trigger_at or time.monotonic()
            if process is not None:
                leftovers, fallback = _kill_tree(process, job)
                exit_code = _wait_reap(process)
                _wait_tree_dead(process, job)
                _hard_exit_record(
                    config,
                    trigger=trigger,
                    reason=reason,
                    hard_after_ms=hard_after_ms,
                    process=process,
                    leftovers=leftovers,
                    fallback=fallback,
                )
                _append_sweep_note(config, leftovers)
                _latch(
                    config,
                    trigger=trigger,
                    started_at=trigger_at,
                    forced=True,
                    exit_code=exit_code,
                    process=process,
                    job=job,
                )
            return 131
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    _kill_tree(process, job)
                    _wait_reap(process)
                    _wait_tree_dead(process, job)
                except BaseException:
                    try:
                        process.kill()
                        process.wait()
                    except (OSError, subprocess.SubprocessError) as cleanup_error:
                        sys.stderr.write(
                            f"supervisor final cleanup failed: {type(cleanup_error).__name__}\n"
                        )
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError as close_error:
                    sys.stderr.write(
                        f"supervisor stdin close failed: {type(close_error).__name__}\n"
                    )
        if job is not None:
            job.close()
        if old_handlers:
            _restore_signal_handlers(old_handlers)


def reset(state_dir: Path) -> int:
    """Remove the kill latch and STOP marker so a later run may start."""
    removed: list[str] = []
    for name in ("KILLED.latch", "STOP"):
        path = state_dir / name
        try:
            path.unlink()
            removed.append(name)
        except FileNotFoundError:
            continue
    print(f"Removed: {', '.join(removed) if removed else 'nothing'}")
    return 0


def _quote_state_dir(state_dir: Path) -> str:
    value = str(state_dir)
    if os.name == "nt":
        return f'"{value}"'
    return "'" + value.replace("'", "'\\''") + "'"
