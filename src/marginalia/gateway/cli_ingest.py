"""Gateway-backed implementation of the local ingest command."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from marginalia.audit.log import AuditLog, EventKind
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway
from marginalia.gateway.mandate_io import load_mandate
from marginalia.gateway.runlayout import create_run_layout
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.models import IngestResult
from marginalia.policy.contract import derive_contract
from marginalia.policy.types import Labeled, Origin, Proposal
from marginalia.tools.ingest_tool import IngestTool


def _default_mandate_path() -> Path:
    return Path(__file__).resolve().parents[3] / "mandate.example.yaml"


def run_ingest(path: str, as_json: bool, mandate_path: Path | None = None) -> int:
    """Run one workspace file through the Gateway using a temporary run layout."""
    selected_mandate_path = mandate_path or _default_mandate_path()
    mandate, mandate_digest = load_mandate(selected_mandate_path)
    workspace_root = selected_mandate_path.parent / mandate.paths.workspace
    with TemporaryDirectory(prefix="marginalia-ingest-cli-") as temporary_root:
        layout = create_run_layout(Path(temporary_root))
        audit = AuditLog(layout.audit_path, layout.anchor_path)
        audit.append(
            EventKind.RUN_START,
            {"run_id": layout.run_id, "mandate_hash": mandate_digest},
        )
        kill_switch = KillSwitch(audit, staging_dir=layout.staging_root)
        ingest_tool = IngestTool(workspace_root, BlobStore(layout.blobs_dir), audit, kill_switch)
        contract = derive_contract(
            mandate,
            "cli_ingest",
            {"ingest-cli": {"kind": "workspace_file", "phases": {"default": ["ingest_file"]}}},
        )
        gateway = Gateway(
            mandate,
            contract,
            audit,
            kill_switch,
            BudgetTracker(mandate),
            {"ingest_file": ingest_tool},
        )
        proposal = Proposal(
            call_id="cli-ingest",
            item_id="ingest-cli",
            phase="default",
            tool="ingest_file",
            params={"path": Labeled(value=path, origin=Origin.O0, source_id="cli-operator")},
        )
        tool_result = asyncio.run(gateway.execute(proposal))
        audit.append(EventKind.RUN_END, {"status": tool_result.status})
        if isinstance(tool_result.value, IngestResult):
            print(tool_result.value.model_dump_json() if as_json else tool_result.value.text.value)
            return 0 if tool_result.action.value == "ALLOW" else 1
        if as_json:
            print(
                json.dumps(
                    {
                        "action": tool_result.action.value,
                        "status": tool_result.status,
                        "rule_ids": list(tool_result.rule_ids),
                    }
                )
            )
        else:
            print(f"Ingest was denied: {tool_result.status}")
        return 1
