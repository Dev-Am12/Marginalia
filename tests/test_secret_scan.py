"""Tests for the stdlib-only secret scanner."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from scripts.secret_scan import main, run_scan


def _fake_groq_key() -> str:
    return "gsk_" + "A" * 24


def test_repository_scan_finds_fake_groq_key_without_printing_it(
    tmp_path: Path, capsys: object
) -> None:
    (tmp_path / "sample.txt").write_text("credential=" + _fake_groq_key(), encoding="utf-8")
    result = run_scan(tmp_path, StringIO())
    output = StringIO()
    result = run_scan(tmp_path, output)
    assert result == 1
    assert "sample.txt:1: GROQ_KEY" in output.getvalue()
    assert _fake_groq_key() not in output.getvalue()


def test_stdin_scans_added_lines_only(monkeypatch: object, capsys: object) -> None:
    from io import StringIO
    import sys

    monkeypatch.setattr(sys, "stdin", StringIO("+" + _fake_groq_key() + "\n ordinary\n"))  # type: ignore[attr-defined]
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
    (tmp_path / ".env.example").write_text("OPENAI_API_KEY=nonempty-placeholder\n", encoding="utf-8")
    output = StringIO()
    result = run_scan(tmp_path, output)
    assert result == 1
    assert ".env.example:1: ENV_EXAMPLE_SECRET_NOT_EMPTY" in output.getvalue()
    assert "nonempty-placeholder" not in output.getvalue()
