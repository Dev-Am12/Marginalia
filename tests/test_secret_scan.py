"""Tests for the stdlib-only secret scanner."""

from __future__ import annotations

import sys
from io import StringIO
from pathlib import Path

import pytest

from scripts.secret_scan import main, run_scan


def _fake_groq_key() -> str:
    return "gsk_" + "A" * 24


def test_repository_scan_finds_fake_groq_key_without_printing_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "sample.txt").write_text("credential=" + _fake_groq_key(), encoding="utf-8")
    output = StringIO()
    result = run_scan(tmp_path, output)
    assert result == 1
    assert "sample.txt:1: GROQ_KEY" in output.getvalue()
    assert _fake_groq_key() not in output.getvalue()


def test_stdin_scans_added_lines_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", StringIO("+" + _fake_groq_key() + "\n ordinary\n"))
    result = main(["--stdin"])
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert result == 1
    assert "<stdin>:1: GROQ_KEY" in captured.out
    assert _fake_groq_key() not in captured.out


def test_clean_repository_scan_exits_zero(tmp_path: Path) -> None:
    output = StringIO()
    assert run_scan(tmp_path, output, ci=False) == 0
    assert output.getvalue() == ""


def test_nonempty_secret_in_env_example_is_flagged(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text(
        "OPENAI_API_KEY=nonempty-placeholder\n", encoding="utf-8"
    )
    output = StringIO()
    result = run_scan(tmp_path, output)
    assert result == 1
    assert ".env.example:1: ENV_EXAMPLE_SECRET_NOT_EMPTY" in output.getvalue()
    assert "nonempty-placeholder" not in output.getvalue()


def test_ci_reports_env_file_without_reading_it(tmp_path: Path) -> None:
    env_path = tmp_path / ".env.local"
    env_path.write_text("content that must not be scanned", encoding="utf-8")
    output = StringIO()
    assert run_scan(tmp_path, output, ci=True) == 1
    assert ".env.local:1: CI_ENV_FILE_PRESENT" in output.getvalue()
    assert "must not be scanned" not in output.getvalue()


def test_ci_reports_root_state_directory(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    output = StringIO()
    assert run_scan(tmp_path, output, ci=True) == 1
    assert "state/:1: CI_STATE_DIRECTORY_PRESENT" in output.getvalue()


def test_nested_state_and_cache_directories_are_scanned(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("state/\n", encoding="utf-8")
    nested_key = _fake_groq_key()
    for directory_name in ("state", "cache"):
        nested_dir = tmp_path / "nested" / directory_name
        nested_dir.mkdir(parents=True)
        (nested_dir / "sample.txt").write_text(nested_key, encoding="utf-8")
    output = StringIO()
    assert run_scan(tmp_path, output, ci=False) == 1
    assert "nested/state/sample.txt:1: GROQ_KEY" not in output.getvalue()
    assert "nested/cache/sample.txt:1: GROQ_KEY" in output.getvalue()


def test_repository_scan_skips_gitignored_untracked_paths(tmp_path: Path) -> None:
    for name in (".llm-test-unused", ".p1_case_tmp"):
        ignored = tmp_path / name
        ignored.mkdir()
        (ignored / "synthetic.txt").write_text(_fake_groq_key(), encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".llm-test-unused/\n.p1_*_tmp/\n", encoding="utf-8")
    output = StringIO()
    assert run_scan(tmp_path, output, ci=False) == 0
    assert output.getvalue() == ""


def test_openai_rule_requires_non_alphanumeric_boundary(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("task-force-assessment-report-final", encoding="utf-8")
    output = StringIO()
    assert run_scan(tmp_path, output, ci=False) == 0
    assert output.getvalue() == ""
