"""Command-line entry point for Marginalia."""

import argparse
from collections.abc import Sequence

from marginalia import __version__


def main(argv: Sequence[str] | None = None) -> int:
    """Handle the supported command-line option."""
    parser = argparse.ArgumentParser(prog="marginalia")
    parser.add_argument("--version", action="store_true", help="show the installed version")
    arguments = parser.parse_args(argv)
    if arguments.version:
        print(f"marginalia {__version__}")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
