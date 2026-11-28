"""Create-only staged write and filesystem boundary tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from marginalia.gateway.runlayout import create_run_layout
from marginalia.policy.types import Labeled, Origin, Proposal
from marginalia.tools import staging as staging_module
from marginalia.tools.staging import StageWriteError, write_staged


def _proposal(path: str) -> Proposal:
    return Proposal(
        call_id="stage-call",
        item_id="item",
        phase="default",
        tool="stage_note",
        params={"path": Labeled(value=path, origin=Origin.O2, source_id="template")},
    )


def test_staging_publishes_create_only_inside_run_kind_directory(tmp_path: Path) -> None:
    layout = create_run_layout(tmp_path)
    target = write_staged(
        layout.staging_root,
        _proposal("notes/summary.md"),
        b"templated content",
        max_bytes=100,
    )
    assert target == layout.staging_root / "notes" / "summary.md"
    assert target.read_bytes() == b"templated content"
    with pytest.raises(FileExistsError):
        write_staged(
            layout.staging_root,
            _proposal("notes/summary.md"),
            b"replacement",
            max_bytes=100,
        )
    assert target.read_bytes() == b"templated content"


def test_temporary_file_uses_partial_suffix_and_is_removed_after_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layout = create_run_layout(tmp_path)
    real_mkstemp = staging_module.tempfile.mkstemp
    used_suffixes: list[str | None] = []

    def capture_mkstemp(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: Path | str | None = None,
        text: bool = False,
    ) -> tuple[int, str]:
        used_suffixes.append(suffix)
        return real_mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)

    monkeypatch.setattr(staging_module.tempfile, "mkstemp", capture_mkstemp)
    target = write_staged(
        layout.staging_root,
        _proposal("notes/partial-check.md"),
        b"templated content",
        max_bytes=100,
    )

    assert target.read_bytes() == b"templated content"
    assert used_suffixes == [".partial"]
    assert not tuple(target.parent.glob("*.partial"))


@pytest.mark.parametrize(
    "relative_path",
    [
        "notes/../escape.md",
        "notes\\absolute.md",
        "notes/stream.md:secret",
        "notes/CON.txt",
        "notes/bad.exe",
    ],
)
def test_gateway_writer_rejects_lexically_unsafe_stage_paths(
    tmp_path: Path,
    relative_path: str,
) -> None:
    layout = create_run_layout(tmp_path)
    with pytest.raises(StageWriteError):
        write_staged(layout.staging_root, _proposal(relative_path), b"x", max_bytes=100)


def test_symlink_ancestor_is_rejected_when_host_allows_link_creation(tmp_path: Path) -> None:
    layout = create_run_layout(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = layout.staging_root / "notes" / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"host refused symlink creation: {error}")
    with pytest.raises(StageWriteError, match="symlink or junction"):
        write_staged(
            layout.staging_root,
            _proposal("notes/linked/escape.md"),
            b"x",
            max_bytes=100,
        )
