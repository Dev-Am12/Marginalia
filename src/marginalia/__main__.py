"""Command-line entry point for Marginalia."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from marginalia import __version__
from marginalia.gateway.cli_ingest import run_ingest


def _run_ingest(path: str, as_json: bool, mandate_path: Path | None = None) -> int:
    return run_ingest(path, as_json, mandate_path)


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
