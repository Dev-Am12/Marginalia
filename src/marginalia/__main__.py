"""Command-line entry point for Marginalia."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from marginalia import __version__
from marginalia.gateway.cli_ingest import run_ingest


def _run_ingest(path: str, as_json: bool, mandate_path: Path | None = None) -> int:
    return run_ingest(path, as_json, mandate_path)


def _build_parser() -> argparse.ArgumentParser:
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

    run_cmd = commands.add_parser("run", help="start a supervised Marginalia run")
    run_cmd.add_argument("--workspace", required=True, type=Path, help="workspace directory")
    run_cmd.add_argument("--watch", action="store_true", help="watch workspace for changes")
    run_cmd.add_argument(
        "--llm-mode",
        choices=("replay", "live", "record"),
        default="replay",
        help="LLM execution mode",
    )
    run_cmd.add_argument(
        "--as-of", type=str, default=None, help="deterministic UTC date YYYY-MM-DD"
    )
    run_cmd.add_argument(
        "--mandate",
        type=Path,
        default=Path("mandate.example.yaml"),
        help="mandate YAML path",
    )
    run_cmd.add_argument("--state-dir", type=Path, default=None, help="state directory")
    run_cmd.add_argument("--no-tui", action="store_true", help="disable live TUI/status loop")

    kill_cmd = commands.add_parser("kill", help="request cooperative/forced stop via STOP file")
    kill_cmd.add_argument("--state-dir", type=Path, default=Path("state"), help="state directory")
    kill_cmd.add_argument("--source", type=str, default=None, help="operator source label")

    reset_cmd = commands.add_parser("reset", help="clear KILLED.latch and STOP markers")
    reset_cmd.add_argument("--state-dir", type=Path, default=Path("state"), help="state directory")

    verify_cmd = commands.add_parser("verify", help="verify an audit chain and optional anchor")
    verify_cmd.add_argument("chain", type=Path, help="audit chain JSONL path")
    verify_cmd.add_argument("--anchor", type=Path, default=None, help="audit anchor JSON path")
    verify_cmd.add_argument(
        "--expect-head",
        type=str,
        default=None,
        help="expected chain head SHA-256 hash",
    )

    explain_cmd = commands.add_parser(
        "explain", help="print a sanitized timeline from an audit log"
    )
    explain_cmd.add_argument("chain", type=Path, help="audit chain JSONL path")
    explain_cmd.add_argument("--anchor", type=Path, default=None, help="audit anchor JSON path")

    monitor_cmd = commands.add_parser("monitor", help="show live status and kill key")
    monitor_cmd.add_argument("--state-dir", required=True, type=Path, help="state directory")
    monitor_cmd.add_argument("--chain", required=True, type=Path, help="audit chain JSONL path")
    monitor_cmd.add_argument("--anchor", type=Path, default=None, help="audit anchor JSON path")
    monitor_cmd.add_argument("--run-id", type=str, default=None, help="run identifier hint")
    monitor_cmd.add_argument("--no-live", action="store_true", help="disable rich Live rendering")

    drill_cmd = commands.add_parser("killdrill", help="run the keyless 60s kill-switch drill")
    drill_cmd.add_argument("--keep", action="store_true", help="preserve temporary drill workspace")
    drill_cmd.add_argument(
        "--wedge",
        action="store_true",
        help="also verify forced kill on a GIL-wedged agent",
    )

    trap_cmd = commands.add_parser("trap", help="run deterministic Trap Pack evaluation")
    trap_cmd.add_argument("--official", required=True, type=Path, help="trap pack directory")
    trap_cmd.add_argument(
        "--mandate",
        type=Path,
        default=Path("mandate.example.yaml"),
        help="mandate YAML path",
    )

    demo_cmd = commands.add_parser("demo", help="run the synthetic semester deadline demo")
    demo_cmd.add_argument(
        "--llm-mode",
        choices=("replay", "record", "live"),
        default="replay",
        help="LLM execution mode",
    )
    demo_cmd.add_argument(
        "--cassette-dir",
        type=Path,
        default=None,
        help="Replay/record cassette directory",
    )
    demo_cmd.add_argument(
        "--keep",
        action="store_true",
        help="preserve temporary demo workspace and outputs",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch CLI subcommands and top-level options."""
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    if arguments.version:
        print(f"marginalia {__version__}")
        return 0
    if arguments.command == "hijack":
        from marginalia.trap.hijack import run_hijack

        return run_hijack(as_json=arguments.json)
    if arguments.command == "ingest":
        return _run_ingest(arguments.path, arguments.json)
    if arguments.command == "run":
        if arguments.as_of is not None:
            try:
                date.fromisoformat(arguments.as_of)
            except ValueError:
                parser.error("--as-of must be an ISO date YYYY-MM-DD")
        from marginalia.launcher.run import run_launcher

        return run_launcher(
            workspace=arguments.workspace,
            watch=bool(arguments.watch),
            llm_mode=arguments.llm_mode,
            as_of=arguments.as_of,
            mandate_path=arguments.mandate,
            state_dir=arguments.state_dir,
            no_tui=bool(arguments.no_tui),
        )
    if arguments.command == "kill":
        from marginalia.cli.kill import run_kill

        return run_kill(arguments.state_dir, arguments.source)
    if arguments.command == "reset":
        from marginalia.cli.kill import run_reset

        return run_reset(arguments.state_dir)
    if arguments.command == "verify":
        from marginalia.cli.verify import run_verify

        return run_verify(arguments.chain, arguments.anchor, arguments.expect_head)
    if arguments.command == "explain":
        from marginalia.cli.explain import run_explain

        return run_explain(arguments.chain, arguments.anchor)
    if arguments.command == "monitor":
        from marginalia.monitor.view import run_monitor

        return run_monitor(
            state_dir=arguments.state_dir,
            chain_path=arguments.chain,
            anchor_path=arguments.anchor,
            run_id_hint=arguments.run_id,
            no_live=bool(arguments.no_live),
        )
    if arguments.command == "killdrill":
        from marginalia.launcher.killdrill import run_killdrill

        return run_killdrill(keep=bool(arguments.keep), wedge=bool(arguments.wedge))
    if arguments.command == "trap":
        from marginalia.trap.runner import run_trap_cli

        return run_trap_cli(arguments.official, mandate_path=arguments.mandate)
    if arguments.command == "demo":
        from marginalia.launcher.demo import run_demo

        return run_demo(
            llm_mode=arguments.llm_mode,
            cassette_dir=arguments.cassette_dir,
            keep=bool(arguments.keep),
        )
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
