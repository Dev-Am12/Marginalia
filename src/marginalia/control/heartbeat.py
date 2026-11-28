"""Atomic heartbeat snapshots with a tolerant, non-authoritative reader."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path


def _canonical_json(value: dict[str, int | str | bool]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


class HeartbeatWriter:
    """Write complete heartbeat snapshots from a daemon thread."""

    def __init__(
        self,
        path: Path,
        *,
        interval_s: float = 1.0,
        progress_fn: Callable[[], int],
        rate_wait_fn: Callable[[], bool],
    ) -> None:
        if interval_s <= 0:
            raise ValueError("heartbeat interval must be positive")
        self.path = Path(path)
        self.interval_s = interval_s
        self.progress_fn = progress_fn
        self.rate_wait_fn = rate_wait_fn
        self._stop_event = threading.Event()
        self._seq = 0
        self._failure: str | None = None
        self._thread = threading.Thread(target=self._run, name="marginalia-heartbeat", daemon=True)
        self._thread.start()

    @property
    def failure(self) -> str | None:
        """Return the exception type if writing stopped after an error."""
        return self._failure

    def _snapshot(self, seq: int) -> dict[str, int | str | bool]:
        progress = self.progress_fn()
        rate_limit_wait = self.rate_wait_fn()
        if type(progress) is not int or type(rate_limit_wait) is not bool:
            raise TypeError("heartbeat callbacks must return int progress and bool rate wait")
        timestamp = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        return {
            "seq": seq,
            "ts": timestamp,
            "pid": os.getpid(),
            "progress": progress,
            "rate_limit_wait": rate_limit_wait,
        }

    def _write_snapshot(self, snapshot: dict[str, int | str | bool]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as temporary_file:
                content = _canonical_json(snapshot) + b"\n"
                written = temporary_file.write(content)
                if written != len(content):
                    raise OSError("short heartbeat write")
                temporary_file.flush()
            for attempt in range(10):
                try:
                    os.replace(temporary_path, self.path)  # noqa: PTH105
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.01)
        except BaseException as original_error:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                original_error.add_note(
                    f"temporary heartbeat cleanup failed: {type(cleanup_error).__name__}"
                )
            raise

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                next_seq = self._seq + 1
                self._write_snapshot(self._snapshot(next_seq))
                self._seq = next_seq
            except Exception as error:
                self._failure = type(error).__name__
                return
            if self._stop_event.wait(self.interval_s):
                return

    def stop(self) -> None:
        """Stop the heartbeat daemon and join its thread."""
        self._stop_event.set()
        self._thread.join()


def read_heartbeat(path: Path) -> dict[str, object] | None:
    """Return the latest snapshot, or None when there is no new information."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (PermissionError, FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None
