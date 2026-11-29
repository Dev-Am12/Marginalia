"""Command-line entry point for the Marginalia supervisor."""

from __future__ import annotations

import argparse
from pathlib import Path

from marginalia.supervisor.core import SupervisorConfig, reset, run


def main(argv: list[str] | None = None) -> int:
    """Parse supervisor run/reset commands and return the selected exit code."""
    parser = argparse.ArgumentParser(prog="marginalia.supervisor")
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--state-dir", required=True, type=Path)
    run_parser.add_argument("--chain", required=True, type=Path)
    run_parser.add_argument("--anchor", required=True, type=Path)
    run_parser.add_argument("--hard-kill-after-s", type=float, default=3.0)
    run_parser.add_argument("--signal-grace-s", type=float, default=0.3)
    run_parser.add_argument("--wedge-s", type=float, default=10.0)
    run_parser.add_argument("--startup-grace-s", type=float, default=15.0)
    run_parser.add_argument("--deadline-s", type=float)
    run_parser.add_argument("agent_argv", nargs=argparse.REMAINDER)
    reset_parser = commands.add_parser("reset")
    reset_parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "reset":
        return reset(args.state_dir)
    agent_argv = args.agent_argv
    if agent_argv and agent_argv[0] == "--":
        agent_argv = agent_argv[1:]
    if not agent_argv:
        parser.error("run requires -- AGENT_ARGV...")
    if (
        args.hard_kill_after_s < 0
        or args.signal_grace_s < 0
        or args.wedge_s <= 0
        or args.startup_grace_s < 0
        or (args.deadline_s is not None and args.deadline_s <= 0)
    ):
        parser.error("kill and deadline timing values must be positive")
    return run(
        SupervisorConfig(
            state_dir=args.state_dir,
            agent_argv=agent_argv,
            chain_path=args.chain,
            anchor_path=args.anchor,
            hard_kill_after_s=args.hard_kill_after_s,
            signal_grace_s=args.signal_grace_s,
            wedge_s=args.wedge_s,
            deadline_s=args.deadline_s,
            startup_grace_s=args.startup_grace_s,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
