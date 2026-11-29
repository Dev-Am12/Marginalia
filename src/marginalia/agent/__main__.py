"""CLI entry point for ``python -m marginalia.agent``."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from .runtime import AgentConfig, run_agent


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the unattended agent."""
    parser = argparse.ArgumentParser(prog="python -m marginalia.agent")
    parser.add_argument("--workspace", required=True, type=Path, help="Workspace directory")
    parser.add_argument("--state-dir", type=Path, default=None, help="State directory")
    parser.add_argument("--staging-dir", type=Path, default=None, help="Run staging directory")
    parser.add_argument("--run-id", type=str, default=None, help="Explicit run identifier")
    parser.add_argument("--chain", type=Path, default=None, help="Audit chain JSONL path")
    parser.add_argument("--anchor", type=Path, default=None, help="Audit anchor JSON path")
    parser.add_argument(
        "--mandate",
        type=Path,
        default=Path("mandate.example.yaml"),
        help="Mandate YAML path",
    )
    parser.add_argument(
        "--llm-mode",
        choices=("replay", "live", "record"),
        default="replay",
        help="LLM execution mode",
    )
    parser.add_argument(
        "--cassette-dir",
        type=Path,
        default=Path("fixtures/cassettes"),
        help="Cassette storage directory",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Deterministic UTC date YYYY-MM-DD",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--once", action="store_true", help="Run once and exit (default)")
    mode_group.add_argument("--watch", action="store_true", help="Watch workspace for changes")
    parser.add_argument("--poll-s", type=float, default=2.0, help="Watch poll interval in seconds")
    parser.add_argument(
        "--max-runtime-s",
        type=float,
        default=None,
        help="Optional clean exit runtime limit in seconds",
    )
    parser.add_argument("--quiet", action="store_true", help="Reduce non-essential output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments and execute the unattended agent."""
    parser = build_parser()
    args = parser.parse_args(argv)
    as_of_date = date.fromisoformat(args.as_of) if args.as_of is not None else None
    config = AgentConfig(
        workspace=args.workspace,
        state_dir=args.state_dir,
        staging_dir=args.staging_dir,
        run_id=args.run_id,
        chain_path=args.chain,
        anchor_path=args.anchor,
        mandate_path=args.mandate,
        llm_mode=args.llm_mode,
        cassette_dir=args.cassette_dir,
        as_of=as_of_date,
        watch=bool(args.watch),
        poll_s=args.poll_s,
        max_runtime_s=args.max_runtime_s,
        quiet=bool(args.quiet),
    )
    return run_agent(config)


if __name__ == "__main__":
    raise SystemExit(main())
