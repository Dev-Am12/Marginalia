"""CLI subcommand handlers for Marginalia."""

from .explain import run_explain
from .kill import run_kill, run_reset
from .verify import run_verify

__all__ = ["run_explain", "run_kill", "run_reset", "run_verify"]
