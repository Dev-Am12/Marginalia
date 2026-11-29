"""CLI entry point for ``python -m marginalia.monitor``."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from .view import run_monitor


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for the read-only live terminal monitor."""
    parser = argparse.ArgumentParser(prog="python -m marginalia.monitor")
    parser.add_argument("--state-dir", required=True, type=Path, help="State directory")
    parser.add_argument("--chain", required=True, type=Path, help="Audit chain JSONL path")
    parser.add_argument("--anchor", type=Path, default=None, help="Audit anchor JSON path")
    parser.add_argument("--run-id", type=str, default=None, help="Run identifier hint")
    parser.add_argument("--no-live", action="store_true", help="Disable rich Live rendering")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Marginalia terminal monitor."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_monitor(
        state_dir=args.state_dir,
        chain_path=args.chain,
        anchor_path=args.anchor,
        run_id_hint=args.run_id,
        no_live=bool(args.no_live),
    )


if __name__ == "__main__":
    raise SystemExit(main())
