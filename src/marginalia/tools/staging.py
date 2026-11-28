"""Create-only atomic staged file publication."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from marginalia.policy.registry import get_tool
from marginalia.policy.types import Proposal


class StageWriteError(RuntimeError):
    """Raised when a staged write fails a path or publication check."""


def _is_junction(path: Path) -> bool:
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or _is_junction(path)


def write_staged(
    staging_run_dir: Path,
    proposal: Proposal,
    payload: bytes,
    *,
    max_bytes: int,
) -> Path:
    """Write a payload beneath its registered kind folder without replacement."""
    if not isinstance(payload, bytes):
        raise StageWriteError("staged payload must be bytes")
    if len(payload) > max_bytes:
        raise StageWriteError("staged payload exceeds its byte cap")
    spec = get_tool(proposal.tool)
    if spec is None or spec.tool_class.value != "stage_write" or spec.subdir is None:
        raise StageWriteError("tool is not a pinned stage-write tool")
    path_param = proposal.params.get("path")
    relative_path = path_param.value if path_param is not None else None
    if not isinstance(relative_path, str):
        raise StageWriteError("staging path is missing")
    if "\\" in relative_path or ":" in relative_path:
        raise StageWriteError("invalid staging path")
    parts = relative_path.split("/")
    if (
        len(parts) < 2
        or parts[0] != spec.subdir
        or any(not part or part in {".", ".."} for part in parts)
        or any(part.endswith((".", " ")) or len(part) > 255 for part in parts)
    ):
        raise StageWriteError("invalid staging path")
    for part in parts:
        device = part.split(".", maxsplit=1)[0].rstrip(" .").upper()
        if device in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?:COM|LPT)[1-9]", device):
            raise StageWriteError("reserved device name")
    filename = parts[-1]
    suffix = "." + filename.rsplit(".", maxsplit=1)[-1].lower() if "." in filename else ""
    if suffix not in spec.extensions:
        raise StageWriteError("staging extension is not allowed")

    supplied_root = Path(staging_run_dir)
    if _is_link_or_junction(supplied_root):
        raise StageWriteError("staging root may not be a symlink or junction")
    root = supplied_root.resolve(strict=True)
    cursor = root
    if _is_link_or_junction(cursor):
        raise StageWriteError("staging root may not be a symlink or junction")
    for part in parts[:-1]:
        cursor = cursor / part
        if _is_link_or_junction(cursor):
            raise StageWriteError("staging path contains a symlink or junction")
        if not cursor.exists():
            cursor.mkdir()
        if not cursor.is_dir() or _is_link_or_junction(cursor):
            raise StageWriteError("staging parent is not a safe directory")
    safe_subdir = (root / spec.subdir).resolve(strict=True)
    resolved_parent = cursor.resolve(strict=True)
    if not resolved_parent.is_relative_to(safe_subdir):
        raise StageWriteError("staging path escapes its tool subdirectory")
    target = cursor / filename
    if os.path.lexists(target):
        raise FileExistsError("staged files are create-only")

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".marginalia-", suffix=".partial", dir=cursor
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            written = stream.write(payload)
            if written != len(payload):
                raise OSError("short staged write")
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            temporary_path.rename(target)
        else:
            os.link(temporary_path, target)
            temporary_path.unlink()
        return target
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


class StageWriter:
    def __init__(self, staging_run_dir: Path, max_bytes: int) -> None:
        self.staging_run_dir = Path(staging_run_dir)
        self.max_bytes = max_bytes

    def __call__(self, proposal: Proposal, payload: bytes | None) -> str:
        if payload is None:
            raise StageWriteError("trusted staged payload is required")
        return str(
            write_staged(
                self.staging_run_dir,
                proposal,
                payload,
                max_bytes=self.max_bytes,
            )
        )
