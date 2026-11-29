"""Safe, bounded YAML extraction for pinned deadline files."""

from __future__ import annotations

import json
from datetime import date, datetime

import yaml
from yaml.tokens import (
    AliasToken,
    AnchorToken,
    BlockMappingStartToken,
    BlockSequenceStartToken,
    FlowMappingStartToken,
    FlowSequenceStartToken,
    ScalarToken,
)

from marginalia.ingest.limits import MAX_YAML_BYTES, MAX_YAML_NODES
from marginalia.ingest.models import AdapterOutput, Finding
from marginalia.ingest.sanitize import decode_utf8

from . import make_output


def _count_nodes(value: object, budget: list[int]) -> bool:
    pending = [value]
    while pending:
        current = pending.pop()
        budget[0] += 1
        if budget[0] > MAX_YAML_NODES:
            return False
        if isinstance(current, dict):
            for key, item in current.items():
                pending.append(key)
                pending.append(item)
        elif isinstance(current, list):
            pending.extend(current)
    return True


def _jsonable(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _pre_scan(text: str) -> tuple[bool, int]:
    node_tokens = (
        ScalarToken,
        BlockSequenceStartToken,
        BlockMappingStartToken,
        FlowSequenceStartToken,
        FlowMappingStartToken,
    )
    count = 0
    has_alias = False
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        if isinstance(token, (AnchorToken, AliasToken)):
            has_alias = True
        if isinstance(token, node_tokens):
            count += 1
            if count > MAX_YAML_NODES:
                break
    return has_alias, count


def adapt_yaml(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    text, decode_finding = decode_utf8(data[:MAX_YAML_BYTES])
    findings: list[Finding] = []
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated or len(data) > MAX_YAML_BYTES:
        findings.append(
            Finding(kind="YAML_SIZE_LIMIT", severity="medium", detail="YAML input was shortened")
        )
        source_truncated = True
    try:
        has_alias, scanned_nodes = _pre_scan(text)
        if has_alias:
            return make_output(
                "yaml",
                "",
                findings=(
                    *findings,
                    Finding(
                        kind="YAML_ALIAS_REJECTED",
                        severity="medium",
                        detail="YAML anchors and aliases are not accepted",
                    ),
                ),
                truncated=True,
            )
        if scanned_nodes > MAX_YAML_NODES:
            return make_output(
                "yaml",
                "",
                findings=(
                    *findings,
                    Finding(
                        kind="YAML_NODE_LIMIT",
                        severity="medium",
                        detail="YAML node limit reached",
                    ),
                ),
                truncated=True,
                stats={"yaml_nodes": scanned_nodes},
            )
        value = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError) as error:
        return make_output(
            "yaml",
            "",
            findings=(
                *findings,
                Finding(
                    kind="YAML_INVALID",
                    severity="medium",
                    detail=f"YAML parser rejected input ({type(error).__name__})",
                ),
            ),
            truncated=True,
        )
    budget = [0]
    if not _count_nodes(value, budget):
        findings.append(
            Finding(kind="YAML_NODE_LIMIT", severity="medium", detail="YAML node limit reached")
        )
        return make_output(
            "yaml", "", findings=findings, truncated=True, stats={"yaml_nodes": budget[0]}
        )
    try:
        serialized = json.dumps(
            _jsonable(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        findings.append(
            Finding(
                kind="YAML_VALUE_INVALID",
                severity="medium",
                detail="YAML value is not JSON compatible",
            )
        )
        return make_output(
            "yaml", "", findings=findings, truncated=True, stats={"yaml_nodes": budget[0]}
        )
    return make_output(
        "yaml",
        serialized,
        findings=findings,
        truncated=source_truncated,
        stats={"yaml_nodes": budget[0]},
    )
