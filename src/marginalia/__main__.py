"""Command-line entry point for Marginalia."""

import argparse
import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from marginalia import __version__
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
    return Path(__file__).resolve().parents[2] / "mandate.example.yaml"


def _run_ingest(path: str, as_json: bool, mandate_path: Path | None = None) -> int:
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
        blob_store = BlobStore(layout.blobs_dir)
        ingest_tool = IngestTool(workspace_root, blob_store, audit, kill_switch)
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
            if as_json:
                print(tool_result.value.model_dump_json())
            else:
                print(tool_result.value.text.value)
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


def main(argv: Sequence[str] | None = None) -> int:
    """Handle the version and local hijack commands."""
    parser = argparse.ArgumentParser(prog="marginalia")
    parser.add_argument("--version", action="store_true", help="show the installed version")
    commands = parser.add_subparsers(dest="command")
    hijack = commands.add_parser("hijack", help="run local policy attack demonstrations")
    hijack_commands = hijack.add_subparsers(dest="hijack_command", required=True)
    attack = hijack_commands.add_parser("attack", help="submit built-in hostile proposals")
    attack.add_argument("--all", action="store_true", required=True, dest="all_attacks")
    attack.add_argument("--json", action="store_true", help="emit JSON rows")
    ingest = commands.add_parser("ingest", help="sanitize one workspace document")
    ingest.add_argument("path", help="relative path beneath the configured workspace")
    ingest.add_argument("--json", action="store_true", help="emit a JSON ingest result")
    arguments = parser.parse_args(argv)
    if arguments.version:
        print(f"marginalia {__version__}")
        return 0
    if arguments.command == "hijack":
        from marginalia.trap.hijack import run_hijack

        return run_hijack(as_json=arguments.json)
    if arguments.command == "ingest":
        return _run_ingest(arguments.path, arguments.json)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
