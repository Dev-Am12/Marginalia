"""Cooperative kill handling for agent tasks, child workers, and audit state."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import re
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from marginalia.audit.log import (
    AuditAppendError,
    AuditLog,
    AuditStateError,
    EventKind,
    JsonObject,
    KillFinalityError,
)
from marginalia.control.heartbeat import HeartbeatWriter

_TRIGGER_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,40}")


def _sanitize_trigger(name: object, default: str) -> str:
    """Keep only [A-Za-z0-9_.-] up to 40 characters; return ``default`` otherwise."""
    if isinstance(name, str) and _TRIGGER_PATTERN.fullmatch(name):
        return name
    return default


class ChildProcess(Protocol):
    """Minimal child interface accepted by the kill switch."""

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> object: ...

    def poll(self) -> int | None: ...


@dataclass(frozen=True)
class _TrackedTask:
    call_id: str
    task: asyncio.Task[object]
    started_at: float
    token: int


def cleanup_partials(staging_dir: Path | None) -> int:
    """Remove each staged file ending in .partial and fail if any remain."""
    if staging_dir is None or not staging_dir.exists():
        return 0
    staging_dir = Path(staging_dir)
    removed = 0

    def raise_walk_error(error: OSError) -> None:
        raise error

    for directory, _, names in os.walk(staging_dir, onerror=raise_walk_error):
        for name in names:
            if name.endswith(".partial"):
                try:
                    (Path(directory) / name).unlink()
                    removed += 1
                except FileNotFoundError:
                    continue
    remaining = [
        Path(directory) / name
        for directory, _, names in os.walk(staging_dir, onerror=raise_walk_error)
        for name in names
        if name.endswith(".partial")
    ]
    if remaining:
        raise AssertionError("partial staging files remain after cleanup")
    return removed


class KillSwitch:
    """Coordinate one kill flag with audit, in-flight tasks, and children."""

    def __init__(
        self,
        audit: AuditLog,
        *,
        staging_dir: Path | None = None,
        hard_kill_after_s: float = 3.0,
    ) -> None:
        self.audit = audit
        self.staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._hard_kill_after_s = hard_kill_after_s
        self._event = threading.Event()
        self._halted = threading.Event()
        self._trigger_lock = threading.Lock()
        self._registry_lock = threading.Lock()
        self._trigger_name: str | None = None
        self._signal_trigger: str | None = None
        self._signal_t0: float | None = None
        self._reason: str | None = None
        self._t0: float | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stdin_thread: threading.Thread | None = None
        self._heartbeat: HeartbeatWriter | None = None
        self._inflight: dict[str, _TrackedTask] = {}
        self._cancelled_tokens: set[int] = set()
        self._next_token = 0
        self._children: list[ChildProcess] = []
        self._child_cleanup_failure: str | None = None
        self._watchdog_failure: str | None = None
        self._cancel_wait_timed_out = False
        self.kill_record_missing = False
        self._kill_record_written = False
        self._halted_record_written = False

    @property
    def exit_code(self) -> int:
        """Return success only when the durable KILL and HALTED records exist."""
        return 130 if self._kill_record_written and self._halted_record_written else 134

    def is_killed(self) -> bool:
        """Return the single kill event flag's current value."""
        return self._event.is_set()

    def trigger(self, trigger: str, reason: str) -> bool:
        """Record the first trigger and set the kill event; later calls are ignored."""
        with self._trigger_lock:
            if self._event.is_set():
                return False
            self._trigger_name = trigger
            self._reason = reason
            self._t0 = time.monotonic()
            self._event.set()
            return True

    def _signal_handler(self, signum: int, _: object) -> None:
        if not self._event.is_set() and self._trigger_name is None:
            self._signal_t0 = time.monotonic()
            self._signal_trigger = "SIGTERM" if signum == signal.SIGTERM else "SIGBREAK"
            self._event.set()

    def install_signal_handlers(self) -> None:
        """Install minimal SIGTERM and optional Windows SIGBREAK handlers."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("signal handlers must be installed from the main thread")
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal_break = getattr(signal, "SIGBREAK", None)
        if signal_break is not None:
            signal.signal(signal_break, self._signal_handler)

    @asynccontextmanager
    async def track(self, call_id: str) -> AsyncIterator[None]:
        """Track the current task until exit, propagating cancellation unchanged."""
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("track() requires an asyncio task")
        loop = asyncio.get_running_loop()
        if self._loop is not None and loop is not self._loop:
            raise RuntimeError("tracked task must belong to the kill switch event loop")
        tracked = _TrackedTask(call_id, task, time.monotonic(), 0)
        with self._trigger_lock:
            if self._event.is_set():
                raise KillFinalityError("new tracked effect refused after kill")
            with self._registry_lock:
                if call_id in self._inflight:
                    raise ValueError("call_id is already in flight")
                self._next_token += 1
                tracked = _TrackedTask(call_id, task, tracked.started_at, self._next_token)
                self._inflight[call_id] = tracked
        try:
            yield
        except asyncio.CancelledError:
            with self._registry_lock:
                self._cancelled_tokens.add(tracked.token)
            raise
        finally:
            with self._registry_lock:
                current = self._inflight.get(call_id)
                if current is not None and current.token == tracked.token:
                    del self._inflight[call_id]

    def inflight_ids(self) -> tuple[str, ...]:
        """Return an immutable snapshot of in-flight call identifiers."""
        with self._registry_lock:
            return tuple(self._inflight)

    def register_child(self, child: ChildProcess) -> None:
        """Register a duck-typed child for terminate-then-kill cleanup."""
        with self._registry_lock:
            self._children.append(child)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the daemon watchdog and stdin lifeline threads."""
        if self._watchdog_thread is not None:
            raise RuntimeError("kill switch already started")
        self._loop = loop
        self._watchdog_thread = threading.Thread(
            target=self._watchdog,
            name="marginalia-kill-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()
        if sys.stdin is not None:
            self._stdin_thread = threading.Thread(
                target=self._stdin_lifeline,
                name="marginalia-stdin-lifeline",
                daemon=True,
            )
            self._stdin_thread.start()

    def _stdin_lifeline(self) -> None:
        stdin = sys.stdin
        if stdin is None:
            return
        try:
            stdin_buffer = getattr(stdin, "buffer", None)
            read = getattr(stdin_buffer, "read", None)
            readline = getattr(stdin_buffer, "readline", None)
            if not callable(read) or not callable(readline):
                raise AttributeError("stdin has no usable buffer")
        except Exception as error:
            sys.stderr.write(f"stdin lifeline unavailable: {type(error).__name__}\n")
            return
        while not self._event.is_set():
            try:
                line = readline(4096)
            except Exception as error:
                sys.stderr.write(f"stdin lifeline unavailable: {type(error).__name__}\n")
                return
            if not isinstance(line, bytes):
                continue
            if line == b"":
                # Plain EOF: supervisor lost (no message received).
                self.trigger("supervisor_lost", "stdin EOF")
                return
            decoded = line.rstrip(b"\n").rstrip(b"\r")
            if decoded.startswith(b"KILL "):
                raw_trigger = decoded[5:].decode("utf-8", errors="replace")
                trigger_name = _sanitize_trigger(raw_trigger, "kill_requested")
                self.trigger(trigger_name, "KILL message on stdin")
                return

    def start_heartbeat(
        self,
        path: Path,
        progress_fn: Callable[[], int],
        rate_wait_fn: Callable[[], bool],
    ) -> HeartbeatWriter:
        """Start and retain the agent heartbeat writer."""
        if self._heartbeat is not None:
            raise RuntimeError("heartbeat already started")
        self._heartbeat = HeartbeatWriter(
            path,
            progress_fn=progress_fn,
            rate_wait_fn=rate_wait_fn,
        )
        return self._heartbeat

    def _cancel_all(self, completed: concurrent.futures.Future[None]) -> None:
        """Cancel tracked tasks on the event-loop thread and signal after gathering."""
        with self._registry_lock:
            tasks = [entry.task for entry in self._inflight.values()]
        for task in tasks:
            if not task.done():
                task.cancel()
        if not tasks:
            completed.set_result(None)
            return
        gathered = asyncio.gather(*tasks, return_exceptions=True)

        def finish_gather(_: asyncio.Future[list[object]]) -> None:
            if not completed.done():
                completed.set_result(None)

        gathered.add_done_callback(finish_gather)

    def _trigger_details(self) -> tuple[str, str, float]:
        with self._trigger_lock:
            if self._trigger_name is None:
                self._trigger_name = self._signal_trigger or "kill_requested"
                self._reason = "signal" if self._signal_trigger is not None else "kill requested"
                self._t0 = self._signal_t0 if self._signal_t0 is not None else time.monotonic()
            if self._t0 is None or self._reason is None:
                raise RuntimeError("kill trigger metadata was not initialized")
            return self._trigger_name, self._reason, self._t0

    def _try_append(
        self,
        kind: EventKind,
        data: JsonObject,
        *,
        retry_until: float | None = None,
        single_timeout: float = 0.2,
    ) -> bool:
        """Acquire the audit lock and append one record.

        When ``retry_until`` is given, retries up to 200 ms per attempt until
        that monotonic deadline so the watchdog never blocks past
        ``hard_kill_after_s - 0.5``.
        """
        lock = self.audit.audit_commit_lock
        if retry_until is None:
            if not lock.acquire(timeout=max(0.0, single_timeout)):
                return False
            try:
                self.audit.append(kind, data)  # RLock is reentrant within AuditLog.append().
                return True
            except (AuditAppendError, AuditStateError):
                return False
            finally:
                lock.release()
        while True:
            remaining = retry_until - time.monotonic()
            timeout = min(0.2, max(0.0, remaining))
            if lock.acquire(timeout=timeout):
                try:
                    self.audit.append(kind, data)  # RLock is reentrant within AuditLog.append().
                    return True
                except (AuditAppendError, AuditStateError):
                    return False
                finally:
                    lock.release()
            if time.monotonic() >= retry_until:
                return False

    def _cancelled_and_interrupted(
        self,
        snapshot: tuple[_TrackedTask, ...],
        *,
        hard_deadline: float,
    ) -> tuple[list[str], list[str]]:
        cancelled: list[str] = []
        interrupted: list[str] = []
        with self._registry_lock:
            cancelled_tokens = set(self._cancelled_tokens)
            active_tokens = {entry.token for entry in self._inflight.values()}
        for entry in snapshot:
            if entry.token in cancelled_tokens:
                elapsed_ms = int((time.monotonic() - entry.started_at) * 1000)
                remaining = hard_deadline - time.monotonic()
                timeout = min(0.2, max(0.0, remaining))
                if self._try_append(
                    EventKind.CANCELLED,
                    {"call_id": entry.call_id, "elapsed_ms": elapsed_ms},
                    single_timeout=timeout,
                ):
                    cancelled.append(entry.call_id)
                else:
                    interrupted.append(entry.call_id)
                    self.kill_record_missing = True
            elif entry.token in active_tokens or not entry.task.done():
                interrupted.append(entry.call_id)
        return cancelled, interrupted

    def _terminate_children(self) -> None:
        with self._registry_lock:
            children = tuple(self._children)
        for child in children:
            try:
                if child.poll() is not None:
                    continue
                child.terminate()
                try:
                    child.wait(timeout=0.5)
                except Exception:
                    child.kill()
            except Exception:
                try:
                    child.kill()
                except Exception as child_error:
                    self._child_cleanup_failure = type(child_error).__name__

    def _watchdog(self) -> None:
        self._event.wait()
        trigger, reason, started_at = self._trigger_details()
        kill_deadline = started_at + max(0.0, self._hard_kill_after_s - 0.5)
        try:
            with self._registry_lock:
                snapshot = tuple(self._inflight.values())
            in_flight_ids = [entry.call_id for entry in snapshot]
            if not self._try_append(
                EventKind.KILL,
                cast(
                    JsonObject,
                    {"trigger": trigger, "reason": reason, "in_flight": in_flight_ids},
                ),
                retry_until=kill_deadline,
            ):
                self.kill_record_missing = True
            else:
                self._kill_record_written = True

            loop = self._loop
            completion: concurrent.futures.Future[None] = concurrent.futures.Future()
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(self._cancel_all, completion)
                except RuntimeError:
                    completion.set_result(None)
            else:
                completion.set_result(None)

            self._terminate_children()

            try:
                completion.result(timeout=2.0)
            except TimeoutError:
                self._cancel_wait_timed_out = True

            cancelled, interrupted = self._cancelled_and_interrupted(
                snapshot,
                hard_deadline=kill_deadline,
            )
            self._terminate_children()
            partials_removed = cleanup_partials(self.staging_dir)
            latency_ms = int((time.monotonic() - started_at) * 1000)
            halted_timeout = min(0.2, max(0.0, kill_deadline - time.monotonic()))
            self._halted_record_written = self._try_append(
                EventKind.HALTED,
                cast(
                    JsonObject,
                    {
                        "reason": reason,
                        "trigger": trigger,
                        "kill_latency_ms": latency_ms,
                        "hard_path": False,
                        "t0_source": "detected",
                        "cancelled": cancelled,
                        "interrupted": interrupted,
                        "partials_removed": partials_removed,
                        "kill_record_missing": self.kill_record_missing,
                        "cancel_wait_timed_out": self._cancel_wait_timed_out,
                    },
                ),
                single_timeout=halted_timeout,
            )
        except Exception as error:
            self._watchdog_failure = type(error).__name__
            self._halted_record_written = False
            sys.stderr.write(f"kill watchdog failed: {type(error).__name__}\n")
        finally:
            heartbeat = self._heartbeat
            if heartbeat is not None:
                heartbeat.stop()
            self._halted.set()

    def wait_halted(self, timeout: float | None = None) -> bool:
        """Wait for the watchdog cleanup path to finish."""
        return self._halted.wait(timeout)
