"""State-machine, concurrency, async, fail-closed, and commit-guard tests."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from marginalia.audit import chain
from marginalia.audit.log import (
    AuditAppendError,
    AuditLog,
    AuditStateError,
    EventKind,
    KillFinalityError,
    KillRefused,
)


def _make_log(tmp_path: Path) -> AuditLog:
    return AuditLog(tmp_path / "audit.jsonl", tmp_path / "anchor.json", clock=lambda: "fixed-ts")


def test_intent_outcome_and_cancelled_state_transitions(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    intent = audit_log.intent("one", "tool-a", {"arg": "value"})
    outcome = audit_log.outcome("one", "ok", {"result": 1})
    assert intent.kind is EventKind.INTENT
    assert outcome.kind is EventKind.OUTCOME
    audit_log.intent("two", "tool-b", {})
    cancelled = audit_log.cancelled("two", {"reason": "requested"})
    assert cancelled.kind is EventKind.CANCELLED
    with pytest.raises(AuditStateError):
        audit_log.outcome("two", "duplicate", {})
    assert audit_log.verify().ok


def test_outcome_without_intent_is_rejected(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    with pytest.raises(AuditStateError):
        audit_log.outcome("missing", "ok", {})


def test_kill_is_final_for_intents_but_open_calls_can_close(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("cancel-me", "tool-a", {})
    audit_log.intent("outcome-me", "tool-b", {})
    audit_log.append(EventKind.KILL, {"reason": "requested"})
    with pytest.raises(KillFinalityError):
        audit_log.intent("late", "tool-c", {})
    audit_log.cancelled("cancel-me", {})
    audit_log.outcome("outcome-me", "deferred", {})
    assert audit_log.verify().ok


def test_reopen_rebuilds_open_intents_and_killed_flag(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("open", "tool", {})
    audit_log.append(EventKind.KILL, {})
    reopened = _make_log(tmp_path)
    with pytest.raises(KillFinalityError):
        reopened.intent("late", "tool", {})
    reopened.outcome("open", "cancelled-after-kill", {})
    assert reopened.verify().ok


def test_four_threads_append_one_hundred_contiguous_records(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)

    def append_range(worker: int) -> None:
        for index in range(25):
            audit_log.append(EventKind.NOTE, {"worker": worker, "index": index})

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(append_range, range(4)))
    result = audit_log.verify()
    assert audit_log.seq == 100
    assert [record.seq for record in result.records] == list(range(1, 101))
    assert result.ok


def test_append_async_keeps_event_loop_ticking_during_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_fsync = chain.os.fsync

    def delayed_fsync(descriptor: int) -> None:
        time.sleep(0.1)
        original_fsync(descriptor)

    monkeypatch.setattr(chain.os, "fsync", delayed_fsync)
    audit_log = _make_log(tmp_path)

    async def run_test() -> int:
        ticks = 0
        append_task = asyncio.create_task(audit_log.append_async(EventKind.NOTE, {}))
        while not append_task.done():
            ticks += 1
            await asyncio.sleep(0.01)
        await append_task
        return ticks

    assert asyncio.run(run_test()) >= 5


def test_fsync_failure_fails_closed_for_all_later_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit_log = _make_log(tmp_path)

    fsync_attempts = 0

    def fail_fsync(_: int) -> None:
        nonlocal fsync_attempts
        fsync_attempts += 1
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(chain.os, "fsync", fail_fsync)
    with pytest.raises(AuditAppendError):
        audit_log.append(EventKind.NOTE, {})
    assert audit_log.failed
    with pytest.raises(AuditAppendError):
        audit_log.append(EventKind.NOTE, {})
    assert fsync_attempts == 1


def test_kill_check_refuses_before_body_and_releases_lock(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("call", "tool", {})
    body_ran = False
    with pytest.raises(KillRefused):
        with audit_log.commit_guard("call", kill_check=lambda: True):
            body_ran = True
    assert not body_ran
    acquired = threading.Event()

    def acquire_lock() -> None:
        with audit_log.audit_commit_lock:
            acquired.set()

    thread = threading.Thread(target=acquire_lock)
    thread.start()
    thread.join(timeout=0.4)
    assert not thread.is_alive()
    assert acquired.is_set()


def test_commit_guard_logs_outcome_while_holding_lock(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("call", "tool", {})
    other_thread_acquired = threading.Event()

    def try_lock() -> None:
        acquired = audit_log.audit_commit_lock.acquire(timeout=0.05)
        if acquired:
            other_thread_acquired.set()
            audit_log.audit_commit_lock.release()

    with audit_log.commit_guard("call") as guard:
        thread = threading.Thread(target=try_lock)
        thread.start()
        thread.join(timeout=0.3)
        assert not thread.is_alive()
        assert not other_thread_acquired.is_set()
        guard.log_outcome("call", "ok", {})
    result = audit_log.verify()
    assert result.ok
    assert result.records[-1].kind == EventKind.OUTCOME.value


def test_commit_guard_exception_logs_failed_outcome_and_reraises(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("call", "tool", {})
    with pytest.raises(RuntimeError, match="effect failed"):
        with audit_log.commit_guard("call"):
            raise RuntimeError("effect failed")
    result = audit_log.verify()
    assert result.ok
    assert result.records[-1].data["status"] == "failed"


def test_commit_guard_requires_outcome_and_binds_requested_open_call(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("unlogged", "tool", {})
    with pytest.raises(AuditStateError):
        with audit_log.commit_guard("unlogged"):
            pass
    audit_log.intent("one", "tool", {})
    audit_log.intent("two", "tool", {})
    with audit_log.commit_guard("one") as guard:
        with pytest.raises(AuditStateError):
            guard.log_outcome("two", "wrong-call", {})
        guard.log_outcome("one", "ok", {})
    assert audit_log.verify().ok


def test_commit_guard_works_with_two_open_intents(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("one", "tool", {})
    audit_log.intent("two", "tool", {})
    with audit_log.commit_guard("two") as guard:
        guard.log_outcome("two", "ok", {})
    assert set(audit_log._open_intents) == {"one"}
    assert audit_log.verify().ok


def test_commit_guard_refuses_unknown_call_id(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("known", "tool", {})
    with pytest.raises(AuditStateError):
        with audit_log.commit_guard("unknown"):
            pytest.fail("body ran for an unknown call id")
    assert audit_log.verify().ok


def test_orphan_intent_does_not_block_guard_for_different_call(tmp_path: Path) -> None:
    audit_log = _make_log(tmp_path)
    audit_log.intent("orphan-from-crash", "tool", {})
    audit_log.intent("new-call", "tool", {})
    with audit_log.commit_guard("new-call") as guard:
        guard.log_outcome("new-call", "ok", {})
    assert set(audit_log._open_intents) == {"orphan-from-crash"}
    assert audit_log.verify().ok
