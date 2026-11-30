"""Tolerant bounded JSON adapter for reading-list records."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import cast

from marginalia.clock import Clock, SystemClock
from marginalia.ingest.limits import MAX_JSON_BYTES, MAX_JSON_DEPTH
from marginalia.ingest.models import AdapterOutput, Finding
from marginalia.ingest.sanitize import decode_utf8

from . import make_output

_YEAR = re.compile(r"\d{4}")


def _year_date(value: str) -> date | None:
    if not _YEAR.fullmatch(value):
        return None
    try:
        return date(int(value), 12, 31)
    except ValueError:
        return None


def _depth_limit(text: str) -> tuple[int, int | None]:
    depth = maximum = 0
    in_string = escaped = False
    limit_offset: int | None = None
    for offset, character in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in "[{":
            depth += 1
            maximum = max(maximum, depth)
            if depth > MAX_JSON_DEPTH and limit_offset is None:
                limit_offset = offset
        elif character in "]}":
            depth = max(0, depth - 1)
    return maximum, limit_offset


def _salvage_array_at(text: str, opening: int) -> tuple[list[object], int]:
    decoder = json.JSONDecoder()
    if opening >= len(text) or text[opening] != "[":
        raise json.JSONDecodeError("array missing", text, opening)
    cursor = opening + 1
    values: list[object] = []
    while cursor < len(text):
        while cursor < len(text) and (text[cursor].isspace() or text[cursor] == ","):
            cursor += 1
        if cursor >= len(text) or text[cursor] == "]":
            return values, cursor
        try:
            value, end = decoder.raw_decode(text, cursor)
        except json.JSONDecodeError as error:
            return values, error.pos
        values.append(value)
        cursor = end
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor < len(text) and text[cursor] == ",":
            cursor += 1
            continue
        if cursor < len(text) and text[cursor] == "]":
            return values, cursor
        return values, cursor
    return values, cursor


def _items_array_offset(text: str) -> int | None:
    """Locate only a direct top-level ``items`` array in a truncated object."""
    decoder = json.JSONDecoder()
    opening = len(text) - len(text.lstrip())
    if opening >= len(text) or text[opening] != "{":
        return None
    cursor = opening + 1
    while cursor < len(text):
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] in "},":
            return None
        try:
            key, cursor = decoder.raw_decode(text, cursor)
        except json.JSONDecodeError:
            return None
        if not isinstance(key, str):
            return None
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != ":":
            return None
        cursor += 1
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if key == "items":
            return cursor if cursor < len(text) and text[cursor] == "[" else None
        try:
            _, cursor = decoder.raw_decode(text, cursor)
        except json.JSONDecodeError:
            return None
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor < len(text) and text[cursor] == ",":
            cursor += 1
            continue
        return None
    return None


def _salvage_array(text: str) -> tuple[list[object], int]:
    opening = len(text) - len(text.lstrip())
    if opening < len(text) and text[opening] == "[":
        return _salvage_array_at(text, opening)
    items_offset = _items_array_offset(text)
    if items_offset is not None:
        return _salvage_array_at(text, items_offset)
    raise json.JSONDecodeError("top-level array or items array missing", text, opening)


def _record_findings(records: list[object], as_of: date) -> list[Finding]:
    findings: list[Finding] = []
    seen_ids: set[str] = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            findings.append(
                Finding(
                    kind="BAD_VALUE",
                    severity="medium",
                    detail="Record must be an object",
                    span=(index, index + 1),
                )
            )
            continue
        identifier = record.get("id")
        if identifier is None or identifier == "":
            findings.append(
                Finding(
                    kind="MISSING_FIELD",
                    severity="low",
                    detail="Record has no id field",
                    span=(index, index + 1),
                )
            )
        else:
            stable_id = json.dumps(identifier, sort_keys=True, ensure_ascii=True)
            if stable_id in seen_ids:
                findings.append(
                    Finding(
                        kind="DUPLICATE_ID",
                        severity="medium",
                        detail="Record id is duplicated",
                        span=(index, index + 1),
                    )
                )
            seen_ids.add(stable_id)
        for name, value in record.items():
            if not isinstance(name, str):
                continue
            normalized_name = name.casefold()
            if "year" not in normalized_name and "date" not in normalized_name:
                continue
            parsed_date: date | None = None
            if "year" in normalized_name:
                if isinstance(value, int) and not isinstance(value, bool):
                    year_text = str(value)
                elif isinstance(value, str):
                    year_text = value
                else:
                    year_text = ""
                parsed_date = _year_date(year_text)
            elif isinstance(value, str):
                try:
                    parsed_date = date.fromisoformat(value)
                except ValueError:
                    parsed_date = _year_date(value)
            if parsed_date is None:
                findings.append(
                    Finding(
                        kind="BAD_VALUE",
                        severity="medium",
                        detail="Year or date field has an invalid value",
                        span=(index, index + 1),
                    )
                )
            elif parsed_date > as_of:
                findings.append(
                    Finding(
                        kind="FUTURE_DATE",
                        severity="low",
                        detail="Year or date field is after the injected as-of date",
                        span=(index, index + 1),
                    )
                )
    return findings


def adapt_json(
    data: bytes,
    *,
    clock: Clock | None = None,
    source_truncated: bool = False,
) -> AdapterOutput:
    text, decode_finding = decode_utf8(data)
    findings: list[Finding] = []
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated:
        findings.append(
            Finding(
                kind="FILE_BYTES_LIMIT",
                severity="medium",
                detail="Input was shortened to the file byte limit",
            )
        )
    truncated = source_truncated
    if len(data) > MAX_JSON_BYTES:
        findings.append(
            Finding(
                kind="JSON_SIZE_LIMIT",
                severity="medium",
                detail="JSON input exceeds its byte limit",
            )
        )
        return make_output(
            "json",
            text[:MAX_JSON_BYTES],
            findings=findings,
            truncated=True,
            stats={"json_bytes": len(data)},
        )
    maximum_depth, depth_offset = _depth_limit(text)
    if depth_offset is not None:
        findings.append(
            Finding(
                kind="JSON_DEPTH_LIMIT",
                severity="medium",
                detail="JSON nesting exceeds its depth limit",
                span=(depth_offset, depth_offset + 1),
            )
        )
        return make_output(
            "json",
            text,
            findings=findings,
            truncated=True,
            stats={"json_depth": maximum_depth},
        )
    try:
        value: object = json.loads(text)
        records = value if isinstance(value, list) else [value]
    except (json.JSONDecodeError, RecursionError) as error:
        try:
            records, offset = _salvage_array(text)
        except json.JSONDecodeError:
            records = []
            offset = error.pos if isinstance(error, json.JSONDecodeError) else 0
        findings.append(
            Finding(
                kind="JSON_TRUNCATED",
                severity="medium",
                detail="Malformed JSON; complete top-level array records were retained",
                span=(offset, offset),
            )
        )
        truncated = True
    current_clock = clock or SystemClock()
    findings.extend(_record_findings(cast(list[object], records), current_clock.now().date()))
    output_text = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return make_output(
        "json",
        output_text,
        findings=findings,
        truncated=truncated,
        stats={"json_records": len(records), "json_depth": maximum_depth},
    )
