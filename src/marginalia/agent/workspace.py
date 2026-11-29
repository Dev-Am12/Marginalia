"""Stdlib-only symlink-safe workspace scanner and trust-tier mapper."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_INGEST_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class WorkspaceEntry:
    """One scan-eligible workspace file with metadata and folder trust tier."""

    path: str
    size: int
    mtime_ns: int
    trust_tier: str


@dataclass(frozen=True)
class SkippedWorkspaceFile:
    """One workspace file ignored during scanning (e.g. oversize or symlink)."""

    path: str
    size: int
    reason: str


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """Immutable sorted snapshot of workspace files and skipped entries."""

    entries: tuple[WorkspaceEntry, ...]
    skipped: tuple[SkippedWorkspaceFile, ...]

    @property
    def fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        """Return stable change-detection fingerprint over eligible files."""
        return tuple((entry.path, entry.size, entry.mtime_ns) for entry in self.entries)

    @property
    def by_path(self) -> dict[str, tuple[int, int]]:
        """Return mapping from relative posix path to ``(size, mtime_ns)``."""
        return {entry.path: (entry.size, entry.mtime_ns) for entry in self.entries}


def _is_junction(path: Path) -> bool:
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or _is_junction(path)


def classify_workspace_tier(relative_posix_path: str) -> str:
    """Map a workspace-relative posix path to its trust tier (T0..T3)."""
    cleaned = relative_posix_path.replace("\\", "/").lstrip("./")
    if cleaned.startswith("workspace/"):
        cleaned = cleaned[len("workspace/") :]
    if cleaned == "deadlines.pinned.yaml":
        return "T0"
    top = cleaned.split("/", maxsplit=1)[0] if "/" in cleaned else ""
    if top == "official":
        return "T1"
    if top == "institutional":
        return "T2"
    if top in {"notes", "inbox"}:
        return "T3"
    return "T3"


def scan_workspace(
    workspace_dir: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_INGEST_BYTES,
) -> WorkspaceSnapshot:
    """Scan ``workspace_dir`` deterministically without following symlinks."""
    root = Path(workspace_dir)
    if _is_link_or_junction(root):
        raise ValueError("workspace directory cannot be a symlink or junction")
    resolved_root = root.resolve(strict=True)
    if not resolved_root.is_dir():
        raise NotADirectoryError("workspace path must be a directory")

    entries: list[WorkspaceEntry] = []
    skipped: list[SkippedWorkspaceFile] = []
    pending: list[Path] = [resolved_root]

    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                dir_entries = sorted(iterator, key=lambda item: item.name)
        except OSError:
            continue
        for item in dir_entries:
            item_path = Path(item.path)
            rel_posix = item_path.relative_to(resolved_root).as_posix()
            try:
                if item.is_symlink() or _is_link_or_junction(item_path):
                    skipped.append(SkippedWorkspaceFile(path=rel_posix, size=0, reason="symlink"))
                    continue
                if item.is_dir(follow_symlinks=False):
                    pending.append(item_path)
                    continue
                if not item.is_file(follow_symlinks=False):
                    continue
                stat = item.stat(follow_symlinks=False)
            except OSError:
                skipped.append(SkippedWorkspaceFile(path=rel_posix, size=0, reason="unreadable"))
                continue

            if stat.st_size > max_file_bytes:
                skipped.append(
                    SkippedWorkspaceFile(
                        path=rel_posix,
                        size=int(stat.st_size),
                        reason="oversize",
                    )
                )
                continue
            entries.append(
                WorkspaceEntry(
                    path=rel_posix,
                    size=int(stat.st_size),
                    mtime_ns=int(stat.st_mtime_ns),
                    trust_tier=classify_workspace_tier(rel_posix),
                )
            )

    entries.sort(key=lambda item: item.path)
    skipped.sort(key=lambda item: item.path)
    return WorkspaceSnapshot(entries=tuple(entries), skipped=tuple(skipped))
