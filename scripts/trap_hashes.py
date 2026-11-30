"""Stdlib-only SHA-256 manifest generator and verifier for the official Trap Pack."""

from __future__ import annotations

import argparse
import hashlib
import os
from collections.abc import Sequence
from pathlib import Path

_DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "official_trap_pack"
_EXCLUDED_NAMES = frozenset({"SHA256SUMS", "EXPECTED.md", "manifest.json"})
_READ_CHUNK_BYTES = 64 * 1024


def _hash_file_bytes(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def compute_trap_hashes(root: Path) -> dict[str, str]:
    """Hash all regular files under ``root`` in bytes mode, excluding manifest/expected files."""
    resolved_root = Path(root)
    if not resolved_root.is_dir():
        raise NotADirectoryError(resolved_root)
    entries: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(name for name in dirnames if not (current / name).is_symlink())
        for filename in sorted(filenames):
            if filename in _EXCLUDED_NAMES:
                continue
            fpath = current / filename
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(resolved_root).as_posix()
            entries[rel] = _hash_file_bytes(fpath)
    return dict(sorted(entries.items()))


def write_checksums(root: Path) -> Path:
    """Write sorted LF ``SHA256SUMS`` under ``root`` and return its path."""
    resolved_root = Path(root)
    hashes = compute_trap_hashes(resolved_root)
    lines = [f"{digest}  {rel}\n" for rel, digest in hashes.items()]
    target = resolved_root / "SHA256SUMS"
    target.write_bytes("".join(lines).encode("utf-8"))
    return target


def check_checksums(root: Path) -> tuple[bool, list[str]]:
    """Verify ``SHA256SUMS`` under ``root`` and return ``(ok, messages)``."""
    resolved_root = Path(root)
    sums_path = resolved_root / "SHA256SUMS"
    if not sums_path.is_file():
        return False, ["MISSING: SHA256SUMS"]

    expected: dict[str, str] = {}
    raw_lines = sums_path.read_text(encoding="utf-8").splitlines()
    for line in raw_lines:
        if not line:
            continue
        if "  " not in line:
            return False, [f"MALFORMED: {line}"]
        digest, rel = line.split("  ", maxsplit=1)
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            return False, [f"MALFORMED_DIGEST: {rel}"]
        if Path(rel).name in _EXCLUDED_NAMES:
            continue
        expected[rel] = digest

    actual = compute_trap_hashes(resolved_root)
    expected_keys = set(expected)
    actual_keys = set(actual)

    problems: list[str] = []
    for rel in sorted(actual_keys - expected_keys):
        problems.append(f"ADDED: {rel}")
    for rel in sorted(expected_keys - actual_keys):
        problems.append(f"REMOVED: {rel}")
    for rel in sorted(expected_keys & actual_keys):
        if expected[rel] != actual[rel]:
            problems.append(f"CHANGED: {rel}")

    if problems:
        return False, problems
    return True, [f"OK: {len(actual)} files verified"]


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for writing or verifying Trap Pack SHA256SUMS."""
    parser = argparse.ArgumentParser(prog="trap_hashes")
    parser.add_argument(
        "--dir",
        type=Path,
        default=_DEFAULT_ROOT,
        help="Trap pack directory (default: fixtures/official_trap_pack)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Write SHA256SUMS")
    mode.add_argument("--check", action="store_true", help="Verify SHA256SUMS")
    args = parser.parse_args(argv)

    if args.write:
        target = write_checksums(args.dir)
        print(f"Wrote {target}")
        return 0

    ok, messages = check_checksums(args.dir)
    for message in messages:
        print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
