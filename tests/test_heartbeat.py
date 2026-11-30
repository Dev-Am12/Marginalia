"""Atomic heartbeat writer and tolerant reader tests."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from marginalia.control import heartbeat
from marginalia.control.heartbeat import HeartbeatWriter, read_heartbeat


def _wait_for_file(path: Path, timeout: float = 0.4) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = read_heartbeat(path)
        if snapshot is not None:
            return snapshot
        threading.Event().wait(0.005)
    raise AssertionError("heartbeat was not written before timeout")


def test_heartbeat_sequence_increases_and_has_required_fields(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    writer = HeartbeatWriter(
        path,
        interval_s=0.005,
        progress_fn=lambda: 7,
        rate_wait_fn=lambda: True,
    )
    try:
        first = _wait_for_file(path)
        first_seq = first["seq"]
        assert isinstance(first_seq, int)
        deadline = time.monotonic() + 1.5
        latest = first
        latest_seq = first_seq
        while latest_seq <= first_seq and time.monotonic() < deadline:
            time.sleep(0.005)
            value = read_heartbeat(path)
            if value is not None:
                latest = value
                value_seq = value["seq"]
                assert isinstance(value_seq, int)
                latest_seq = value_seq
        assert latest_seq > first_seq
        assert latest["pid"] == os.getpid()
        assert latest["progress"] == 7
        assert latest["rate_limit_wait"] is True
        assert isinstance(latest["ts"], str)
    finally:
        writer.stop()
    assert writer.failure is None
    assert list(tmp_path.glob("*.tmp")) == []


def test_reader_loop_never_observes_a_partial_replacement(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    writer = HeartbeatWriter(
        path,
        interval_s=0.001,
        progress_fn=lambda: 1,
        rate_wait_fn=lambda: False,
    )
    try:
        for _ in range(200):
            if path.exists():
                try:
                    raw = path.read_text(encoding="utf-8")
                except (PermissionError, FileNotFoundError):
                    continue
                snapshot = json.loads(raw)
                assert isinstance(snapshot, dict)
                assert set(snapshot) == {"seq", "ts", "pid", "progress", "rate_limit_wait"}
            time.sleep(0.001)
    finally:
        writer.stop()


def test_replace_retries_permission_error_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "heartbeat.json"
    original_replace = os.replace
    attempts = 0

    def flaky_replace(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError("temporary replace lock")
        original_replace(source, destination)

    monkeypatch.setattr(heartbeat.os, "replace", flaky_replace)
    writer = HeartbeatWriter(
        path,
        interval_s=0.1,
        progress_fn=lambda: 0,
        rate_wait_fn=lambda: False,
    )
    try:
        snapshot = _wait_for_file(path)
        assert snapshot["seq"] == 1
    finally:
        writer.stop()
    assert attempts >= 3
    assert writer.failure is None


@pytest.mark.parametrize(
    "error",
    [PermissionError("denied"), FileNotFoundError("missing"), json.JSONDecodeError("bad", "", 0)],
)
def test_reader_tolerates_expected_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    path = tmp_path / "heartbeat.json"

    def fail_read(*args: object, **kwargs: object) -> str:
        raise error

    monkeypatch.setattr(Path, "read_text", fail_read)
    assert read_heartbeat(path) is None


def test_reader_returns_none_for_invalid_json_and_documents_semantics(tmp_path: Path) -> None:
    path = tmp_path / "heartbeat.json"
    path.write_text("{", encoding="utf-8")
    assert read_heartbeat(path) is None
    assert "no new information" in (read_heartbeat.__doc__ or "")
