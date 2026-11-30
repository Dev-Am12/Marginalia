"""Kill-point sweep verifying zero partial side effects, valid audit, and clean recovery."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.support.sweep import format_sweep_markdown, run_kill_sweep

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RESULTS_PATH = _REPO_ROOT / "tests" / "kill-sweep" / "RESULTS.md"


@pytest.mark.slow
def test_kill_point_sweep_all_checkpoints_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", None)
    report = run_kill_sweep(tmp_path)
    markdown = format_sweep_markdown(report)

    if os.environ.get("WRITE_SWEEP_RESULTS") == "1":
        _RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _RESULTS_PATH.write_text(markdown, encoding="utf-8")

    failures = report.failures
    assert not failures, "Kill-point sweep failures:\n" + "\n".join(
        f"- #{row.index} {row.call_id} ({row.tool}, {row.mode}): {'; '.join(row.errors)}"
        for row in failures
    )
    expected_points = 3 * len(report.baseline_checkpoints) + 1
    assert len(report.rows) == expected_points
    assert report.clean_halts == expected_points
    assert report.clean_recoveries == expected_points
    assert "target latency ms: <= 1000 (hard limit < 2000)" in markdown
    assert "rows over the 1000 ms target:" in markdown
