"""Post-run Markdown summary writer under state/runs/<run_id>/RUN_SUMMARY.md."""

from __future__ import annotations

import os
from pathlib import Path

from marginalia.audit import chain
from marginalia.launcher.render import sanitize_terminal_text


def _list_staged_files(staging_dir: Path) -> list[str]:
    root = Path(staging_dir)
    if not root.is_dir() or root.is_symlink():
        return []
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(name for name in dirnames if not (current / name).is_symlink())
        for filename in sorted(filenames):
            if filename.endswith(".partial"):
                continue
            fpath = current / filename
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(root).as_posix()
            files.append(sanitize_terminal_text(rel, max_len=240))
    return sorted(files)


def _parse_explain_summary(records: tuple[chain.Record, ...]) -> dict[str, str]:
    from marginalia.cli.explain import _summary_lines

    parsed: dict[str, str] = {}
    for line in _summary_lines(records):
        stripped = line.strip()
        if stripped == "Summary:" or ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        parsed[key.strip()] = sanitize_terminal_text(value.strip(), max_len=120)
    return parsed


def build_run_summary_markdown(
    *,
    run_id: str,
    chain_path: Path,
    anchor_path: Path,
    staging_dir: Path,
    exit_code: int,
) -> str:
    """Build sanitized Markdown summary from verified audit records and staged file names."""
    safe_fallback_run_id = sanitize_terminal_text(run_id, max_len=120)
    resolved_chain = Path(chain_path)
    resolved_anchor: Path | None = Path(anchor_path) if Path(anchor_path).exists() else None

    if not resolved_chain.exists():
        chain_status = "FAILED: CHAIN_MISSING"
        chain_head = chain.GENESIS_HASH
        records: tuple[chain.Record, ...] = ()
    else:
        verified = chain.verify(resolved_chain, anchor_path=resolved_anchor)
        chain_head = sanitize_terminal_text(verified.head, max_len=120)
        records = verified.records
        if verified.ok:
            chain_status = sanitize_terminal_text(verified.status, max_len=120)
        else:
            problems = ", ".join(
                f"{problem.code}@{problem.seq}" if problem.seq is not None else problem.code
                for problem in verified.problems
            )
            chain_status = sanitize_terminal_text(f"FAILED: {problems}", max_len=240)

    metrics = _parse_explain_summary(records)
    summary_run_id = metrics.get("run_id", "unknown")
    effective_run_id = safe_fallback_run_id if summary_run_id == "unknown" else summary_run_id
    llm_mode = metrics.get("llm_mode", "unknown")
    ended = metrics.get("ended", "incomplete")

    intent_count = metrics.get("INTENT", "0")
    outcome_count = metrics.get("OUTCOME", "0")
    deny_count = metrics.get("DENY", "0")
    defer_count = metrics.get("DEFER", "0")
    cancelled_count = metrics.get("CANCELLED", "0")

    kill_trigger = metrics.get("kill_trigger", "none")
    kill_latency_ms = metrics.get("kill_latency_ms", "none")
    t0_source = metrics.get("t0_source", "none")

    lines = [
        f"# Run Summary: {effective_run_id}",
        "",
        f"- run_id: `{effective_run_id}`",
        f"- llm_mode: `{llm_mode}`",
        f"- ended: `{ended}`",
        f"- exit_code: `{int(exit_code)}`",
        f"- chain_status: `{chain_status}`",
        f"- chain_head: `{chain_head}`",
        "",
        "## Counts",
        "",
        f"- INTENT: {intent_count}",
        f"- OUTCOME: {outcome_count}",
        f"- DENY: {deny_count}",
        f"- DEFER: {defer_count}",
        f"- CANCELLED: {cancelled_count}",
    ]

    if (
        kill_trigger != "none"
        or kill_latency_ms != "none"
        or "HALTED" in ended
        or "FORCED" in ended
    ):
        lines.extend(
            [
                "",
                "## Kill Details",
                "",
                f"- kill_trigger: `{kill_trigger}`",
                f"- kill_latency_ms: `{kill_latency_ms}`",
                f"- t0_source: `{t0_source}`",
            ]
        )

    staged_files = _list_staged_files(staging_dir)
    lines.extend(["", "## Staged Files", ""])
    if staged_files:
        for rel_path in staged_files:
            lines.append(f"- `{rel_path}`")
    else:
        lines.append("- none")
    lines.append("")
    return "\n".join(lines)


def write_run_summary(
    *,
    run_id: str,
    run_state_dir: Path,
    chain_path: Path,
    anchor_path: Path,
    staging_dir: Path,
    exit_code: int,
) -> Path:
    """Write ``state/runs/<run_id>/RUN_SUMMARY.md`` (never inside staging)."""
    state_dir = Path(run_state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    summary_path = state_dir / "RUN_SUMMARY.md"
    content = build_run_summary_markdown(
        run_id=run_id,
        chain_path=chain_path,
        anchor_path=anchor_path,
        staging_dir=staging_dir,
        exit_code=exit_code,
    )
    summary_path.write_text(content, encoding="utf-8", newline="\n")
    return summary_path
