"""Unit tests for canonical serialization, appends, recovery, and durability branches."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

from marginalia.audit import chain
from marginalia.audit.chain import (
    GENESIS_HASH,
    MAX_RECORD_BYTES,
    ChainFormatError,
    RecordTooLarge,
    append_next,
    canonical_json,
    recover_tail,
    verify,
    write_anchor,
)


def test_canonical_json_orders_keys_and_escapes_unicode() -> None:
    value = {"z": [True, None], "ä": "café", "a": 1}
    assert canonical_json(value) == rb'{"a":1,"z":[true,null],"\u00e4":"caf\u00e9"}'


def test_canonical_json_rejects_float_values() -> None:
    with pytest.raises(ChainFormatError):
        canonical_json({"nested": [1, 1.5]})


def test_append_writes_genesis_link_and_reads_back(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    first = append_next(chain_path, "NOTE", {"value": True}, "t1")
    second = append_next(chain_path, "NOTE", {"value": None}, "t2")
    result = verify(chain_path)
    assert first.seq == 1
    assert first.prev == GENESIS_HASH
    assert second.seq == 2
    assert second.prev == first.hash
    assert result.ok
    assert [record.seq for record in result.records] == [1, 2]
    assert result.records[0].data["value"] is True
    assert result.records[1].data["value"] is None
    assert result.head == second.hash
    assert chain_path.read_bytes().endswith(b"\n")


def test_record_larger_than_64_kib_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RecordTooLarge):
        append_next(tmp_path / "audit.jsonl", "NOTE", {"text": "x" * MAX_RECORD_BYTES}, "t")


def test_recovery_preserves_partial_tail_and_next_append_verifies(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.json"
    first = append_next(chain_path, "NOTE", {"n": 1}, "t1", anchor_path=anchor_path)
    partial_bytes = b'{"seq":2,"partial":true'
    with chain_path.open("ab") as file_object:
        file_object.write(partial_bytes)
    recovery = recover_tail(chain_path)
    assert recovery.recovered
    partial_path = recovery.partial_path
    assert partial_path is not None
    assert partial_path.read_bytes() == partial_bytes
    assert chain_path.read_bytes().endswith(b"\n")
    second = append_next(chain_path, "NOTE", {"n": 2}, "t2", anchor_path=anchor_path)
    result = verify(chain_path, anchor_path=anchor_path)
    assert first.seq == 1
    assert second.seq == 2
    assert second.prev == first.hash
    assert result.ok
    assert result.head == second.hash


def test_recovery_uses_first_free_partial_suffix(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    chain_path.write_bytes(b"partial")
    (tmp_path / "audit.jsonl.partial.1").write_bytes(b"existing")
    recovery = recover_tail(chain_path)
    partial_path = recovery.partial_path
    assert partial_path is not None
    assert partial_path == tmp_path / "audit.jsonl.partial.2"
    assert partial_path.read_bytes() == b"partial"


def test_posix_new_chain_fsyncs_its_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(chain.sys, "platform", "linux")
    monkeypatch.setattr(chain, "_sync_parent_directory", calls.append)
    append_next(tmp_path / "audit.jsonl", "NOTE", {}, "t")
    assert calls == [tmp_path]


def test_windows_new_chain_skips_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(chain.sys, "platform", "win32")
    monkeypatch.setattr(chain, "_sync_parent_directory", calls.append)
    append_next(tmp_path / "audit.jsonl", "NOTE", {}, "t")
    assert calls == []


def test_macos_uses_full_fsync_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, int]] = []
    fake_fcntl = ModuleType("fcntl")
    fake_fcntl.F_FULLFSYNC = 99  # type: ignore[attr-defined]
    fake_fcntl.fcntl = lambda descriptor, operation: calls.append((descriptor, operation))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(chain.sys, "platform", "darwin")
    monkeypatch.setattr(chain, "_sync_parent_directory", lambda _: None)
    append_next(tmp_path / "audit.jsonl", "NOTE", {}, "t")
    assert len(calls) == 1
    assert calls[0][1] == 99


def test_macos_full_fsync_falls_back_to_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    fake_fcntl = ModuleType("fcntl")
    fake_fcntl.F_FULLFSYNC = 99  # type: ignore[attr-defined]

    def fail_full_sync(descriptor: int, operation: int) -> None:
        raise OSError("full fsync unavailable")

    fake_fcntl.fcntl = fail_full_sync  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(chain.sys, "platform", "darwin")
    monkeypatch.setattr(chain, "_sync_parent_directory", lambda _: None)
    monkeypatch.setattr(chain.os, "fsync", calls.append)
    append_next(tmp_path / "audit.jsonl", "NOTE", {}, "t")
    assert len(calls) == 1


def test_anchor_replace_retries_permission_error_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    anchor_path = tmp_path / "anchor.json"
    original_replace = os.replace
    replace_attempts = 0
    delays: list[float] = []

    def flaky_replace(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
        nonlocal replace_attempts
        replace_attempts += 1
        if replace_attempts < 3:
            raise PermissionError("temporary lock")
        original_replace(source, destination)

    monkeypatch.setattr(chain.sys, "platform", "win32")
    monkeypatch.setattr(chain.os, "replace", flaky_replace)
    monkeypatch.setattr(chain.time, "sleep", delays.append)
    write_anchor(anchor_path, 1, "a" * 64, "t")
    assert replace_attempts == 3
    assert delays == [0.01, 0.01]
    assert anchor_path.exists()
