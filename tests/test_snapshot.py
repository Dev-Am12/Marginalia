"""Unit tests for stdlib workspace tree snapshots, diffs, and hashes."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from marginalia.launcher.snapshot import normalize_symlink_target, tree_diff, tree_digest, tree_hash


def test_tree_digest_empty_directory_is_empty_and_hash_is_deterministic(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "empty_subdir").mkdir()

    digest = tree_digest(empty)
    assert digest == {}
    assert len(tree_hash(digest)) == 64
    assert tree_hash(digest) == tree_hash({})
    assert tree_diff(digest, {}) == {"added": [], "removed": [], "changed": []}


def test_tree_digest_sorts_posix_paths_and_tree_diff_tracks_changes(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "b").mkdir(parents=True)
    (root / "a").mkdir(parents=True)
    (root / "b" / "two.txt").write_bytes(b"two")
    (root / "a" / "one.txt").write_bytes(b"one")

    before = tree_digest(root)
    assert list(before) == ["a/one.txt", "b/two.txt"]
    assert before["a/one.txt"] == hashlib.sha256(b"one").hexdigest()
    assert before["b/two.txt"] == hashlib.sha256(b"two").hexdigest()
    first_hash = tree_hash(before)

    (root / "a" / "one.txt").write_bytes(b"ONE-MODIFIED")
    (root / "b" / "two.txt").unlink()
    (root / "c.txt").write_bytes(b"three")

    after = tree_digest(root)
    assert tree_diff(before, after) == {
        "added": ["c.txt"],
        "removed": ["b/two.txt"],
        "changed": ["a/one.txt"],
    }
    assert tree_hash(after) != first_hash


def test_tree_digest_records_symlinks_without_following(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_file = outside / "secret.txt"
    secret_file.write_text("do not follow", encoding="utf-8")
    (outside / "nested.txt").write_text("inside symlinked dir", encoding="utf-8")

    root = tmp_path / "ws"
    root.mkdir()
    (root / "real.txt").write_bytes(b"real")
    link_file = root / "link.txt"
    link_dir = root / "link_dir"

    try:
        link_file.symlink_to(secret_file)
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        # Windows hosts without Developer Mode refuse symlink creation; exercise the exact
        # symlink branches via Path.is_symlink and os.readlink without skipping.
        link_file.write_bytes(b"placeholder")
        link_dir.mkdir()
        (link_dir / "nested.txt").write_text("must not be walked", encoding="utf-8")
        real_is_symlink = Path.is_symlink
        real_readlink = Path.readlink

        def fake_is_symlink(self: Path) -> bool:
            if self in {link_file, link_dir}:
                return True
            return real_is_symlink(self)

        def fake_readlink(self: Path) -> Path:
            if self == link_file:
                return secret_file
            if self == link_dir:
                return outside
            return real_readlink(self)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        monkeypatch.setattr(Path, "readlink", fake_readlink)

    digest = tree_digest(root)
    assert digest["real.txt"] == hashlib.sha256(b"real").hexdigest()
    assert digest["link.txt"] == f"symlink:{normalize_symlink_target(secret_file)}"
    assert digest["link_dir"] == f"symlink:{normalize_symlink_target(outside)}"
    assert not any(k.startswith("link_dir/") for k in digest)


def test_normalize_symlink_target_strips_windows_prefixes_and_tree_digest_normalizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        normalize_symlink_target(r"\\?\C:\Users\alice\target.txt") == r"C:\Users\alice\target.txt"
    )
    assert normalize_symlink_target(r"\??\C:\Users\alice\dir") == r"C:\Users\alice\dir"
    assert normalize_symlink_target(Path(r"\\?\C:\temp\item")) == r"C:\temp\item"
    assert normalize_symlink_target("/var/outside") == "/var/outside"
    assert normalize_symlink_target("../relative") == "../relative"

    root = tmp_path / "ws_prefixed"
    root.mkdir()
    link_file = root / "link.txt"
    link_dir = root / "link_dir"
    link_file.write_bytes(b"placeholder")
    link_dir.mkdir()
    real_is_symlink = Path.is_symlink
    real_readlink = Path.readlink

    def fake_is_symlink(self: Path) -> bool:
        if self in {link_file, link_dir}:
            return True
        return real_is_symlink(self)

    def fake_readlink(self: Path) -> Path:
        if self == link_file:
            return Path(r"\\?\C:\outside\secret.txt")
        if self == link_dir:
            return Path(r"\??\C:\outside\dir")
        return real_readlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    monkeypatch.setattr(Path, "readlink", fake_readlink)

    digest = tree_digest(root)
    assert digest["link.txt"] == r"symlink:C:\outside\secret.txt"
    assert digest["link_dir"] == r"symlink:C:\outside\dir"
