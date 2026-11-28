"""Gateway-routed CLI integration for the ingest tool."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from marginalia.__main__ import _run_ingest
from marginalia.policy.mandate import Mandate


def test_ingest_cli_routes_through_gateway_and_emits_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sample.txt").write_text("clean synthetic text", encoding="utf-8")
    raw = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "mandate.example.yaml").read_text(encoding="utf-8")
    )
    raw["paths"] = {"workspace": str(workspace), "staging": "unused", "state": "unused"}
    mandate_path = tmp_path / "mandate.yaml"
    mandate_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    Mandate.model_validate(raw)

    assert _run_ingest("sample.txt", True, mandate_path) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["text"]["value"] == "clean synthetic text"
    assert result["text"]["origin"] == "O4"
