"""Worker isolation, validation, bounded output, and blob persistence tests."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

from marginalia.audit.log import AuditLog
from marginalia.control.killswitch import ChildProcess, KillSwitch
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.runner import WORKER_TIMEOUT_S, IngestError, IngestRunner
from marginalia.policy.types import Labeled, Origin, Proposal
from marginalia.tools.ingest_tool import IngestTool
from tests.support.procs import pid_alive, wait_until


def _runner(
    tmp_path: Path,
    argv: tuple[str, ...],
    *,
    timeout_s: float = WORKER_TIMEOUT_S,
) -> tuple[IngestRunner, KillSwitch]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "doc.txt").write_text("synthetic source", encoding="utf-8")
    audit = AuditLog(tmp_path / "audit.jsonl", tmp_path / "anchor.json")
    kill_switch = KillSwitch(audit)
    return IngestRunner(
        workspace,
        BlobStore(tmp_path / "blobs"),
        kill_switch,
        worker_argv=argv,
        timeout_s=timeout_s,
    ), kill_switch


def _fake_json(text: str = "sanitized output") -> tuple[str, ...]:
    encoded = json.dumps({"doc_type": "text", "text": text})
    return (sys.executable, "-c", f"import sys; sys.stdout.write({encoded!r})")


def test_runner_validates_worker_output_and_writes_content_addressed_blob(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path, _fake_json())
    result = runner.run("doc.txt", "text")
    assert result.text.value == "sanitized output"
    assert result.blob_id == result.sha256
    assert (tmp_path / "blobs" / f"{result.sha256}.txt").read_text(encoding="utf-8") == (
        "sanitized output"
    )


def test_runner_rejects_symlink_ancestors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner, _ = _runner(tmp_path, _fake_json())
    target = runner.workspace_root / "link"
    target.mkdir()
    real_is_symlink = Path.is_symlink

    def marked_link(path: Path) -> bool:
        return path == target or real_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", marked_link)
    with pytest.raises(IngestError, match="WORKSPACE_SYMLINK"):
        runner.run("link/doc.txt", "text")


def test_runner_scrubs_worker_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INGEST_SENTINEL", "synthetic")
    code = (
        "import json,os,sys; "
        "sys.stdout.write(json.dumps({'doc_type':'text','text':str('INGEST_SENTINEL' "
        "not in os.environ)}))"
    )
    runner, _ = _runner(tmp_path, (sys.executable, "-c", code))
    result = runner.run("doc.txt", "text")
    assert result.text.value == "True"


def test_ingest_tool_quarantines_worker_failures_in_audit_without_raising(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "doc.txt").write_text("synthetic", encoding="utf-8")
    audit = AuditLog(tmp_path / "audit.jsonl", tmp_path / "anchor.json")
    tool = IngestTool(workspace, BlobStore(tmp_path / "blobs"), audit, KillSwitch(audit))
    tool.runner.worker_argv = (sys.executable, "-c", "raise SystemExit(4)")
    proposal = Proposal(
        call_id="failure-1",
        item_id="item",
        phase="default",
        tool="ingest_file",
        params={"path": Labeled(value="doc.txt", origin=Origin.O0, source_id="test")},
    )
    result = asyncio.run(tool(proposal))
    assert result.truncated
    assert result.findings[0].kind == "WORKER_CRASH"
    note = next(record for record in audit.verify().records if record.kind == "NOTE")
    assert note.data["error"] == "WORKER_CRASH"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ((sys.executable, "-c", "raise SystemExit(7)"), "WORKER_CRASH"),
        ((sys.executable, "-c", "print('not json')"), "WORKER_OUTPUT_INVALID"),
    ],
)
def test_runner_converts_crash_and_invalid_json_to_typed_errors(
    tmp_path: Path, argv: tuple[str, ...], expected: str
) -> None:
    runner, _ = _runner(tmp_path, argv)
    with pytest.raises(IngestError, match=expected):
        runner.run("doc.txt", "text")


def test_runner_default_timeout_is_15s(tmp_path: Path) -> None:
    runner, _ = _runner(tmp_path, _fake_json())
    assert WORKER_TIMEOUT_S == 15.0
    assert runner.timeout_s == 15.0
    with pytest.raises(ValueError, match="timeout_s"):
        _runner(tmp_path, _fake_json(), timeout_s=0.0)
    with pytest.raises(ValueError, match="timeout_s"):
        _runner(tmp_path, _fake_json(), timeout_s=float("inf"))


def test_runner_enforces_timeout_and_stdout_caps(tmp_path: Path) -> None:
    runner, _ = _runner(
        tmp_path,
        (sys.executable, "-c", "import time; time.sleep(30)"),
        timeout_s=1.0,
    )
    with pytest.raises(IngestError, match="WORKER_TIMEOUT"):
        runner.run("doc.txt", "text")

    oversized_code = "import sys; sys.stdout.write('x' * (5 * 1024 * 1024 + 1))"
    runner, _ = _runner(tmp_path / "oversized", (sys.executable, "-c", oversized_code))
    with pytest.raises(IngestError, match="WORKER_OUTPUT_TOO_LARGE"):
        runner.run("doc.txt", "text")


def test_running_worker_is_registered_and_killed_with_kill_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BlockingInput:
        buffer = None

        def __init__(self) -> None:
            self.buffer = self
            self.waiting = threading.Event()

        def read(self, _: int) -> bytes:
            self.waiting.wait(10)
            return b"x"

    blocker = BlockingInput()
    monkeypatch.setattr(sys, "stdin", blocker)
    argv = (sys.executable, "-c", "import time; time.sleep(30)")
    runner, kill_switch = _runner(tmp_path, argv)
    child_registered = threading.Event()
    register_child = kill_switch.register_child

    def observe_registration(child: ChildProcess) -> None:
        register_child(child)
        child_registered.set()

    monkeypatch.setattr(kill_switch, "register_child", observe_registration)

    async def exercise() -> None:
        kill_switch.start(asyncio.get_running_loop())
        running = asyncio.create_task(asyncio.to_thread(runner.run, "doc.txt", "text"))
        assert await asyncio.to_thread(child_registered.wait, 10)
        process_found = kill_switch._children[0]
        process_id = getattr(process_found, "pid", None)
        assert isinstance(process_id, int)
        assert pid_alive(process_id)
        kill_switch.trigger("test", "worker test cleanup")
        assert await asyncio.to_thread(kill_switch.wait_halted, 3)
        with pytest.raises(IngestError):
            await running
        assert wait_until(lambda: not pid_alive(process_id), 2)

    asyncio.run(exercise())
