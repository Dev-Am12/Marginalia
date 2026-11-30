"""End-to-end slow tests for the keyless ``marginalia killdrill`` command."""

from __future__ import annotations

import re

import pytest

from marginalia.__main__ import main as cli_main


@pytest.mark.slow
def test_killdrill_cooperative_passes_and_prints_evidence(
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    code = cli_main(["killdrill"])
    output = capsys.readouterr().out

    assert code == 0, output
    assert "FAKE MODEL FOR THE DRILL" in output
    assert "=== KILLDRILL COOPERATIVE STAGE ===" in output
    assert "worker_delay_s: 20 (killed before it could finish)" in output
    assert "trigger: cli" in output
    assert "forced: no" in output
    assert "kill_latency_ms:" in output
    assert "cancel_wait_timed_out: False" in output
    assert "t0_source:" in output
    assert "cancelled_calls:" in output
    latency_match = re.search(r"^kill_latency_ms:\s*(\d+)\s*$", output, re.MULTILINE)
    assert latency_match is not None and int(latency_match.group(1)) < 1500
    cancelled_match = re.search(r"^cancelled_calls:\s*(.+)$", output, re.MULTILINE)
    assert cancelled_match is not None
    elapsed_values = [int(val) for val in re.findall(r":(\d+)ms\b", cancelled_match.group(1))]
    assert elapsed_values and all(val < 2000 for val in elapsed_values)
    assert "exit_code: 130" in output
    assert "processes_alive: none" in output
    assert "partial_files: none" in output
    assert re.search(
        r"^workspace_unchanged: yes \(\d+ files, tree [0-9a-f]{12}\)$",
        output,
        re.MULTILINE,
    )
    assert "killed_latch: present" in output
    assert "verify: VERIFIED chain_head=" in output
    assert "post_reset_restart: ok (exit 0)" in output
    assert "KILLDRILL PASSED" in output


@pytest.mark.slow
def test_killdrill_wedge_option_exercises_forced_exit_131(
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    code = cli_main(["killdrill", "--wedge"])
    output = capsys.readouterr().out

    assert code == 0, output
    assert "=== KILLDRILL COOPERATIVE STAGE ===" in output
    assert "=== KILLDRILL WEDGE STAGE ===" in output
    assert "forced: yes" in output
    assert "exit_code: 131" in output
    assert "verify: VERIFIED (HALTED_FORCED) chain_head=" in output
    assert "forced_exit_record: present" in output
    assert "processes_alive: none" in output
    assert "KILLDRILL PASSED" in output
