"""Tests for the minimal command-line interface."""

from __future__ import annotations

from marginalia.__main__ import main


def test_version_option_prints_version(capsys: object) -> None:
    result = main(["--version"])
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert result == 0
    assert captured.out == "marginalia 0.0.0\n"
