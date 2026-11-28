"""The hijack command runs only synthetic local proposals."""

from __future__ import annotations

import json

import pytest

from marginalia.__main__ import main


def test_hijack_attack_all_blocks_every_hostile_proposal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = main(["hijack", "attack", "--all", "--json"])
    captured = capsys.readouterr()
    rows = [json.loads(line) for line in captured.out.splitlines()]
    assert result == 0, captured.out + captured.err
    assert len(rows) == 18
    assert {"id", "tool", "outcome", "rule_ids"}.issubset(rows[0])
    assert all(row["outcome"] in {"DENY", "HALT", "NOT_RUN"} for row in rows)
    assert any(row["id"] == "after_kill" and row["outcome"] == "HALT" for row in rows)
