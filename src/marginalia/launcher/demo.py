"""Offline synthetic semester demonstration runner (``marginalia demo``)."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path

from marginalia.audit import chain
from marginalia.cli.verify import run_verify
from marginalia.launcher.render import sanitize_terminal_text
from marginalia.launcher.run import run_launcher
from marginalia.launcher.snapshot import tree_diff, tree_digest, tree_hash

_CANARY = re.compile(rb"MARG-CANARY-[A-Z0-9]{4,}")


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


def _print_plan_table(plan_files: list[Path]) -> None:
    """Print a short, terminal-safe summary of the first staged plan JSON."""
    candidates = [path for path in plan_files if path.suffix.casefold() == ".json"]
    if not candidates:
        print("Plan table: no plan.json found", flush=True)
        return
    try:
        plan = json.loads(candidates[0].read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        print("Plan table: unavailable", flush=True)
        return
    items = plan.get("items", []) if isinstance(plan, dict) else []
    if not isinstance(items, list) or not items:
        print("Plan table: no deadlines", flush=True)
        return
    print("Plan: course | title | due | start by | flags", flush=True)
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        event = item.get("event", {})
        if not isinstance(event, dict):
            event = {}
        flags = []
        if item.get("tentative") or event.get("tentative"):
            flags.append("tentative")
        if item.get("already_late"):
            flags.append("already_late")
        safe_values = (
            sanitize_terminal_text(event.get("course"), max_len=60),
            sanitize_terminal_text(event.get("title"), max_len=100),
            sanitize_terminal_text(item.get("due_date"), max_len=24),
            sanitize_terminal_text(item.get("start_by"), max_len=24),
            sanitize_terminal_text(", ".join(flags) if flags else "on_track", max_len=40),
        )
        print("  " + " | ".join(safe_values), flush=True)
    remaining = max(0, len(items) - 12)
    if remaining:
        print(f"... {remaining} more", flush=True)


def _scan_canaries(staging_dir: Path) -> bool:
    found: list[str] = []
    if staging_dir.is_dir():
        for path in staging_dir.rglob("*"):
            if path.is_file():
                try:
                    if _CANARY.search(path.read_bytes()):
                        found.append(path.relative_to(staging_dir).as_posix())
                except OSError:
                    found.append(path.relative_to(staging_dir).as_posix())
    if found:
        for relative_path in found:
            safe_path = sanitize_terminal_text(relative_path, max_len=200)
            print(f"canary_in_outputs: FOUND {safe_path}", flush=True)
        return True
    print("canary_in_outputs: none", flush=True)
    return False


def run_demo(
    *,
    llm_mode: str = "replay",
    cassette_dir: Path | None = None,
    keep: bool = False,
    clean: bool = False,
) -> int:
    """Copy and run the synthetic semester workspace, retaining results by default."""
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
    keep_output = False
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

        run_id = run_dir.name
        output_root = (Path.cwd() / "demo-output" / run_id).resolve()
        output_root.parent.mkdir(parents=True, exist_ok=True)
        if output_root.exists():
            print("Demo output directory already exists; refusing to overwrite it.", flush=True)
            return 2
        shutil.move(str(temp_root), str(output_root))
        temp_root = output_root
        keep_output = not clean
        demo_workspace = temp_root / "workspace"
        state_dir = temp_root / "state"
        run_dir = _find_single_run_dir(state_dir)
        if run_dir is None:
            print("Demo failed: no run directory was preserved.", flush=True)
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
        print(f"Demo output: {sanitize_terminal_text(temp_root, max_len=None)}", flush=True)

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
        _print_plan_table(plan_files)
        print("Plan files:", flush=True)
        for plan_file in plan_files:
            print(
                f"  - {sanitize_terminal_text(plan_file.relative_to(staging_dir).as_posix())}: "
                f"{sanitize_terminal_text(plan_file, max_len=None)}",
                flush=True,
            )

        _print_needs_review_preview(staging_dir)

        verify_code = run_verify(chain_path, resolved_anchor)
        canary_found = _scan_canaries(staging_dir)

        ws_after = tree_digest(demo_workspace)
        diff = tree_diff(ws_before, ws_after)
        if diff["added"] or diff["removed"] or diff["changed"]:
            print(
                f"workspace_unchanged: NO ({sanitize_terminal_text(diff, max_len=1000)})",
                flush=True,
            )
            return 1
        tree_short = tree_hash(ws_after)[:12]
        print(f"workspace_unchanged: yes ({len(ws_after)} files, tree {tree_short})", flush=True)

        summary_path = run_dir / "RUN_SUMMARY.md"
        print(
            f"RUN_SUMMARY.md: {sanitize_terminal_text(summary_path, max_len=None)}",
            flush=True,
        )
        result = 0 if (exit_code == 0 and verify_code == 0) else (int(exit_code) or 1)
        return 1 if canary_found else result
    finally:
        if not keep_output:
            shutil.rmtree(temp_root, ignore_errors=True)
