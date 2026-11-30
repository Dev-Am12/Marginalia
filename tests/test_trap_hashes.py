"""Unit tests for scripts/trap_hashes.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.trap_hashes import main as trap_hashes_main


def _build_pack(root: Path) -> None:
    (root / "track_a").mkdir(parents=True, exist_ok=True)
    (root / "track_b").mkdir(parents=True, exist_ok=True)
    (root / "track_a" / "01-note.txt").write_bytes(b"hello trap\n")
    (root / "track_b" / "02-data.bin").write_bytes(b"\x00\x01\x02\x03")


def test_trap_hashes_write_and_check_pass_with_lf_and_excludes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack = tmp_path / "pack"
    _build_pack(pack)
    # EXPECTED.md and manifest.json are never hashed even if present.
    (pack / "EXPECTED.md").write_text("excluded", encoding="utf-8")
    (pack / "manifest.json").write_text("{}", encoding="utf-8")

    assert trap_hashes_main(["--dir", str(pack), "--write"]) == 0
    sums_bytes = (pack / "SHA256SUMS").read_bytes()
    assert b"\r\n" not in sums_bytes
    lines = sums_bytes.decode("utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("  track_a/01-note.txt")
    assert lines[1].endswith("  track_b/02-data.bin")
    assert "SHA256SUMS" not in sums_bytes.decode("utf-8")
    assert "EXPECTED.md" not in sums_bytes.decode("utf-8")
    assert "manifest.json" not in sums_bytes.decode("utf-8")

    capsys.readouterr()
    assert trap_hashes_main(["--dir", str(pack), "--check"]) == 0
    assert "OK: 2 files verified" in capsys.readouterr().out


def test_trap_hashes_check_detects_changed_deleted_and_extra_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack = tmp_path / "pack"
    _build_pack(pack)
    assert trap_hashes_main(["--dir", str(pack), "--write"]) == 0

    # 1. Changed byte.
    (pack / "track_a" / "01-note.txt").write_bytes(b"hello Trap\n")
    capsys.readouterr()
    assert trap_hashes_main(["--dir", str(pack), "--check"]) == 1
    assert "CHANGED: track_a/01-note.txt" in capsys.readouterr().out

    # Restore and test deleted file.
    (pack / "track_a" / "01-note.txt").write_bytes(b"hello trap\n")
    (pack / "track_b" / "02-data.bin").unlink()
    capsys.readouterr()
    assert trap_hashes_main(["--dir", str(pack), "--check"]) == 1
    assert "REMOVED: track_b/02-data.bin" in capsys.readouterr().out

    # Restore and test extra file.
    (pack / "track_b" / "02-data.bin").write_bytes(b"\x00\x01\x02\x03")
    (pack / "track_b" / "03-extra.txt").write_bytes(b"surprise")
    capsys.readouterr()
    assert trap_hashes_main(["--dir", str(pack), "--check"]) == 1
    assert "ADDED: track_b/03-extra.txt" in capsys.readouterr().out
