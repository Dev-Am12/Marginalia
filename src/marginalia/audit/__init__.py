"""Audit records and integrity checks."""

from marginalia.audit.chain import (
    ChainFormatError,
    Record,
    RecordTooLarge,
    RecoveryReport,
    VerifyProblem,
    VerifyResult,
    append_next,
    canonical_json,
    recover_tail,
    verify,
    write_anchor,
)
from marginalia.audit.log import (
    AuditAppendError,
    AuditEvent,
    AuditLog,
    AuditStateError,
    EventKind,
    KillFinalityError,
    KillRefused,
    system_clock,
)

__all__ = [
    "AuditAppendError",
    "AuditEvent",
    "AuditLog",
    "AuditStateError",
    "ChainFormatError",
    "EventKind",
    "KillFinalityError",
    "KillRefused",
    "Record",
    "RecordTooLarge",
    "RecoveryReport",
    "VerifyProblem",
    "VerifyResult",
    "append_next",
    "canonical_json",
    "recover_tail",
    "system_clock",
    "verify",
    "write_anchor",
]
