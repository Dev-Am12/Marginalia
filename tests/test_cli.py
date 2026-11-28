"""Tests for the minimal command-line interface."""

from __future__ import annotations

import pytest

from marginalia.__main__ import main


def test_version_option_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    result = main(["--version"])
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == "marginalia 0.0.0\n"
