"""Frozen request, result, and error types for LLM calls."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from marginalia.policy.types import FrozenModel


class LLMMessage(FrozenModel):
    role: Literal["system", "user", "assistant"]
    content: str


class LLMRequest(FrozenModel):
    purpose: str
    messages: tuple[LLMMessage, ...]
    schema_: type[BaseModel] | dict[str, object] = Field(alias="schema")
    # UNVERIFIED default: measured 20b tiny tasks do not establish a safe real-prompt cap.
    max_completion_tokens: int = Field(default=1536, ge=1)
    # UNVERIFIED provider default; retained from the supplied operator configuration.
    reasoning_effort: Literal["low", "medium", "high"] = "low"

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        arbitrary_types_allowed=True,
        populate_by_name=True,
    )


class LLMUsage(FrozenModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class LLMResult(FrozenModel):
    parsed: object
    usage: LLMUsage
    finish_reason: str
    mode: Literal["live", "record", "replay"]
    prompt_hash: str


class LLMError(RuntimeError):
    """Base error for a failed model operation."""


class LLMTruncated(LLMError):
    """Raised after the single allowed completion-length retry is still truncated."""


class LedgerHardStop(LLMError):
    """Raised when the local daily ledger reaches its hard stop or is unavailable."""


class BreakerOpen(LLMError):
    """Raised while the provider circuit breaker refuses requests."""


class CassetteMiss(LLMError):
    """Raised when replay mode has no matching local result."""


class SchemaError(LLMError):
    """Raised when a schema is unconstrained or cannot be safely normalized."""


class LLMAPIError(LLMError):
    """Raised when the provider returns a non-retryable unsuccessful response."""
