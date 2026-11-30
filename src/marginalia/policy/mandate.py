"""Typed, immutable mandate models and canonical hashing helpers."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Literal

from pydantic import Field

from .types import FrozenModel


class Paths(FrozenModel):
    workspace: str
    staging: str
    state: str


class TermWindow(FrozenModel):
    start: date
    end: date


class Privacy(FrozenModel):
    remote_llm_private_text: Literal["identifiers", "allow", "deny"]


class Egress(FrozenModel):
    https_only: bool
    max_redirect_hops: int = Field(ge=0)
    hosts: tuple[str, ...]


class LLM(FrozenModel):
    primary: str
    dev: str
    daily_token_cap: int = Field(ge=0)
    soft_stop: float = Field(ge=0, le=1)
    hard_stop: float = Field(ge=0, le=1)
    reasoning_effort: str
    llm_semaphore: int = Field(ge=1)
    max_input_tokens_per_call: int = Field(ge=0)
    max_completion_tokens: int = Field(ge=0)
    endpoints: tuple[str, ...]
    allow_insecure_loopback: bool


class Budget(FrozenModel):
    llm_calls: int = Field(ge=0)
    tokens: int = Field(ge=0)
    bytes_fetched: int = Field(ge=0)
    seconds: int = Field(ge=0)
    items: int = Field(default=1, ge=0)
    max_resolve_attempts: int | None = Field(default=None, ge=0)
    max_acquire_attempts: int | None = Field(default=None, ge=0)


class Budgets(FrozenModel):
    run: Budget
    item: Budget


class Kill(FrozenModel):
    stop_file: str
    latch: str
    stop_poll_ms: int = Field(ge=1)
    hard_kill_after_s: float = Field(gt=0)
    heartbeat_file: str
    heartbeat_s: int = Field(ge=1)
    rate_wait_beat_s: int = Field(ge=1)
    wedge_s: int = Field(gt=0)
    stall_s: int = Field(gt=0)
    policy_storm_k: int = Field(ge=1)


class Testing(FrozenModel):
    simulate_slow_parser: bool
    simulate_slow_fetch: bool
    slow_parser_delay_s: float = Field(default=2.0, ge=0, le=30)


class Loop(FrozenModel):
    max_concurrent_items: int = Field(ge=1)


class Tools(FrozenModel):
    read: tuple[str, ...]
    stage_write: tuple[str, ...]
    reader: tuple[str, ...]
    control: tuple[str, ...]
    destructive_denied: tuple[str, ...]


class EffortHours(FrozenModel):
    assignment: int = Field(default=6, ge=0, le=1000)
    practical: int = Field(default=4, ge=0, le=1000)
    report: int = Field(default=8, ge=0, le=1000)
    presentation: int = Field(default=5, ge=0, le=1000)
    exam: int = Field(default=10, ge=0, le=1000)
    other: int = Field(default=3, ge=0, le=1000)


class Schedule(FrozenModel):
    effort_hours: EffortHours = Field(default_factory=EffortHours)
    study_hours_per_day: int = Field(default=3, ge=1, le=24)
    verify_lead_days: int = Field(default=2, ge=0, le=365)
    max_ics_events: int = Field(default=200, ge=1, le=2000)


class Mandate(FrozenModel):
    version: Literal[1]
    paths: Paths
    term_window: TermWindow
    privacy: Privacy
    egress: Egress
    llm: LLM
    budgets: Budgets
    kill: Kill
    testing: Testing
    loop: Loop
    tools: Tools
    trust_tiers: dict[str, str]
    schedule: Schedule = Field(default_factory=Schedule)

    def canonical_json(self) -> bytes:
        """Return the stable canonical representation of this validated mandate."""
        payload = self.model_dump(mode="json")
        return canonical_json(_normalize_ratios(payload))

    def hash(self) -> str:
        """Return the stable SHA-256 hash of this validated mandate."""
        return hashlib.sha256(self.canonical_json()).hexdigest()


def _validate_json_value(value: object) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        raise TypeError("canonical JSON does not permit floats")
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item)
        return
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("canonical JSON object keys must be strings")
        for item in value.values():
            _validate_json_value(item)
        return
    raise TypeError("unsupported canonical JSON value")


def canonical_json(value: object) -> bytes:
    """Serialize the restricted JSON value set with stable ASCII encoding."""
    _validate_json_value(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def mandate_hash(mandate: Mandate) -> str:
    """Return the stable SHA-256 hash of a validated mandate."""
    return mandate.hash()


def _normalize_ratios(value: object) -> object:
    if isinstance(value, float):
        return format(value, ".15g")
    if isinstance(value, list):
        return [_normalize_ratios(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_ratios(item) for key, item in value.items()}
    return value
