"""Immutable vocabulary shared by pure policy modules."""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from hashlib import sha256
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Origin(StrEnum):
    O0 = "O0"
    O1 = "O1"
    O2 = "O2"
    O3 = "O3"
    O4 = "O4"
    O5 = "O5"


ValueT = TypeVar("ValueT", covariant=True)


class Labeled(FrozenModel, Generic[ValueT]):
    value: ValueT
    origin: Origin
    source_id: str


class ToolClass(StrEnum):
    READ = "read"
    STAGE_WRITE = "stage_write"
    READER = "reader"
    CONTROL = "control"
    DESTRUCTIVE = "destructive"


class ParamKind(StrEnum):
    DOI = "doi"
    ARXIV_ID = "arxiv_id"
    PMCID = "pmcid"
    RELPATH = "relpath"
    WORKSPACE_PATH = "workspace_path"
    ENUM = "enum"
    INT = "int"
    QUERY_TEXT = "query_text"
    TEXT = "text"
    BLOB_ID = "blob_id"


class ParamSpec(FrozenModel):
    kind: ParamKind
    max_len: int = Field(default=200, ge=0)
    required: bool = True
    effect_target: bool = False
    enum_values: tuple[str, ...] = ()
    allowed_origins: tuple[Origin, ...] = ()


class ToolSpec(FrozenModel):
    name: str
    tool_class: ToolClass
    params: Mapping[str, ParamSpec] = Field(default_factory=dict)
    subdir: str | None = None
    extensions: tuple[str, ...] = ()
    manifest_data: Mapping[str, str | int | bool | None] = Field(default_factory=dict)

    @property
    def manifest_hash(self) -> str:
        """Hash a stable JSON-compatible view of the pinned tool specification."""
        payload = {
            "name": self.name,
            "tool_class": self.tool_class.value,
            "params": {
                key: {
                    "kind": value.kind.value,
                    "max_len": value.max_len,
                    "required": value.required,
                    "effect_target": value.effect_target,
                    "enum_values": list(value.enum_values),
                    "allowed_origins": [origin.value for origin in value.allowed_origins],
                }
                for key, value in sorted(self.params.items())
            },
            "subdir": self.subdir,
            "extensions": list(self.extensions),
            "manifest_data": dict(sorted(self.manifest_data.items())),
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
        return sha256(canonical.encode("ascii")).hexdigest()


class Proposal(FrozenModel):
    call_id: str
    item_id: str
    phase: str
    tool: str
    params: Mapping[str, Labeled[object]] = Field(default_factory=dict)
    reserve: Mapping[str, int] = Field(default_factory=dict)
    optional: bool = False
    sends_private_text: bool = False


class DecisionAction(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    DEFER = "DEFER"
    HALT = "HALT"


class Decision(FrozenModel):
    action: DecisionAction
    rule_ids: tuple[str, ...]
    reason: str = Field(max_length=120)
    severity: str = Field(default="low", pattern="^(low|high)$")

    @field_validator("reason")
    @classmethod
    def _reason_is_short_ascii(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("decision reason must be ASCII")
        return value


class PolicyState(FrozenModel):
    item_calls: int = Field(default=0, ge=0)
    item_tokens: int = Field(default=0, ge=0)
    item_bytes: int = Field(default=0, ge=0)
    item_seconds: int = Field(default=0, ge=0)
    item_items: int = Field(default=0, ge=0)
    run_calls: int = Field(default=0, ge=0)
    run_tokens: int = Field(default=0, ge=0)
    run_bytes: int = Field(default=0, ge=0)
    run_seconds: int = Field(default=0, ge=0)
    run_items: int = Field(default=0, ge=0)
    daily_tokens_used: int = Field(default=0, ge=0)
    daily_tokens_cap: int = Field(default=200_000, ge=0)
    audit_ok: bool = True
    kill_requested: bool = False
    high_severity_denies: int = Field(default=0, ge=0)
