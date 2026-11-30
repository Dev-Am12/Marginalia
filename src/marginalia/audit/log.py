"""Thread-safe event API for the tamper-evident audit chain."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from marginalia.audit.chain import (
    ChainFormatError,
    JsonObject,
    Record,
    VerifyResult,
    append_next,
    recover_tail,
)
from marginalia.audit.chain import verify as verify_chain


class EventKind(StrEnum):
    """Audit event types used by the study agent."""

    RUN_START = "RUN_START"
    INTENT = "INTENT"
    OUTCOME = "OUTCOME"
    DECISION = "DECISION"
    CANCELLED = "CANCELLED"
    KILL = "KILL"
    HALTED = "HALTED"
    FORCED_EXIT = "FORCED_EXIT"
    RECONCILED = "RECONCILED"
    RUN_END = "RUN_END"
    NOTE = "NOTE"


class AuditStateError(RuntimeError):
    """Raised when an audit event violates the call state machine."""


class KillFinalityError(AuditStateError):
    """Raised when a new intent is requested after KILL."""


class KillRefused(AuditStateError):
    """Raised when the commit guard observes a kill request."""


class AuditAppendError(RuntimeError):
    """Raised after an append failure; the log then remains fail-closed."""


@dataclass(frozen=True)
class AuditEvent:
    """Immutable event view returned by the audit API."""

    seq: int
    ts: str
    kind: EventKind
    data: JsonObject
    prev: str
    hash: str


def system_clock() -> str:
    """Return a UTC timestamp in a stable, explicit format."""
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class AuditLog:
    """Single-writer audit facade with one lock protecting effects and outcomes."""

    def __init__(
        self,
        chain_path: Path,
        anchor_path: Path,
        clock: Callable[[], str] = system_clock,
    ) -> None:
        self.chain_path = Path(chain_path)
        self.anchor_path = Path(anchor_path)
        self._clock = clock
        self.audit_commit_lock = threading.RLock()
        self._seq = 0
        self._head = "0" * 64
        self._open_intents: dict[str, str] = {}
        self._killed = False
        self._failed = False
        recover_tail(self.chain_path)
        result = verify_chain(self.chain_path, anchor_path=self.anchor_path)
        if not result.ok:
            self._failed = True
            raise AuditAppendError("existing audit chain failed verification")
        for record in result.records:
            self._rebuild_state(record)
        self._seq = len(result.records)
        self._head = result.head

    @property
    def seq(self) -> int:
        with self.audit_commit_lock:
            return self._seq

    @property
    def head(self) -> str:
        with self.audit_commit_lock:
            return self._head

    @property
    def failed(self) -> bool:
        with self.audit_commit_lock:
            return self._failed

    def _assert_usable(self) -> None:
        if self._failed:
            raise AuditAppendError("audit log is failed closed")

    @staticmethod
    def _event_kind(kind: EventKind | str) -> EventKind:
        try:
            return kind if isinstance(kind, EventKind) else EventKind(kind)
        except ValueError as error:
            raise AuditStateError("unknown audit event kind") from error

    @staticmethod
    def _call_id(data: JsonObject) -> str:
        call_id = data.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            raise AuditStateError("call event requires a nonempty call_id")
        return call_id

    def _validate_transition(self, kind: EventKind, data: JsonObject) -> str | None:
        if kind is EventKind.INTENT:
            call_id = self._call_id(data)
            if self._killed:
                raise KillFinalityError("new intent refused after KILL")
            if call_id in self._open_intents:
                raise AuditStateError("call_id already has an open intent")
            return call_id
        if kind is EventKind.RUN_END:
            if self._killed:
                raise KillFinalityError("RUN_END refused after KILL")
            return None
        if kind in {EventKind.OUTCOME, EventKind.CANCELLED}:
            call_id = self._call_id(data)
            if call_id not in self._open_intents:
                raise AuditStateError("outcome requires an open intent")
            return call_id
        return None

    def _apply_record_state(self, kind: str, data: JsonObject) -> None:
        if kind == EventKind.INTENT.value:
            call_id = data.get("call_id")
            if not isinstance(call_id, str) or not call_id or call_id in self._open_intents:
                raise AuditAppendError("invalid intent state in existing chain")
            if self._killed:
                raise AuditAppendError("intent exists after KILL in existing chain")
            self._open_intents[call_id] = str(data.get("tool", ""))
        elif kind in {EventKind.OUTCOME.value, EventKind.CANCELLED.value}:
            call_id = data.get("call_id")
            if not isinstance(call_id, str) or call_id not in self._open_intents:
                raise AuditAppendError("orphan outcome in existing chain")
            del self._open_intents[call_id]
        elif kind == EventKind.KILL.value:
            self._killed = True

    def _rebuild_state(self, record: Record) -> None:
        self._apply_record_state(record.kind, record.data)

    def _append_locked(self, kind: EventKind | str, data: JsonObject) -> AuditEvent:
        self._assert_usable()
        event_kind = self._event_kind(kind)
        if not isinstance(data, dict):
            raise AuditStateError("audit event data must be an object")
        closing_call = self._validate_transition(event_kind, data)
        try:
            record = append_next(
                self.chain_path,
                event_kind.value,
                data,
                self._clock(),
                anchor_path=self.anchor_path,
            )
        except (OSError, ChainFormatError) as error:
            self._failed = True
            raise AuditAppendError("audit append failed") from error
        if record.seq != self._seq + 1 or record.prev != self._head:
            self._failed = True
            raise AuditAppendError("audit chain changed unexpectedly during append")
        if event_kind is EventKind.INTENT:
            if closing_call is None:
                self._failed = True
                raise AuditAppendError("intent append lost its call identifier")
            self._open_intents[closing_call] = str(data.get("tool", ""))
        elif event_kind in {EventKind.OUTCOME, EventKind.CANCELLED}:
            if closing_call is None:
                self._failed = True
                raise AuditAppendError("closing event lost its call identifier")
            del self._open_intents[closing_call]
        elif event_kind is EventKind.KILL:
            self._killed = True
        self._seq = record.seq
        self._head = record.hash
        return AuditEvent(record.seq, record.ts, event_kind, record.data, record.prev, record.hash)

    def append(self, kind: EventKind | str, data: JsonObject) -> AuditEvent:
        """Append one event and update its durable anchor while holding the lock."""
        with self.audit_commit_lock:
            return self._append_locked(kind, data)

    async def append_async(self, kind: EventKind | str, data: JsonObject) -> AuditEvent:
        """Append on a worker thread so fsync never blocks the asyncio loop."""
        return await asyncio.to_thread(self.append, kind, data)

    def intent(self, call_id: str, tool: str, data: JsonObject) -> AuditEvent:
        """Fsync an intent before the caller performs its effect."""
        return self.append(
            EventKind.INTENT,
            {"call_id": call_id, "tool": tool, "data": data},
        )

    def outcome(self, call_id: str, status: str, data: JsonObject) -> AuditEvent:
        """Close an open intent with its outcome."""
        return self.append(
            EventKind.OUTCOME,
            {"call_id": call_id, "status": status, "data": data},
        )

    def cancelled(self, call_id: str, data: JsonObject) -> AuditEvent:
        """Close an open intent with a cancellation record."""
        return self.append(EventKind.CANCELLED, {"call_id": call_id, "data": data})

    def verify(self, *, expect_head: str | None = None) -> VerifyResult:
        """Verify the chain, anchor, and optional expected head under the lock."""
        with self.audit_commit_lock:
            return verify_chain(
                self.chain_path,
                anchor_path=self.anchor_path,
                expect_head=expect_head,
            )

    def commit_guard(
        self,
        call_id: str,
        kill_check: Callable[[], bool] | None = None,
    ) -> _CommitGuard:
        """Hold the shared commit lock across the kill check, effect, and outcome."""
        return _CommitGuard(self, call_id, kill_check)


class _CommitGuard(AbstractContextManager["_CommitGuard"]):
    def __init__(
        self,
        audit_log: AuditLog,
        call_id: str,
        kill_check: Callable[[], bool] | None,
    ) -> None:
        self._audit_log = audit_log
        self._bound_call_id = call_id
        self._kill_check = kill_check
        self._entered = False
        self._logged = False

    def __enter__(self) -> _CommitGuard:
        audit_log = self._audit_log
        audit_log.audit_commit_lock.acquire()
        try:
            audit_log._assert_usable()
            if (self._kill_check is not None and self._kill_check()) or audit_log._killed:
                raise KillRefused("commit refused after kill request")
            if not self._bound_call_id or self._bound_call_id not in audit_log._open_intents:
                raise AuditStateError("commit guard requires its call id to be open")
            self._entered = True
            return self
        except BaseException:
            audit_log.audit_commit_lock.release()
            raise

    def log_outcome(self, call_id: str, status: str, data: JsonObject) -> AuditEvent:
        """Append the outcome for the intent bound to this guard."""
        if not self._entered or self._bound_call_id != call_id:
            raise AuditStateError("commit guard outcome does not match its bound call id")
        if self._logged:
            raise AuditStateError("commit guard already logged its outcome")
        event = self._audit_log._append_locked(
            EventKind.OUTCOME,
            {"call_id": call_id, "status": status, "data": data},
        )
        self._logged = True
        return event

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        audit_log = self._audit_log
        try:
            if exc_type is not None:
                if not self._logged:
                    try:
                        self._audit_log._append_locked(
                            EventKind.OUTCOME,
                            {
                                "call_id": self._bound_call_id,
                                "status": "failed",
                                "data": {},
                            },
                        )
                    except (AuditAppendError, AuditStateError):
                        return False
                return False
            if not self._logged:
                raise AuditStateError("commit guard exited without logging an outcome")
            return False
        finally:
            audit_log.audit_commit_lock.release()
