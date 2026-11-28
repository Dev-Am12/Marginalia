"""Tampering, truncation, anchor, and forced-exit verification tests."""

from __future__ import annotations

import json
from pathlib import Path

from marginalia.audit.chain import VerifyResult, append_next, canonical_json, verify, write_anchor


def _build_chain(path: Path, anchor: Path | None = None, count: int = 3) -> list[str]:
    lines: list[str] = []
    for index in range(count):
        append_next(path, "NOTE", {"n": index + 1}, f"t{index + 1}", anchor_path=anchor)
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    return lines


def _codes(result: VerifyResult) -> set[str]:
    return {problem.code for problem in result.problems}


def test_edited_record_field_fails_hash_verification(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    lines = _build_chain(chain_path, count=1)
    record = json.loads(lines[0])
    record["data"]["n"] = 99
    chain_path.write_bytes(canonical_json(record) + b"\n")
    result = verify(chain_path)
    assert not result.ok
    assert "BAD_HASH" in _codes(result)


def test_deleted_middle_record_fails_sequence_verification(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    lines = _build_chain(chain_path)
    chain_path.write_bytes((lines[0] + "\n" + lines[2] + "\n").encode("utf-8"))
    result = verify(chain_path)
    assert not result.ok
    assert "BAD_SEQ" in _codes(result)


def test_swapped_records_fail_sequence_verification(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    lines = _build_chain(chain_path, count=2)
    chain_path.write_bytes(("\n".join(reversed(lines)) + "\n").encode("utf-8"))
    result = verify(chain_path)
    assert not result.ok
    assert "BAD_SEQ" in _codes(result)


def test_line_boundary_truncation_is_detected_by_anchor(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.json"
    lines = _build_chain(chain_path, anchor_path, count=3)
    chain_path.write_bytes(("\n".join(lines[:2]) + "\n").encode("utf-8"))
    result = verify(chain_path, anchor_path=anchor_path)
    assert not result.ok
    assert "TAIL_TRUNCATED" in _codes(result)


def test_mid_line_truncation_without_recovery_is_partial_tail(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    _build_chain(chain_path, count=2)
    content = chain_path.read_bytes()
    chain_path.write_bytes(content[:-5])
    result = verify(chain_path)
    assert not result.ok
    assert "PARTIAL_TAIL" in _codes(result)


def test_anchor_pointing_to_another_hash_fails(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    record = append_next(chain_path, "NOTE", {}, "t")
    anchor_path = tmp_path / "anchor.json"
    write_anchor(anchor_path, record.seq, "f" * 64, "t")
    result = verify(chain_path, anchor_path=anchor_path)
    assert not result.ok
    assert "ANCHOR_MISMATCH" in _codes(result)


def test_expected_head_match_and_mismatch(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    record = append_next(chain_path, "NOTE", {}, "t")
    assert verify(chain_path, expect_head=record.hash).ok
    mismatched = verify(chain_path, expect_head="f" * 64)
    assert not mismatched.ok
    assert "HEAD_MISMATCH" in _codes(mismatched)


def test_forced_exit_record_marks_verified_chain_halted(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    append_next(chain_path, "FORCED_EXIT", {}, "t")
    result = verify(chain_path)
    assert result.ok
    assert result.status == "VERIFIED (HALTED_FORCED)"


def test_forced_exit_marker_file_marks_verified_chain_halted(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    append_next(chain_path, "NOTE", {}, "t")
    forced_path = tmp_path / "forced.exit"
    forced_path.touch()
    result = verify(chain_path, forced_exit_path=forced_path)
    assert result.ok
    assert result.status == "VERIFIED (HALTED_FORCED)"


def test_chain_longer_than_anchor_is_valid(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    anchor_path = tmp_path / "anchor.json"
    first = append_next(chain_path, "NOTE", {}, "t1", anchor_path=anchor_path)
    append_next(chain_path, "NOTE", {}, "t2")
    result = verify(chain_path, anchor_path=anchor_path)
    assert result.ok
    assert result.records[0].hash == first.hash


def test_missing_anchor_for_nonempty_chain_fails_closed(tmp_path: Path) -> None:
    chain_path = tmp_path / "audit.jsonl"
    append_next(chain_path, "NOTE", {}, "t")
    result = verify(chain_path, anchor_path=tmp_path / "missing-anchor.json")
    assert not result.ok
    assert "ANCHOR_MISMATCH" in _codes(result)
