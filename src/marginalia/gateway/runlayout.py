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


def _validate_run_id(run_id: str) -> str:
    if (
        not run_id
        or run_id in {".", ".."}
        or "/" in run_id
        or "\\" in run_id
        or ":" in run_id
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in run_id)
    ):
        raise ValueError("invalid run_id")
    return run_id


def _build_layout(
    *,
    base: Path,
    identifier: str,
    state_root: Path,
    run_state: Path,
    staging_root: Path,
) -> RunLayout:
    blobs_dir = run_state / "blobs"
    blobs_dir.mkdir(exist_ok=True)
    for stage_path in (staging_root / item for item in STAGING_SUBDIRS):
        stage_path.mkdir(exist_ok=True)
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


def create_run_layout(
    root: Path,
    clock: Clock | None = None,
    *,
    run_id: str | None = None,
    state_root: Path | None = None,
) -> RunLayout:
    """Create non-overlapping per-run directories under root/state and root/staging."""
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    base = base.resolve(strict=True)
    if state_root is not None:
        resolved_state_root = Path(state_root)
        resolved_state_root.mkdir(parents=True, exist_ok=True)
        resolved_state_root = resolved_state_root.resolve(strict=True)
    else:
        resolved_state_root = base / "state"
        resolved_state_root.mkdir(exist_ok=True)
    runs_root = resolved_state_root / "runs"
    staging_runs = base / "staging"
    runs_root.mkdir(exist_ok=True)
    staging_runs.mkdir(exist_ok=True)

    if run_id is not None:
        identifier = _validate_run_id(run_id)
        run_state = runs_root / identifier
        staging_root = staging_runs / identifier
        run_state.mkdir(exist_ok=True)
        staging_root.mkdir(exist_ok=True)
        return _build_layout(
            base=base,
            identifier=identifier,
            state_root=resolved_state_root,
            run_state=run_state,
            staging_root=staging_root,
        )

    run_clock = clock or SystemClock()
    for _ in range(16):
        identifier = _run_id(run_clock)
        run_state = runs_root / identifier
        staging_root = staging_runs / identifier
        if run_state.exists() or staging_root.exists():
            continue
        run_state.mkdir()
        staging_root.mkdir()
        return _build_layout(
            base=base,
            identifier=identifier,
            state_root=resolved_state_root,
            run_state=run_state,
            staging_root=staging_root,
        )
    raise FileExistsError("could not allocate a unique run identifier")
