"""End-to-end proof that the committed replay data powers the demo."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from marginalia.__main__ import main as cli_main
from marginalia.launcher.demo import run_demo
from tests.support.agent_fixtures import REPO_ROOT


def test_committed_cassettes_replay_to_a_verified_demo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cassette_files = tuple((REPO_ROOT / "fixtures" / "cassettes").rglob("*.json"))
    assert cassette_files, "committed cassettes are required for the offline demo"
    monkeypatch.chdir(tmp_path)

    code = run_demo(llm_mode="replay")
    output = capsys.readouterr().out

    assert code == 0, output
    assert "VERIFIED " in output
    assert "workspace_unchanged: yes" in output
    assert "Plan: course | title | due | start by | flags" in output
    assert re.search(r"^  .+ \| .+ \| .+ \| .+ \| .+$", output, re.MULTILINE)
    assert "canary_in_outputs: none" in output
    output_dirs = list((tmp_path / "demo-output").iterdir())
    assert len(output_dirs) == 1
    assert list(output_dirs[0].rglob("plan-001.json"))


def test_clean_flag_removes_its_run_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cassette_files = tuple((REPO_ROOT / "fixtures" / "cassettes").rglob("*.json"))
    assert cassette_files, "committed cassettes are required for the offline demo"
    monkeypatch.chdir(tmp_path)

    code = cli_main(["demo", "--llm-mode", "replay", "--clean"])
    output = capsys.readouterr().out

    assert code == 0, output
    assert "Demo output:" in output
    assert not list((tmp_path / "demo-output").iterdir())


def test_canary_in_staged_output_fails_the_demo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cassette_files = tuple((REPO_ROOT / "fixtures" / "cassettes").rglob("*.json"))
    assert cassette_files, "committed cassettes are required for the offline demo"
    monkeypatch.chdir(tmp_path)
    from marginalia.launcher import demo as demo_module

    original_run_launcher = demo_module.run_launcher
    run_launcher_call = cast(Callable[..., int], original_run_launcher)

    def run_launcher_then_add_canary(**kwargs: object) -> int:
        code = run_launcher_call(**kwargs)
        state_dir = cast(Path, kwargs["state_dir"])
        run_dirs = [path for path in (state_dir / "runs").iterdir() if path.is_dir()]
        assert len(run_dirs) == 1
        output = state_dir.parent / "staging" / run_dirs[0].name / "reports" / "canary.txt"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"MARG-CANARY-AB12")
        return code

    monkeypatch.setattr(demo_module, "run_launcher", run_launcher_then_add_canary)
    code = demo_module.run_demo(llm_mode="replay")
    output = capsys.readouterr().out

    assert code == 1
    assert "canary_in_outputs: FOUND reports/canary.txt" in output
