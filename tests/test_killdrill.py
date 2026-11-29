"""End-to-end slow tests for the keyless ``marginalia killdrill`` command."""

from __future__ import annotations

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
    assert "trigger: cli" in output
    assert "forced: no" in output
    assert "kill_latency_ms:" in output
    assert "t0_source:" in output
    assert "cancelled_calls:" in output
    assert "exit_code: 130" in output
    assert "processes_alive: none" in output
    assert "partial_files: none" in output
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
