"""Tests for the launcher's allowlisted dotenv loader and startup checks."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from marginalia.__main__ import main as cli_main
from marginalia.launcher.envfile import load_env_file


def test_envfile_allowlist_precedence_quotes_bom_and_comments(tmp_path: Path) -> None:
    env_path = tmp_path / "sample.env"
    env_path.write_text(
        "\ufeff# ignored\n"
        "GROQ_API_KEY='file-value'\n"
        "LLM_API_KEY=double-value # trailing comment\n"
        "GEMINI_API_KEY='single-quoted-value'\n"
        "export CONTACT_EMAIL=person@example.invalid # comment\n"
        "MARGINALIA_MODEL=chosen-model\n"
        'LLM_MODEL="double-quoted-model"\n'
        "PATH=wrong-path\nPYTHONPATH=wrong-python-path\n"
        "GEMINI_API_KEY=\n"
        "not an assignment\n",
        encoding="utf-8",
    )
    environment = {"GROQ_API_KEY": "environment-value"}

    loaded = load_env_file(env_path, environment)

    assert loaded == (
        "LLM_API_KEY",
        "GEMINI_API_KEY",
        "CONTACT_EMAIL",
        "MARGINALIA_MODEL",
        "LLM_MODEL",
    )
    assert environment == {
        "GROQ_API_KEY": "environment-value",
        "LLM_API_KEY": "double-value",
        "GEMINI_API_KEY": "single-quoted-value",
        "CONTACT_EMAIL": "person@example.invalid",
        "MARGINALIA_MODEL": "chosen-model",
        "LLM_MODEL": "double-quoted-model",
    }


def test_envfile_unreadable_file_and_malformed_quotes_are_ignored(tmp_path: Path) -> None:
    env_path = tmp_path / "bad.env"
    env_path.write_text(
        "GROQ_" + "API_KEY" + '="unterminated\nLLM_API_KEY="value" trailing\n',
        encoding="utf-8",
    )
    assert load_env_file(env_path, {}) == ()
    assert load_env_file(tmp_path / "missing.env", {}) == ()


@pytest.mark.parametrize("command", ["run", "demo"])
@pytest.mark.parametrize("mode", ["live", "record"])
def test_live_and_record_without_key_fail_before_launch(
    command: str,
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    if command == "run":
        argv = [
            "run",
            "--workspace",
            str(tmp_path / "workspace"),
            "--state-dir",
            str(tmp_path / "state"),
            "--llm-mode",
            mode,
        ]
    else:
        argv = ["demo", "--llm-mode", mode]

    code = cli_main(argv)
    captured = capsys.readouterr()

    assert code == 2
    assert "no API key: set GROQ_API_KEY in the environment or in ./.env " in captured.out
    assert "Traceback" not in captured.out + captured.err
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "demo-output").exists()


def test_workspace_env_file_is_not_loaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("GROQ_API_KEY=workspace-only\n", encoding="utf-8")

    code = cli_main(
        ["run", "--workspace", str(workspace), "--llm-mode", "live", "--state-dir", "state"]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "no API key:" in captured.out
    assert "env: loaded" not in captured.out
    assert "workspace-only" not in captured.out + captured.err
    assert not (tmp_path / "state").exists()


def test_llm_api_key_alias_reaches_the_existing_groq_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from marginalia.launcher import run as run_module

    fake_key = "fake-key-" + "K" * 24
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("LLM_API_KEY", fake_key)
    observed: list[str | None] = []

    def fake_run_launcher(**_kwargs: object) -> int:
        observed.append(os.environ.get("GROQ_API_KEY"))
        return 0

    monkeypatch.setattr(run_module, "run_launcher", fake_run_launcher)
    code = cli_main(["run", "--workspace", str(tmp_path / "workspace"), "--llm-mode", "live"])
    captured = capsys.readouterr()

    assert code == 0
    assert observed == [fake_key]
    assert fake_key not in captured.out + captured.err


def test_fake_key_never_appears_in_replay_output_summary_or_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    fake_value = "fake-value-" + "M" * 24
    env_path = tmp_path / "private.env"
    env_path.write_text(f'GROQ_API_KEY="{fake_value}"\n', encoding="utf-8")

    code = cli_main(
        [
            "demo",
            "--llm-mode",
            "replay",
            "--env-file",
            str(env_path),
        ]
    )
    captured = capsys.readouterr()

    assert code == 0, captured.out + captured.err
    assert "env: loaded GROQ_API_KEY" in captured.out
    assert fake_value not in captured.out + captured.err
    output_dirs = list((tmp_path / "demo-output").iterdir())
    assert len(output_dirs) == 1
    artifacts = output_dirs[0]
    summary_files = list(artifacts.rglob("RUN_SUMMARY.md"))
    audit_files = list(artifacts.rglob("audit.jsonl"))
    assert len(summary_files) == 1
    assert len(audit_files) == 1
    assert fake_value not in summary_files[0].read_text(encoding="utf-8")
    assert fake_value not in audit_files[0].read_text(encoding="utf-8")
