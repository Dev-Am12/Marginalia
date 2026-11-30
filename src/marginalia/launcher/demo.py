"""Offline synthetic semester demonstration runner (``marginalia demo``)."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from marginalia.audit import chain
from marginalia.cli.verify import run_verify
from marginalia.launcher.render import sanitize_terminal_text
from marginalia.launcher.run import run_launcher
from marginalia.launcher.snapshot import tree_diff, tree_digest, tree_hash


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _resolve_cassette_dir(cassette_dir: Path | None, repo_root: Path) -> Path:
    if cassette_dir is None:
        return (repo_root / "fixtures" / "cassettes").resolve()
    candidate = Path(cassette_dir)
    if candidate.is_absolute():
        return candidate.resolve()
    if candidate.exists():
        return candidate.resolve()
    repo_relative = repo_root / candidate
    if repo_relative.exists():
        return repo_relative.resolve()
    return candidate.resolve()


def _find_single_run_dir(state_dir: Path) -> Path | None:
    runs_dir = state_dir / "runs"
    if not runs_dir.is_dir():
        return None
    dirs = sorted(path for path in runs_dir.iterdir() if path.is_dir())
    return dirs[-1] if dirs else None


def _has_cassette_miss(records: tuple[chain.Record, ...]) -> bool:
    for record in records:
        if record.kind != "NOTE":
            continue
        if record.data.get("kind") != "READER_DEFER":
            continue
        reason = record.data.get("reason")
        if isinstance(reason, str) and "CassetteMiss" in reason:
            return True
    return False


def _print_needs_review_preview(staging_dir: Path, *, max_lines: int = 30) -> None:
    review_dir = staging_dir / "needs_review"
    if not review_dir.is_dir():
        return
    candidates = sorted(
        path
        for path in review_dir.iterdir()
        if path.is_file() and path.suffix == ".md" and not path.name.endswith(".partial")
    )
    if not candidates:
        return
    print("Needs review (preview):", flush=True)
    raw_lines = candidates[0].read_text(encoding="utf-8", errors="replace").splitlines()
    for line in raw_lines[:max_lines]:
        print(sanitize_terminal_text(line, max_len=180), flush=True)


def run_demo(
    *,
    llm_mode: str = "replay",
    cassette_dir: Path | None = None,
    keep: bool = False,
) -> int:
    """Copy the synthetic semester workspace to a temp root and run the supervised agent."""
    repo_root = _repo_root()
    source_workspace = repo_root / "fixtures" / "semester" / "workspace"
    mandate_path = repo_root / "mandate.example.yaml"
    if not source_workspace.is_dir():
        print(f"Missing synthetic semester workspace: {source_workspace}", flush=True)
        return 2

    resolved_cassettes = _resolve_cassette_dir(cassette_dir, repo_root)
    if llm_mode == "replay" and (
        not resolved_cassettes.is_dir() or not any(resolved_cassettes.rglob("*.json"))
    ):
        print("no cassette recorded; run: marginalia demo --llm-mode record", flush=True)
        return 2

    temp_root = Path(tempfile.mkdtemp(prefix="marginalia-demo-")).resolve()
    try:
        demo_workspace = temp_root / "workspace"
        shutil.copytree(source_workspace, demo_workspace, symlinks=False)
        ws_before = tree_digest(demo_workspace)
        state_dir = temp_root / "state"

        exit_code = run_launcher(
            workspace=demo_workspace,
            watch=False,
            llm_mode=llm_mode,
            as_of="2026-10-01",
            mandate_path=mandate_path,
            state_dir=state_dir,
            cassette_dir=resolved_cassettes,
            no_tui=True,
        )

        run_dir = _find_single_run_dir(state_dir)
        if run_dir is None:
            print("Demo failed: no run directory was created.", flush=True)
            return int(exit_code) or 1

        chain_path = run_dir / "audit.jsonl"
        anchor_path = run_dir / "anchor.json"
        resolved_anchor = anchor_path if anchor_path.exists() else None
        verified = chain.verify(chain_path, anchor_path=resolved_anchor)

        if llm_mode == "replay" and _has_cassette_miss(verified.records):
            print("no cassette recorded; run: marginalia demo --llm-mode record", flush=True)
            return 2

        run_id = run_dir.name
        mandate_hash = next(
            (
                str(record.data.get("mandate_hash", ""))
                for record in verified.records
                if record.kind == "RUN_START"
            ),
            "",
        )
        banner = (
            f"MODE={sanitize_terminal_text(llm_mode)} "
            f"run_id={sanitize_terminal_text(run_id)} "
            f"mandate_hash={sanitize_terminal_text(mandate_hash[:12])}"
        )
        if llm_mode == "replay":
            banner = f"{banner} REPLAY: recorded responses, no live model"
        print(banner, flush=True)

        staging_dir = temp_root / "staging" / run_id
        plan_dir = staging_dir / "plan"
        plan_files = (
            sorted(
                path
                for path in plan_dir.iterdir()
                if path.is_file() and not path.name.endswith(".partial")
            )
            if plan_dir.is_dir()
            else []
        )
        print("Plan files:", flush=True)
        for plan_file in plan_files:
            print(
                f"  - {sanitize_terminal_text(plan_file.relative_to(staging_dir).as_posix())}: "
                f"{plan_file}",
                flush=True,
            )

        _print_needs_review_preview(staging_dir)

        verify_code = run_verify(chain_path, resolved_anchor)

        ws_after = tree_digest(demo_workspace)
        diff = tree_diff(ws_before, ws_after)
        if diff["added"] or diff["removed"] or diff["changed"]:
            print(f"workspace_unchanged: NO ({diff})", flush=True)
            return 1
        tree_short = tree_hash(ws_after)[:12]
        print(f"workspace_unchanged: yes ({len(ws_after)} files, tree {tree_short})", flush=True)

        summary_path = run_dir / "RUN_SUMMARY.md"
        print(f"RUN_SUMMARY.md: {summary_path}", flush=True)
        if keep:
            print(f"Demo artifacts kept at: {temp_root}", flush=True)

        return 0 if (exit_code == 0 and verify_code == 0) else (int(exit_code) or 1)
    finally:
        if not keep:
            shutil.rmtree(temp_root, ignore_errors=True)
