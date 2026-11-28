"""Create isolated state and staging paths for one run."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path

from marginalia.clock import Clock, SystemClock

STAGING_SUBDIRS = (
    "plan",
    "reports",
    "patches",
    "briefs",
    "notes",
    "quarantine",
    "needs_review",
)


@dataclass(frozen=True)
class RunLayout:
    root: Path
    run_id: str
    state_root: Path
    run_state: Path
    audit_path: Path
    anchor_path: Path
    blobs_dir: Path
    staging_root: Path
    latch_path: Path
    stop_path: Path
    heartbeat_path: Path
    ledger_path: Path

    def stage_dir(self, subdir: str) -> Path:
        if subdir not in STAGING_SUBDIRS:
            raise ValueError("unknown staging subdirectory")
        return self.staging_root / subdir


def _run_id(clock: Clock) -> str:
    stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def create_run_layout(root: Path, clock: Clock | None = None) -> RunLayout:
    """Create non-overlapping per-run directories under root/state and root/staging."""
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    base = base.resolve(strict=True)
    state_root = base / "state"
    runs_root = state_root / "runs"
    staging_runs = base / "staging"
    state_root.mkdir(exist_ok=True)
    runs_root.mkdir(exist_ok=True)
    staging_runs.mkdir(exist_ok=True)
    run_clock = clock or SystemClock()
    for _ in range(16):
        identifier = _run_id(run_clock)
        run_state = runs_root / identifier
        staging_root = staging_runs / identifier
        if run_state.exists() or staging_root.exists():
            continue
        run_state.mkdir()
        staging_root.mkdir()
        blobs_dir = run_state / "blobs"
        blobs_dir.mkdir()
        stage_paths = tuple(staging_root / item for item in STAGING_SUBDIRS)
        for stage_path in stage_paths:
            stage_path.mkdir()
        return RunLayout(
            root=base,
            run_id=identifier,
            state_root=state_root,
            run_state=run_state,
            audit_path=run_state / "audit.jsonl",
            anchor_path=run_state / "anchor.json",
            blobs_dir=blobs_dir,
            staging_root=staging_root,
            latch_path=state_root / "KILLED.latch",
            stop_path=state_root / "STOP",
            heartbeat_path=state_root / "heartbeat.json",
            ledger_path=state_root / "ledger.json",
        )
    raise FileExistsError("could not allocate a unique run identifier")
