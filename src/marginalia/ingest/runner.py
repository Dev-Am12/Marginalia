"""Bounded subprocess runner for untrusted document adapters."""

from __future__ import annotations

import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from marginalia.control.killswitch import KillSwitch

from .blobs import BlobStore
from .models import AdapterOutput, IngestResult, UntrustedText

WORKER_TIMEOUT_S = 15.0
WORKER_STDOUT_LIMIT = 5 * 1024 * 1024
_EXTENSION_DOC_TYPE = {
    ".txt": "text",
    ".md": "markdown",
    ".vtt": "vtt",
    ".csv": "csv",
    ".json": "json",
    ".html": "html",
    ".htm": "html",
    ".eml": "eml",
    ".ics": "ics",
    ".bib": "bibtex",
    ".bibtex": "bibtex",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".pdf": "pdf",
}


class IngestError(RuntimeError):
    """A typed, content-free parser worker failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class IngestRunner:
    def __init__(
        self,
        workspace_root: Path,
        blob_store: BlobStore,
        kill_switch: KillSwitch,
        *,
        worker_argv: Sequence[str] | None = None,
        timeout_s: float = WORKER_TIMEOUT_S,
        simulate_slow_parser: bool = False,
        slow_parser_delay_s: float = 2.0,
    ) -> None:
        self.workspace_root = Path(workspace_root).absolute()
        self.blob_store = blob_store
        self.kill_switch = kill_switch
        # This argv seam is used by tests only; CLI and document data never populate it.
        self.worker_argv = tuple(worker_argv or (sys.executable, "-m", "marginalia.ingest.worker"))
        if not self.worker_argv or any(
            not isinstance(part, str) or not part for part in self.worker_argv
        ):
            raise ValueError("worker argv must be a nonempty sequence of strings")
        # This timeout seam is used by tests only; CLI, env vars, and document data never set it.
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive and finite")
        self.timeout_s = float(timeout_s)
        # Populated only from mandate.testing.simulate_slow_parser; CLI, env, and docs never set it.
        if (
            not math.isfinite(slow_parser_delay_s)
            or slow_parser_delay_s < 0
            or slow_parser_delay_s > 30.0
        ):
            raise ValueError("slow_parser_delay_s must be finite and between 0 and 30 seconds")
        self.simulate_slow_parser = bool(simulate_slow_parser)
        self.slow_parser_delay_s = float(slow_parser_delay_s)

    @staticmethod
    def _environment() -> dict[str, str]:
        environment = {"PYTHONUTF8": "1"}
        if os.name == "nt":
            for name in ("SYSTEMROOT", "WINDIR"):
                value = os.environ.get(name)
                if value:
                    environment[name] = value
        return environment

    @staticmethod
    def _stop(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2.0)

    def _worker_output(self, doc_type: str, source_path: Path) -> bytes:
        command = [*self.worker_argv]
        if self.simulate_slow_parser and self.slow_parser_delay_s > 0:
            command.extend(("--slow-delay-s", str(self.slow_parser_delay_s)))
        command.extend((doc_type, str(source_path)))
        with tempfile.TemporaryDirectory(prefix="marginalia-ingest-") as temporary_cwd:
            try:
                process = subprocess.Popen(  # noqa: S603 - fixed worker plus validated type/path.
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=temporary_cwd,
                    env=self._environment(),
                    shell=False,
                    close_fds=True,
                )
            except OSError as error:
                raise IngestError("WORKER_START_FAILED") from error
            try:
                self.kill_switch.register_child(process)
            except Exception:
                self._stop(process)
                raise
            stdout = process.stdout
            if stdout is None:
                self._stop(process)
                raise IngestError("WORKER_STDOUT_UNAVAILABLE")

            captured = bytearray()
            too_large = threading.Event()

            def collect_stdout() -> None:
                while True:
                    chunk = stdout.read(65_536)
                    if not chunk:
                        return
                    remaining = WORKER_STDOUT_LIMIT + 1 - len(captured)
                    if remaining > 0:
                        captured.extend(chunk[:remaining])
                    if len(captured) > WORKER_STDOUT_LIMIT:
                        too_large.set()
                        return

            reader = threading.Thread(target=collect_stdout, name="ingest-worker-stdout")
            reader.start()
            deadline = time.monotonic() + self.timeout_s
            while process.poll() is None:
                if too_large.wait(0.01):
                    self._stop(process)
                    reader.join(timeout=2.0)
                    raise IngestError("WORKER_OUTPUT_TOO_LARGE")
                if time.monotonic() >= deadline:
                    self._stop(process)
                    reader.join(timeout=2.0)
                    raise IngestError("WORKER_TIMEOUT")
            reader.join(timeout=2.0)
            if reader.is_alive():
                self._stop(process)
                raise IngestError("WORKER_OUTPUT_READ_FAILED")
            if len(captured) > WORKER_STDOUT_LIMIT:
                raise IngestError("WORKER_OUTPUT_TOO_LARGE")
            if process.returncode != 0:
                raise IngestError("WORKER_CRASH")
            return bytes(captured)

    def run(self, relative_path: str, doc_type: str) -> IngestResult:
        if (
            not relative_path
            or relative_path.startswith(("/", "\\"))
            or "\\" in relative_path
            or ":" in relative_path
        ):
            raise IngestError("WORKSPACE_PATH_INVALID")
        segments = relative_path.split("/")
        if any(not segment or segment in {".", ".."} for segment in segments):
            raise IngestError("WORKSPACE_PATH_INVALID")
        expected_doc_type = _EXTENSION_DOC_TYPE.get(Path(segments[-1]).suffix.casefold())
        if expected_doc_type is None or expected_doc_type != doc_type:
            raise IngestError("WORKSPACE_PATH_INVALID")
        root_cursor = self.workspace_root
        while root_cursor != root_cursor.parent:
            if root_cursor.is_symlink() or _is_junction(root_cursor):
                raise IngestError("WORKSPACE_SYMLINK")
            root_cursor = root_cursor.parent
        if not self.workspace_root.is_dir():
            raise IngestError("WORKSPACE_ROOT_UNAVAILABLE")
        try:
            workspace = self.workspace_root.resolve(strict=True)
        except OSError as error:
            raise IngestError("WORKSPACE_ROOT_UNAVAILABLE") from error
        source_path = workspace.joinpath(*segments)
        cursor = workspace
        for part in segments:
            cursor = cursor / part
            if cursor.is_symlink() or _is_junction(cursor):
                raise IngestError("WORKSPACE_SYMLINK")
        try:
            resolved = source_path.resolve(strict=True)
        except OSError as error:
            raise IngestError("WORKSPACE_FILE_UNAVAILABLE") from error
        if not resolved.is_relative_to(workspace) or not resolved.is_file():
            raise IngestError("WORKSPACE_PATH_INVALID")
        output_bytes = self._worker_output(doc_type, resolved)
        try:
            output = AdapterOutput.model_validate_json(output_bytes)
        except (ValidationError, ValueError) as error:
            raise IngestError("WORKER_OUTPUT_INVALID") from error
        if len(output.text) > 1_000_000 or len(output_bytes) > WORKER_STDOUT_LIMIT:
            raise IngestError("WORKER_OUTPUT_TOO_LARGE")
        if any(len(finding.detail) > 200 for finding in output.findings):
            raise IngestError("WORKER_OUTPUT_INVALID")
        try:
            blob_id, digest = self.blob_store.put(output.text)
        except OSError as error:
            raise IngestError("BLOB_STORE_FAILED") from error
        return IngestResult(
            blob_id=blob_id,
            sha256=digest,
            doc_type=output.doc_type,
            text=UntrustedText(value=output.text),
            hidden_spans=output.hidden_spans,
            quarantined_spans=output.quarantined_spans,
            findings=output.findings,
            truncated=output.truncated,
            stats=output.stats,
            events=output.events,
            entries=output.entries,
        )


def _is_junction(path: Path) -> bool:
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False
