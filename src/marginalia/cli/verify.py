"""Audit chain verification CLI command."""

from __future__ import annotations

from pathlib import Path

from marginalia.audit import chain


def _format_problems(problems: tuple[chain.VerifyProblem, ...]) -> str:
    return ", ".join(
        f"{problem.code}@{problem.seq}" if problem.seq is not None else problem.code
        for problem in problems
    )


def run_verify(
    chain_path: Path,
    anchor_path: Path | None = None,
    expect_head: str | None = None,
) -> int:
    """Verify an audit chain against its anchor and optional expected head hash."""
    resolved_chain = Path(chain_path)
    if not resolved_chain.exists():
        print(f"FAILED: CHAIN_MISSING records=0 head={chain.GENESIS_HASH}")
        return 1

    if anchor_path is not None:
        resolved_anchor: Path | None = Path(anchor_path)
    else:
        beside_anchor = resolved_chain.with_name("anchor.json")
        resolved_anchor = beside_anchor if beside_anchor.exists() else None

    result = chain.verify(
        resolved_chain,
        anchor_path=resolved_anchor,
        expect_head=expect_head,
    )
    if result.ok:
        print(f"{result.status} records={len(result.records)} head={result.head}")
        return 0

    problems_text = _format_problems(result.problems)
    print(f"FAILED: {problems_text} records={len(result.records)} head={result.head}")
    return 1
