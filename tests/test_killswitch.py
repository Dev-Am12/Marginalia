"""Cooperative kill, cancellation, child cleanup, and commit atomicity tests."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import secrets
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import marginalia.control.killswitch as killswitch_module
from marginalia.audit.chain import JsonObject
from marginalia.audit.log import AuditLog, EventKind, KillFinalityError, KillRefused
from marginalia.control.killswitch import KillSwitch, cleanup_partials
from tests.support.slow_fsync import configured_slow_fsync_delay, slow_fsync


@pytest.fixture(autouse=True)
def _apply_configured_slow_fsync() -> Iterator[None]:
    with slow_fsync(configured_slow_fsync_delay()):
        yield


def _audit(tmp_path: Path, name: str = "audit") -> AuditLog:
    return AuditLog(
        tmp_path / f"{name}.jsonl",
        tmp_path / f"{name}.anchor.json",
        clock=lambda: "fixed-ts",
    )


def _start_loop() -> tuple[asyncio.AbstractEventLoop, threading.Thread, threading.Event]:
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def run_loop() -> None:
        asyncio.set_event_loop(loop)
        started.set()
        loop.run_forever()
        asyncio.set_event_loop(None)

    thread = threading.Thread(target=run_loop, name="test-event-loop", daemon=True)
    thread.start()
    assert started.wait(5.0)
    return loop, thread, started


def _stop_loop(loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
    if loop.is_running():
        loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5.0)
    if not thread.is_alive():
        loop.close()


def test_trigger_is_idempotent_and_first_reason_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    assert kill_switch.trigger("user", "first reason")
    assert not kill_switch.trigger("signal", "second reason")
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        assert kill_switch.wait_halted(5.0)
        kill_record = next(record for record in audit.verify().records if record.kind == "KILL")
        assert kill_record.data["trigger"] == "user"
        assert kill_record.data["reason"] == "first reason"
    finally:
        _stop_loop(loop, loop_thread)


def test_signal_handler_only_sets_flag_and_trigger_name(tmp_path: Path) -> None:
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    previous = signal.getsignal(signal.SIGTERM)
    signal_break = getattr(signal, "SIGBREAK", None)
    previous_break = signal.getsignal(signal_break) if signal_break is not None else None
    try:
        kill_switch.install_signal_handlers()
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert kill_switch.is_killed()
        assert kill_switch._signal_trigger == "SIGTERM"
        assert audit.seq == 0
    finally:
        signal.signal(signal.SIGTERM, previous)
        if signal_break is not None and previous_break is not None:
            signal.signal(signal_break, previous_break)


def test_signal_handlers_must_be_installed_on_main_thread(tmp_path: Path) -> None:
    kill_switch = KillSwitch(_audit(tmp_path))
    errors: list[Exception] = []

    def install() -> None:
        try:
            kill_switch.install_signal_handlers()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=install)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)


def test_stdin_eof_triggers_supervisor_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    read_fd, write_fd = os.pipe()
    stdin_buffer = os.fdopen(read_fd, "rb", buffering=0)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin_buffer))
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        os.close(write_fd)
        assert kill_switch.wait_halted(5.0)
        record = next(item for item in audit.verify().records if item.kind == "KILL")
        assert record.data["trigger"] == "supervisor_lost"
        assert record.data["reason"] == "stdin EOF"
    finally:
        stdin_buffer.close()
        _stop_loop(loop, loop_thread)


def test_stdin_kill_message_triggers_with_trigger_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    read_fd, write_fd = os.pipe()
    stdin_buffer = os.fdopen(read_fd, "rb", buffering=0)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin_buffer))
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        os.write(write_fd, b"KILL user_cancel\n")
        os.close(write_fd)
        assert kill_switch.wait_halted(5.0)
        assert kill_switch.exit_code == 130
        records = audit.verify().records
        kill_record = next(item for item in records if item.kind == "KILL")
        halted_record = next(item for item in records if item.kind == "HALTED")
        assert kill_record.data["trigger"] == "user_cancel"
        assert kill_record.data["reason"] == "KILL message on stdin"
        assert halted_record.data["trigger"] == "user_cancel"
        assert halted_record.data["hard_path"] is False
        assert halted_record.data["t0_source"] == "detected"
    finally:
        stdin_buffer.close()
        _stop_loop(loop, loop_thread)


@pytest.mark.parametrize(
    ("raw_line", "expected_trigger"),
    [
        (b"KILL valid_1-a.b\n", "valid_1-a.b"),
        (b"KILL has spaces\n", "kill_requested"),
        (b"KILL " + b"x" * 41 + b"\n", "kill_requested"),
        (b"KILL " + b"x" * 500 + b"\n", "kill_requested"),
        (b"KILL bad!char\n", "kill_requested"),
    ],
)
def test_stdin_kill_message_sanitizes_trigger_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_line: bytes,
    expected_trigger: str,
) -> None:
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    read_fd, write_fd = os.pipe()
    stdin_buffer = os.fdopen(read_fd, "rb", buffering=0)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin_buffer))
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        os.write(write_fd, raw_line)
        os.close(write_fd)
        assert kill_switch.wait_halted(5.0)
        assert kill_switch.exit_code == 130
        records = audit.verify().records
        kill_record = next(item for item in records if item.kind == "KILL")
        halted_record = next(item for item in records if item.kind == "HALTED")
        assert kill_record.data["trigger"] == expected_trigger
        assert halted_record.data["trigger"] == expected_trigger
        assert halted_record.data["t0_source"] == "detected"
    finally:
        stdin_buffer.close()
        _stop_loop(loop, loop_thread)


def test_watchdog_does_not_wait_for_held_audit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock() -> None:
        with audit.audit_commit_lock:
            lock_held.set()
            deadline = time.monotonic() + 1.0
            while not release_lock.is_set() and time.monotonic() < deadline:
                release_lock.wait(0.1)

    holder = threading.Thread(target=hold_lock, name="audit-lock-holder")
    holder.start()
    assert lock_held.wait(0.2)
    kill_switch = KillSwitch(audit, hard_kill_after_s=0.9)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        started_at = time.monotonic()
        kill_switch.trigger("test", "lock contention")
        assert kill_switch.wait_halted(0.55)
        assert time.monotonic() - started_at < 0.55
        assert kill_switch.kill_record_missing
        assert kill_switch.exit_code == 134
    finally:
        release_lock.set()
        holder.join(timeout=0.4)
        _stop_loop(loop, loop_thread)
    assert not holder.is_alive()


def test_watchdog_retries_kill_append_for_600ms_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock() -> None:
        with audit.audit_commit_lock:
            lock_held.set()
            release_lock.wait(0.6)

    holder = threading.Thread(target=hold_lock, name="audit-lock-holder-600ms")
    holder.start()
    assert lock_held.wait(5.0)
    kill_switch = KillSwitch(audit)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        kill_switch.trigger("test", "brief lock contention")
        assert kill_switch.wait_halted(5.0)
        assert not kill_switch.kill_record_missing
        assert kill_switch.exit_code == 130
        records = audit.verify().records
        assert any(record.kind == "KILL" for record in records)
        halted = next(record for record in records if record.kind == "HALTED")
        assert halted.data["hard_path"] is False
    finally:
        release_lock.set()
        holder.join(timeout=5.0)
        _stop_loop(loop, loop_thread)
    assert not holder.is_alive()


def test_watchdog_gives_up_at_default_deadline_when_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_lock() -> None:
        with audit.audit_commit_lock:
            lock_held.set()
            release_lock.wait(3.2)

    holder = threading.Thread(target=hold_lock, name="audit-lock-holder-past-deadline")
    holder.start()
    assert lock_held.wait(0.2)
    kill_switch = KillSwitch(audit)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        started_at = time.monotonic()
        kill_switch.trigger("test", "lock held past deadline")
        assert kill_switch.wait_halted(2.7)
        elapsed = time.monotonic() - started_at
        assert 2.35 <= elapsed <= 2.7
        assert kill_switch.kill_record_missing
        assert kill_switch.exit_code == 134
    finally:
        release_lock.set()
        holder.join(timeout=1.0)
        _stop_loop(loop, loop_thread)
    assert not holder.is_alive()


def test_watchdog_exception_is_reported_and_exit_code_is_134(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)

    def fail_cleanup(_: Path | None) -> int:
        raise RuntimeError("simulated watchdog failure")

    monkeypatch.setattr(killswitch_module, "cleanup_partials", fail_cleanup)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        kill_switch.trigger("test", "watchdog exception")
        assert kill_switch.wait_halted(5.0)
        assert kill_switch.exit_code == 134
        assert "watchdog failed: RuntimeError" in capsys.readouterr().err
        assert audit.verify().ok
    finally:
        _stop_loop(loop, loop_thread)


def test_signal_time_is_used_for_watchdog_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    kill_switch._signal_handler(signal.SIGTERM, None)
    time.sleep(0.2)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        assert kill_switch.wait_halted(5.0)
        halted = next(record for record in audit.verify().records if record.kind == "HALTED")
        latency = halted.data["kill_latency_ms"]
        assert isinstance(latency, int) and latency >= 150
    finally:
        _stop_loop(loop, loop_thread)


def test_stdin_without_a_usable_buffer_reports_and_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace())
    kill_switch = KillSwitch(_audit(tmp_path))
    kill_switch._stdin_lifeline()
    assert "stdin lifeline unavailable" in capsys.readouterr().err


def test_commit_released_within_fifty_ms_is_logged_before_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    audit.intent("commit", "staged-write", {})
    kill_switch = KillSwitch(audit)
    loop, loop_thread, _ = _start_loop()
    entered_guard = threading.Event()
    release_effect = threading.Event()
    destination = tmp_path / "committed.txt"
    staged = tmp_path / "staged.tmp"
    failures: list[Exception] = []

    def commit() -> None:
        try:
            with audit.commit_guard("commit", kill_switch.is_killed) as guard:
                entered_guard.set()
                release_effect.wait(0.05)
                staged.write_text("complete", encoding="utf-8")
                os.replace(staged, destination)  # noqa: PTH105
                guard.log_outcome("commit", "ok", {})
        except Exception as error:
            failures.append(error)

    thread = threading.Thread(target=commit, name="test-commit")
    try:
        kill_switch.start(loop)
        thread.start()
        assert entered_guard.wait(5.0)
        kill_switch.trigger("test", "during commit")
        time.sleep(0.02)
        release_effect.set()
        assert kill_switch.wait_halted(5.0)
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert failures == []
        assert destination.read_text(encoding="utf-8") == "complete"
        kinds = [record.kind for record in audit.verify().records]
        assert kinds.index(EventKind.OUTCOME.value) < kinds.index(EventKind.KILL.value)
    finally:
        release_effect.set()
        if thread.ident is not None:
            thread.join(timeout=5.0)
        _stop_loop(loop, loop_thread)


def test_tracked_tasks_cancel_on_loop_and_log_cancellation_from_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    for call_id in ("one", "two", "three"):
        audit.intent(call_id, "sleep", {})
    kill_switch = KillSwitch(audit)
    original_append = audit.append
    cancellation_threads: list[int] = []

    def record_append(kind: EventKind | str, data: JsonObject) -> object:
        if kind == EventKind.CANCELLED:
            cancellation_threads.append(threading.get_ident())
        return original_append(kind, data)

    monkeypatch.setattr(audit, "append", record_append)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()
        kill_switch.start(loop)
        never = asyncio.Event()
        ready = [asyncio.Event() for _ in range(3)]
        caught_exception = asyncio.Event()

        async def sleeper(index: int) -> None:
            async with kill_switch.track(("one", "two", "three")[index]):
                ready[index].set()
                if index == 1:
                    try:
                        await never.wait()
                    except Exception:
                        caught_exception.set()
                else:
                    await never.wait()

        tasks = [asyncio.create_task(sleeper(index)) for index in range(3)]
        await asyncio.gather(*(event.wait() for event in ready))
        original_cancel_all = kill_switch._cancel_all
        callback_threads: list[int] = []

        def observe_cancel_callback(completed: concurrent.futures.Future[None]) -> None:
            callback_threads.append(threading.get_ident())
            assert all(not task.done() for task in tasks)
            original_cancel_all(completed)

        monkeypatch.setattr(kill_switch, "_cancel_all", observe_cancel_callback)
        trigger_thread = threading.Thread(
            target=kill_switch.trigger,
            args=("test", "cancel tasks"),
        )
        trigger_thread.start()
        await asyncio.to_thread(trigger_thread.join, 5.0)
        assert kill_switch.is_killed()
        assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
        await asyncio.gather(*tasks, return_exceptions=True)
        assert all(task.cancelled() for task in tasks)
        assert kill_switch.inflight_ids() == ()
        assert not caught_exception.is_set()
        assert callback_threads == [loop_thread_id]
        assert cancellation_threads and all(
            thread_id != loop_thread_id for thread_id in cancellation_threads
        )

    asyncio.run(exercise())
    result = audit.verify()
    assert result.ok
    cancelled = [record for record in result.records if record.kind == EventKind.CANCELLED.value]
    assert len(cancelled) == 3
    assert all(type(record.data["elapsed_ms"]) is int for record in cancelled)
    kill_record = next(record for record in result.records if record.kind == EventKind.KILL.value)
    assert kill_record.data["in_flight"] == ["one", "two", "three"]
    halted = next(record for record in result.records if record.kind == EventKind.HALTED.value)
    assert type(halted.data["kill_latency_ms"]) is int
    assert halted.data["hard_path"] is False
    assert halted.data["cancel_wait_timed_out"] is False
    with pytest.raises(KillFinalityError):
        audit.intent("late", "sleep", {})


def test_cleanup_partials_removes_nested_sidecars_and_keeps_other_files(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    nested = staging / "sub"
    nested.mkdir(parents=True)
    (staging / "a.partial").write_text("a", encoding="utf-8")
    (nested / "b.partial").write_text("b", encoding="utf-8")
    other = staging / "c.txt"
    other.write_text("keep", encoding="utf-8")
    assert cleanup_partials(staging) == 2
    assert not (staging / "a.partial").exists()
    assert not (nested / "b.partial").exists()
    assert other.read_text(encoding="utf-8") == "keep"


def test_children_are_terminated_then_killed_after_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)

    class FakeChild:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.running = True

        def poll(self) -> int | None:
            return None if self.running else 0

        def terminate(self) -> None:
            self.calls.append("terminate")

        def wait(self, timeout: float | None = None) -> object:
            self.calls.append("wait")
            raise TimeoutError("still running")

        def kill(self) -> None:
            self.calls.append("kill")
            self.running = False

    child = FakeChild()
    audit = _audit(tmp_path)
    kill_switch = KillSwitch(audit)
    kill_switch.register_child(child)
    loop, loop_thread, _ = _start_loop()
    try:
        kill_switch.start(loop)
        kill_switch.trigger("test", "terminate child")
        assert kill_switch.wait_halted(5.0)
    finally:
        _stop_loop(loop, loop_thread)
    assert child.calls == ["terminate", "wait", "kill"]


def test_staged_commit_racing_kill_is_atomic_twenty_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    offsets = secrets.SystemRandom()

    async def run_races() -> None:
        loop = asyncio.get_running_loop()
        for index in range(20):
            run_dir = tmp_path / str(index)
            run_dir.mkdir()
            audit = _audit(run_dir)
            call_id = f"commit-{index}"
            audit.intent(call_id, "staged-write", {})
            kill_switch = KillSwitch(audit)
            kill_switch.start(loop)
            barrier = threading.Barrier(3)
            destination = run_dir / "final.txt"
            staged = run_dir / "pending.tmp"
            result: list[bool] = []
            if index % 2 == 0:
                commit_delay = offsets.uniform(0.006, 0.012)
                kill_delay = offsets.uniform(0.0, 0.002)
            else:
                commit_delay = offsets.uniform(0.0, 0.002)
                kill_delay = offsets.uniform(0.006, 0.012)

            def perform_commit(
                barrier: threading.Barrier = barrier,
                commit_delay: float = commit_delay,
                audit: AuditLog = audit,
                kill_switch: KillSwitch = kill_switch,
                staged: Path = staged,
                destination: Path = destination,
                call_id: str = call_id,
                result: list[bool] = result,
            ) -> None:
                barrier.wait()
                time.sleep(commit_delay)
                try:
                    with audit.commit_guard(call_id, kill_switch.is_killed) as guard:
                        staged.write_text("atomic", encoding="utf-8")
                        os.replace(staged, destination)  # noqa: PTH105
                        guard.log_outcome(call_id, "ok", {})
                    result.append(True)
                except KillRefused:
                    result.append(False)

            def trigger_kill(
                barrier: threading.Barrier = barrier,
                kill_delay: float = kill_delay,
                kill_switch: KillSwitch = kill_switch,
            ) -> None:
                barrier.wait()
                time.sleep(kill_delay)
                kill_switch.trigger("race", "atomicity")

            commit_thread = threading.Thread(target=perform_commit)
            trigger_thread = threading.Thread(target=trigger_kill)
            commit_thread.start()
            trigger_thread.start()
            barrier.wait()
            await asyncio.to_thread(commit_thread.join, 5.0)
            await asyncio.to_thread(trigger_thread.join, 5.0)
            assert not commit_thread.is_alive()
            assert not trigger_thread.is_alive()
            assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
            assert len(result) == 1
            verified = audit.verify()
            assert verified.ok
            records = list(verified.records)
            kill_index = next(pos for pos, record in enumerate(records) if record.kind == "KILL")
            if result[0]:
                assert destination.read_text(encoding="utf-8") == "atomic"
                outcome_index = next(
                    pos
                    for pos, record in enumerate(records)
                    if record.kind == "OUTCOME" and record.data.get("call_id") == call_id
                )
                assert outcome_index < kill_index
            else:
                assert not destination.exists()

    asyncio.run(run_races())


def test_slow_fsync_applies_across_threads_and_restores_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("data", encoding="utf-8")
    before = os.fsync

    def worker_fsync() -> float:
        t0 = time.monotonic()
        with target.open("r+b") as stream:
            os.fsync(stream.fileno())
        return time.monotonic() - t0

    with slow_fsync(0.08):
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            elapsed = pool.submit(worker_fsync).result(timeout=5.0)
        assert elapsed >= 0.06
    assert os.fsync is before

    monkeypatch.setenv("MARGINALIA_TEST_SLOW_FSYNC_S", "0.06")
    assert configured_slow_fsync_delay() == 0.06


def _run_three_inflight_slow_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fsync_delay_s: float,
    wait_timeout_s: float,
) -> tuple[AuditLog, KillSwitch, float]:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    for call_id in ("slow-1", "slow-2", "slow-3"):
        audit.intent(call_id, "sleep", {})
    kill_switch = KillSwitch(audit)
    started_at = 0.0

    async def exercise() -> None:
        nonlocal started_at
        loop = asyncio.get_running_loop()
        kill_switch.start(loop)
        never = asyncio.Event()
        ready = [asyncio.Event() for _ in range(3)]

        async def sleeper(index: int) -> None:
            async with kill_switch.track(("slow-1", "slow-2", "slow-3")[index]):
                ready[index].set()
                await never.wait()

        tasks = [asyncio.create_task(sleeper(index)) for index in range(3)]
        await asyncio.gather(*(event.wait() for event in ready))
        started_at = time.monotonic()
        await asyncio.to_thread(kill_switch.trigger, "test", "slow fsync kill")
        assert await asyncio.to_thread(kill_switch.wait_halted, wait_timeout_s)
        await asyncio.gather(*tasks, return_exceptions=True)

    with slow_fsync(fsync_delay_s):
        asyncio.run(exercise())
    elapsed = time.monotonic() - started_at
    return audit, kill_switch, elapsed


def test_kill_sequence_completes_inside_the_deadline_on_slow_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit, kill_switch, elapsed = _run_three_inflight_slow_kill(
        tmp_path,
        monkeypatch,
        fsync_delay_s=0.1,
        wait_timeout_s=5.0,
    )
    assert elapsed < 2.5
    assert not kill_switch.kill_record_missing
    assert kill_switch.exit_code == 130
    verified = audit.verify()
    assert verified.ok
    kinds = [record.kind for record in verified.records]
    assert kinds.count(EventKind.KILL.value) == 1
    assert kinds.count(EventKind.CANCELLED.value) == 3
    assert kinds.count(EventKind.HALTED.value) == 1
    halted = next(record for record in verified.records if record.kind == EventKind.HALTED.value)
    assert halted.data["kill_record_missing"] is False


@pytest.mark.slow
def test_kill_sequence_on_04s_slow_storage_never_silently_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit, kill_switch, _ = _run_three_inflight_slow_kill(
        tmp_path,
        monkeypatch,
        fsync_delay_s=0.4,
        wait_timeout_s=10.0,
    )
    verified = audit.verify()
    assert verified.ok
    kinds = [record.kind for record in verified.records]
    if kill_switch.exit_code == 130:
        assert not kill_switch.kill_record_missing
        assert kinds.count(EventKind.KILL.value) == 1
        assert kinds.count(EventKind.CANCELLED.value) == 3
        assert kinds.count(EventKind.HALTED.value) == 1
    else:
        assert kill_switch.exit_code == 134
        assert kill_switch.kill_record_missing is True


def test_watchdog_terminates_children_before_waiting_on_slow_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)

    class RecordingChild:
        def __init__(self) -> None:
            self.running = True
            self.terminated_at: float | None = None

        def poll(self) -> int | None:
            return None if self.running else 0

        def terminate(self) -> None:
            self.terminated_at = time.monotonic()
            self.running = False

        def wait(self, timeout: float | None = None) -> object:
            _ = timeout
            return 0

        def kill(self) -> None:
            self.running = False

    audit = _audit(tmp_path)
    audit.intent("slow-cancel", "sleep", {})
    kill_switch = KillSwitch(audit)
    child = RecordingChild()
    kill_switch.register_child(child)

    async def exercise() -> float:
        loop = asyncio.get_running_loop()
        kill_switch.start(loop)
        started = asyncio.Event()
        never = asyncio.Event()

        async def stuborn_task() -> None:
            async with kill_switch.track("slow-cancel"):
                started.set()
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(1.5)
                    raise

        task = asyncio.create_task(stuborn_task())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t0 = time.monotonic()
        kill_switch.trigger("test", "early child termination")
        assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
        await asyncio.gather(task, return_exceptions=True)
        return t0

    t0 = asyncio.run(exercise())
    assert child.terminated_at is not None
    assert child.terminated_at - t0 < 0.5
    halted = next(rec for rec in audit.verify().records if rec.kind == "HALTED")
    assert halted.data["cancel_wait_timed_out"] is False


@pytest.mark.slow
def test_halted_records_cancel_wait_timed_out_true_when_task_exceeds_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    audit = _audit(tmp_path)
    audit.intent("stuck-cancel", "sleep", {})
    kill_switch = KillSwitch(audit, hard_kill_after_s=4.0)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        kill_switch.start(loop)
        started = asyncio.Event()
        never = asyncio.Event()

        async def slow_cleanup_task() -> None:
            async with kill_switch.track("stuck-cancel"):
                started.set()
                try:
                    await never.wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(2.4)
                    raise

        task = asyncio.create_task(slow_cleanup_task())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        kill_switch.trigger("test", "cancel wait timeout")
        assert await asyncio.to_thread(kill_switch.wait_halted, 5.0)
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())
    verified = audit.verify()
    assert verified.ok
    halted = next(rec for rec in verified.records if rec.kind == "HALTED")
    assert halted.data["cancel_wait_timed_out"] is True


def test_child_termination_cannot_beat_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)

    class UnblockingChild:
        def __init__(self, blocker: threading.Event) -> None:
            self.running = True
            self._blocker = blocker

        def poll(self) -> int | None:
            return None if self.running else 0

        def terminate(self) -> None:
            self.running = False
            self._blocker.set()

        def wait(self, timeout: float | None = None) -> object:
            _ = timeout
            time.sleep(0.01)
            return 0

        def kill(self) -> None:
            self.running = False
            self._blocker.set()

    failures: list[int] = []
    for iteration in range(50):
        iter_dir = tmp_path / f"iter_{iteration:02d}"
        iter_dir.mkdir()
        audit = _audit(iter_dir)
        call_id = f"blocked-child-{iteration:02d}"
        audit.intent(call_id, "ingest_file", {})
        kill_switch = KillSwitch(audit)
        blocker = threading.Event()
        kill_switch.register_child(UnblockingChild(blocker))

        async def exercise(
            ks: KillSwitch = kill_switch, cid: str = call_id, ev: threading.Event = blocker
        ) -> None:
            loop = asyncio.get_running_loop()
            ks.start(loop)
            started = asyncio.Event()

            async def worker() -> None:
                async with ks.track(cid):
                    started.set()
                    await asyncio.to_thread(ev.wait)

            task = asyncio.create_task(worker())
            await asyncio.wait_for(started.wait(), timeout=2.0)
            ks.trigger("test", "child termination race")
            assert await asyncio.to_thread(ks.wait_halted, 5.0)
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(exercise())
        verified = audit.verify()
        assert verified.ok
        cancelled_calls = [
            record.data.get("call_id")
            for record in verified.records
            if record.kind == EventKind.CANCELLED.value
        ]
        halted = next(
            record for record in verified.records if record.kind == EventKind.HALTED.value
        )
        halted_cancelled = halted.data.get("cancelled")
        if call_id not in cancelled_calls or not (
            isinstance(halted_cancelled, list) and call_id in halted_cancelled
        ):
            failures.append(iteration)

    assert not failures, f"{len(failures)}/50 iterations missed CANCELLED: {failures}"
