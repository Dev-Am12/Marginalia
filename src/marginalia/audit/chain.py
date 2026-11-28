"""Stdlib-only append and verification for the tamper-evident audit chain."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypeAlias

GENESIS_HASH = "0" * 64
MAX_RECORD_BYTES = 64 * 1024
JsonValue: TypeAlias = str | int | bool | dict[str, "JsonValue"] | list["JsonValue"] | None
JsonObject: TypeAlias = dict[str, JsonValue]


class ChainFormatError(ValueError):
    """Raised when a value cannot be represented in the audit format."""


class RecordTooLarge(ChainFormatError):
    """Raised when a serialized record exceeds the line size limit."""


@dataclass(frozen=True)
class Record:
    """One immutable record in the append-only chain."""

    seq: int
    ts: str
    kind: str
    data: JsonObject
    prev: str
    hash: str

    def to_dict(self) -> dict[str, JsonValue]:
        """Return the serialized record mapping."""
        return {
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind,
            "data": self.data,
            "prev": self.prev,
            "hash": self.hash,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """Describe whether a partial final line was moved aside and removed."""

    recovered: bool
    partial_path: Path | None
    partial_bytes: int


@dataclass(frozen=True)
class VerifyProblem:
    """A verification code and optional sequence number, never record contents."""

    code: str
    seq: int | None


@dataclass(frozen=True)
class VerifyResult:
    """The verified records, tail hash, status, and content-free problems."""

    status: str
    ok: bool
    records: tuple[Record, ...]
    head: str
    problems: tuple[VerifyProblem, ...]


def _validate_json_value(value: object) -> None:
    if value is None or type(value) in {str, int, bool}:
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item)
        return
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ChainFormatError("JSON object keys must be strings")
        for item in value.values():
            _validate_json_value(item)
        return
    raise ChainFormatError("unsupported audit JSON value type")


def canonical_json(value: object) -> bytes:
    """Serialize the restricted JSON value form deterministically as UTF-8."""
    _validate_json_value(value)
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError, OverflowError) as error:
        raise ChainFormatError("value cannot be serialized as canonical JSON") from error
    return encoded.encode("utf-8")


def _record_hash(seq: int, ts: str, kind: str, data: JsonObject, prev: str) -> str:
    core = {"seq": seq, "ts": ts, "kind": kind, "data": data}
    try:
        prefix = prev.encode("ascii")
    except UnicodeEncodeError as error:
        raise ChainFormatError("previous hash must be ASCII") from error
    return hashlib.sha256(prefix + b"\n" + canonical_json(core)).hexdigest()


def _sync_file(file_object: BinaryIO) -> None:
    descriptor = file_object.fileno()
    if sys.platform == "darwin":
        try:
            import fcntl

            fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
            return
        except (AttributeError, ImportError, OSError):
            os.fsync(descriptor)
            return
    os.fsync(descriptor)


def _sync_parent_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_last_record(path: Path) -> Record | None:
    if not path.exists():
        return None
    with path.open("rb") as file_object:
        end = file_object.seek(0, os.SEEK_END)
        if end == 0:
            return None
        if file_object.seek(end - 1) != end - 1 or file_object.read(1) != b"\n":
            raise ChainFormatError("chain tail must be recovered before append")
        cursor = end - 1
        line_start = 0
        while cursor > 0:
            start = max(0, cursor - 4096)
            file_object.seek(start)
            block = file_object.read(cursor - start)
            newline = block.rfind(b"\n")
            if newline >= 0:
                line_start = start + newline + 1
                break
            cursor = start
        line_size = end - 1 - line_start
        if line_size > MAX_RECORD_BYTES:
            raise RecordTooLarge("last audit record exceeds the line size limit")
        file_object.seek(line_start)
        line = file_object.read(line_size)
    return _decode_record(line, require_canonical=True)


def _duplicate_key_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ChainFormatError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ChainFormatError("invalid JSON constant")


def _decode_record(line: bytes, *, require_canonical: bool) -> Record:
    try:
        value = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_duplicate_key_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ChainFormatError) as error:
        raise ChainFormatError("invalid audit record JSON") from error
    if not isinstance(value, dict) or set(value) != {"seq", "ts", "kind", "data", "prev", "hash"}:
        raise ChainFormatError("invalid audit record shape")
    seq, ts, kind, data, prev, record_hash = (
        value["seq"],
        value["ts"],
        value["kind"],
        value["data"],
        value["prev"],
        value["hash"],
    )
    if type(seq) is not int or not isinstance(ts, str) or not isinstance(kind, str):
        raise ChainFormatError("invalid audit record fields")
    if not isinstance(data, dict) or not isinstance(prev, str) or not isinstance(record_hash, str):
        raise ChainFormatError("invalid audit record fields")
    if not _is_hex_hash(prev) or not _is_hex_hash(record_hash):
        raise ChainFormatError("invalid audit hash field")
    _validate_json_value(data)
    record = Record(seq, ts, kind, data, prev, record_hash)
    if require_canonical and canonical_json(record.to_dict()) != line:
        raise ChainFormatError("audit record line is not canonical")
    return record


def _is_hex_hash(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def recover_tail(path: Path) -> RecoveryReport:
    """Move non-LF-terminated trailing bytes aside and truncate the chain."""
    if not path.exists():
        return RecoveryReport(False, None, 0)
    with path.open("rb") as file_object:
        file_object.seek(0, os.SEEK_END)
        size = file_object.tell()
        if size == 0:
            return RecoveryReport(False, None, 0)
        file_object.seek(size - 1)
        if file_object.read(1) == b"\n":
            return RecoveryReport(False, None, 0)
        cursor = size
        cut_at = 0
        while cursor > 0:
            start = max(0, cursor - 4096)
            file_object.seek(start)
            block = file_object.read(cursor - start)
            newline = block.rfind(b"\n")
            if newline >= 0:
                cut_at = start + newline + 1
                break
            cursor = start
    partial_size = size - cut_at
    suffix = 1
    while True:
        partial_path = path.with_name(f"{path.name}.partial.{suffix}")
        try:
            descriptor = os.open(partial_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            suffix += 1
    with path.open("rb") as source, os.fdopen(descriptor, "wb") as partial_file:
        source.seek(cut_at)
        while chunk := source.read(64 * 1024):
            written = partial_file.write(chunk)
            if written != len(chunk):
                raise OSError("short write while preserving partial audit tail")
        partial_file.flush()
        _sync_file(partial_file)
    with path.open("r+b") as file_object:
        file_object.truncate(cut_at)
        file_object.flush()
        _sync_file(file_object)
    return RecoveryReport(True, partial_path, partial_size)


def append_next(
    path: Path,
    kind: str,
    data: JsonObject,
    ts: str,
    *,
    anchor_path: Path | None = None,
) -> Record:
    """Recover a partial tail, append and fsync one record, then update its anchor."""
    if not isinstance(data, dict):
        raise ChainFormatError("record data must be an object")
    if not isinstance(kind, str) or not isinstance(ts, str):
        raise ChainFormatError("record kind and timestamp must be strings")
    recover_tail(path)
    previous = _read_last_record(path)
    seq = 1 if previous is None else previous.seq + 1
    prev = GENESIS_HASH if previous is None else previous.hash
    digest = _record_hash(seq, ts, kind, data, prev)
    record = Record(seq, ts, kind, data, prev, digest)
    line = canonical_json(record.to_dict()) + b"\n"
    if len(line) > MAX_RECORD_BYTES:
        raise RecordTooLarge("serialized audit record exceeds 64 KiB")
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.exists()
    with path.open("ab") as file_object:
        written = file_object.write(line)
        if written != len(line):
            raise OSError("short write while appending audit record")
        file_object.flush()
        _sync_file(file_object)
    if created:
        if sys.platform == "win32":
            # Windows does not provide a portable directory-fsync operation.
            pass
        else:
            _sync_parent_directory(path.parent)
    if anchor_path is not None:
        write_anchor(anchor_path, record.seq, record.hash, ts)
    return record


def write_anchor(path: Path, seq: int, head: str, ts: str) -> None:
    """Atomically write and fsync a canonical anchor file."""
    if type(seq) is not int or seq < 0 or not _is_hex_hash(head) or not isinstance(ts, str):
        raise ChainFormatError("invalid anchor fields")
    content = canonical_json({"seq": seq, "head": head, "ts": ts})
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as temporary_file:
            written = temporary_file.write(content)
            if written != len(content):
                raise OSError("short write while writing audit anchor")
            temporary_file.flush()
            _sync_file(temporary_file)
        attempts = 10 if sys.platform == "win32" else 1
        for attempt in range(attempts):
            try:
                temporary_path.replace(path)
                break
            except PermissionError:
                if attempt + 1 >= attempts:
                    raise
                time.sleep(0.01)
    except BaseException as original_error:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            original_error.add_note(
                f"temporary anchor cleanup failed: {type(cleanup_error).__name__}"
            )
        raise


def verify(
    path: Path,
    *,
    anchor_path: Path | None = None,
    expect_head: str | None = None,
    forced_exit_path: Path | None = None,
) -> VerifyResult:
    """Verify record shape, sequential linkage, hashes, anchor, and expected head."""
    problems: list[VerifyProblem] = []
    records: list[Record] = []
    expected_seq = 1
    expected_prev = GENESIS_HASH
    if path.exists():
        with path.open("rb") as file_object:
            while True:
                line = file_object.readline(MAX_RECORD_BYTES + 1)
                if not line:
                    break
                seq_for_problem = expected_seq
                if not line.endswith(b"\n"):
                    problems.append(VerifyProblem("PARTIAL_TAIL", seq_for_problem))
                    break
                if len(line) > MAX_RECORD_BYTES:
                    problems.append(VerifyProblem("BAD_JSON", seq_for_problem))
                    expected_seq += 1
                    continue
                try:
                    record = _decode_record(line[:-1], require_canonical=True)
                except ChainFormatError:
                    problems.append(VerifyProblem("BAD_JSON", seq_for_problem))
                    expected_seq += 1
                    continue
                records.append(record)
                if record.seq != expected_seq:
                    problems.append(VerifyProblem("BAD_SEQ", record.seq))
                if record.prev != expected_prev:
                    problems.append(VerifyProblem("BAD_PREV", record.seq))
                expected_hash = _record_hash(
                    record.seq, record.ts, record.kind, record.data, record.prev
                )
                if record.hash != expected_hash:
                    problems.append(VerifyProblem("BAD_HASH", record.seq))
                expected_seq += 1
                expected_prev = record.hash
    head = records[-1].hash if records else GENESIS_HASH
    anchor_seq: int | None = None
    anchor_head: str | None = None
    if anchor_path is not None and anchor_path.exists():
        try:
            anchor_value = json.loads(anchor_path.read_text(encoding="utf-8"))
            if (
                not isinstance(anchor_value, dict)
                or set(anchor_value) != {"seq", "head", "ts"}
                or type(anchor_value["seq"]) is not int
                or anchor_value["seq"] < 0
                or not isinstance(anchor_value["head"], str)
                or not _is_hex_hash(anchor_value["head"])
                or not isinstance(anchor_value["ts"], str)
            ):
                raise ValueError("invalid anchor")
            anchor_seq = anchor_value["seq"]
            anchor_head = anchor_value["head"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            problems.append(VerifyProblem("ANCHOR_MISMATCH", None))
    elif anchor_path is not None and records:
        problems.append(VerifyProblem("ANCHOR_MISMATCH", None))
    if anchor_seq is not None and anchor_head is not None:
        if len(records) < anchor_seq:
            problems.append(VerifyProblem("TAIL_TRUNCATED", anchor_seq))
        elif anchor_seq > 0 and records[anchor_seq - 1].hash != anchor_head:
            problems.append(VerifyProblem("ANCHOR_MISMATCH", anchor_seq))
        elif anchor_seq == 0 and anchor_head != GENESIS_HASH:
            problems.append(VerifyProblem("ANCHOR_MISMATCH", 0))
    if expect_head is not None and expect_head != head:
        problems.append(VerifyProblem("HEAD_MISMATCH", len(records)))
    unique_problems = tuple(dict.fromkeys(problems))
    ok = not unique_problems
    forced = any(record.kind == "FORCED_EXIT" for record in records)
    if forced_exit_path is not None and forced_exit_path.exists():
        forced = True
    if not ok:
        status = "FAILED"
    elif forced:
        status = "VERIFIED (HALTED_FORCED)"
    else:
        status = "VERIFIED"
    return VerifyResult(status, ok, tuple(records), head, unique_problems)
