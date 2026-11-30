"""Stdlib-only workspace tree digest, diff, and hash helpers."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path


def normalize_symlink_target(target: Path | str) -> str:
    """Strip Windows extended-length or NT object namespace prefixes from a link target."""
    text = str(target)
    if text.startswith("\\\\?\\") or text.startswith("\\??\\"):
        return text[4:]
    return text


def _read_link_target(path: Path) -> str:
    try:
        return normalize_symlink_target(path.readlink())
    except OSError:
        return "<unreadable>"


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False


def tree_digest(root: Path) -> dict[str, str]:
    """Return sorted posix relative paths mapped to sha256 hex digests or ``symlink:<target>``."""
    root_path = Path(root)
    if _is_link(root_path):
        raise ValueError("snapshot root cannot be a symlink or junction")
    if not root_path.exists():
        raise FileNotFoundError(root_path)
    if not root_path.is_dir():
        raise NotADirectoryError(root_path)

    entries: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in dirnames:
            dpath = current / dirname
            if _is_link(dpath):
                rel = dpath.relative_to(root_path).as_posix()
                entries[rel] = f"symlink:{_read_link_target(dpath)}"
            else:
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            fpath = current / filename
            rel = fpath.relative_to(root_path).as_posix()
            if _is_link(fpath):
                entries[rel] = f"symlink:{_read_link_target(fpath)}"
            elif fpath.is_file():
                entries[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()

    return dict(sorted(entries.items()))


def tree_diff(before: Mapping[str, str], after: Mapping[str, str]) -> dict[str, list[str]]:
    """Compare two tree digests and return sorted ``added``, ``removed``, and ``changed`` paths."""
    before_keys = set(before)
    after_keys = set(after)
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    changed = sorted(key for key in (before_keys & after_keys) if before[key] != after[key])
    return {"added": added, "removed": removed, "changed": changed}


def tree_hash(digest: Mapping[str, str]) -> str:
    """Return a deterministic SHA-256 hex hash over a tree digest mapping."""
    canonical = json.dumps(
        dict(sorted(digest.items())),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
