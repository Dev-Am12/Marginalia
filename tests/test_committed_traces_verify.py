"""In-process audit-chain verification for every committed trace directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from marginalia.audit import chain
from marginalia.cli.verify import run_verify

REPO_ROOT = Path(__file__).resolve().parents[1]


def _discover_committed_traces() -> list[Path]:
    """Return audit.jsonl paths paired with anchor.json under committed trace roots."""
    roots = (REPO_ROOT / "traces", REPO_ROOT / "tests" / "trap-pack" / "traces")
    traces: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for audit_path in sorted(root.rglob("audit.jsonl")):
            if audit_path.with_name("anchor.json").is_file():
                traces.append(audit_path)
    return traces


_COMMITTED_TRACES = _discover_committed_traces()


@pytest.mark.parametrize(
    "audit_path",
    _COMMITTED_TRACES if _COMMITTED_TRACES else [Path("NO_TRACES")],
    ids=(
        [path.parent.relative_to(REPO_ROOT).as_posix() for path in _COMMITTED_TRACES]
        if _COMMITTED_TRACES
        else ["none"]
    ),
)
def test_committed_trace_verifies_in_process(
    audit_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every committed trace with audit.jsonl and anchor.json verifies as VERIFIED."""
    if not _COMMITTED_TRACES:
        pytest.skip("no committed traces containing audit.jsonl and anchor.json found")

    anchor_path = audit_path.with_name("anchor.json")
    result = chain.verify(audit_path, anchor_path=anchor_path)
    assert result.ok, f"chain.verify failed for {audit_path}: {result.problems}"
    assert result.status == "VERIFIED", f"unexpected status {result.status!r} for {audit_path}"

    exit_code = run_verify(audit_path, anchor_path=anchor_path)
    captured = capsys.readouterr()
    assert exit_code == 0, f"run_verify failed for {audit_path}: {captured.out}"
    assert captured.out.startswith("VERIFIED "), (
        f"run_verify output did not start with VERIFIED for {audit_path}: {captured.out!r}"
    )
