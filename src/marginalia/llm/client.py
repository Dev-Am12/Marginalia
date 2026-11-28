"""Serialized async JSON calls with budget, ledger, cache, cassette, and breaker guards."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError

from marginalia.clock import Clock, SystemClock
from marginalia.gateway.budget import BudgetTracker
from marginalia.policy.mandate import Mandate

from .breaker import CircuitBreaker
from .cache import LLMCache, cache_key
from .cassette import CassetteStore
from .groq import DEFAULT_PROVIDER, GroqClient
from .ledger import TokenLedger
from .limiter import RateLimiter
from .schema import strict_schema
from .types import (
    CassetteMiss,
    LLMAPIError,
    LLMRequest,
    LLMResult,
    LLMTruncated,
    LLMUsage,
)

# UNVERIFIED provider-call defaults; the supplied real probe was only a tiny 20b task.
DEFAULT_TEMPERATURE = 0
DEFAULT_REASONING_EFFORT = "low"
DEFAULT_INCLUDE_REASONING = False
# UNVERIFIED retry ceiling; only one doubled-cap retry is permitted.
DEFAULT_MAX_COMPLETION_TOKENS_CAP = 4096
MAX_INPUT_ESTIMATE = 3_000
# UNVERIFIED: the supplied design caps a request at about 3,000 input tokens.
MAX_HTTP_RETRIES = 2

AsyncSleep = Callable[[float], Awaitable[None]]


def _json_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    raise TypeError("response value is not JSON serializable")


def _usage(payload: object) -> LLMUsage:
    if not isinstance(payload, dict):
        return LLMUsage()
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return LLMUsage()
    return LLMUsage(
        prompt_tokens=_nonnegative_int(usage.get("prompt_tokens")),
        completion_tokens=_nonnegative_int(usage.get("completion_tokens")),
        total_tokens=_nonnegative_int(usage.get("total_tokens")),
    )


def _nonnegative_int(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _finish_reason(payload: object) -> str:
    if isinstance(payload, dict):
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            finish = choices[0].get("finish_reason")
            if isinstance(finish, str):
                return finish
    return "unknown"


def _content(payload: object) -> str:
    if isinstance(payload, dict):
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
    raise LLMAPIError("provider response omitted message content")


def _retry_after(value: str | None, clock: Clock) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        from email.utils import parsedate_to_datetime

        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0.0, (retry_at - clock.now()).total_seconds())


class LLMClient:
    def __init__(
        self,
        mandate: Mandate,
        budget: BudgetTracker,
        item_id: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        mode: Literal["live", "record", "replay"] = "replay",
        transport: httpx.AsyncBaseTransport | None = None,
        cache_dir: Path | None = None,
        cassette_dir: Path | None = None,
        ledger: TokenLedger | None = None,
        limiter: RateLimiter | None = None,
        breaker: CircuitBreaker | None = None,
        on_wait: Callable[[], object | Awaitable[object]] | None = None,
        clock: Clock | None = None,
        sleep: AsyncSleep = asyncio.sleep,
        max_completion_tokens_cap: int = DEFAULT_MAX_COMPLETION_TOKENS_CAP,
    ) -> None:
        if mode not in {"live", "record", "replay"}:
            raise ValueError("unknown LLM mode")
        if max_completion_tokens_cap < 1:
            raise ValueError("completion token cap must be positive")
        self.mandate = mandate
        self.budget = budget
        self.item_id = item_id
        selected_model = model or mandate.llm.primary
        if selected_model not in {mandate.llm.primary, mandate.llm.dev}:
            raise ValueError("model must be selected from the effective mandate")
        self.model = selected_model
        # UNVERIFIED run/item ceilings are read from the supplied mandate values.
        self.mode: Literal["live", "record", "replay"] = mode
        self.clock = clock or SystemClock()
        self.sleep = sleep
        self.max_completion_tokens_cap = max_completion_tokens_cap
        state_path = Path(mandate.paths.state)
        self.cache = LLMCache(cache_dir or state_path / "llm-cache")
        self.cassettes = CassetteStore(cassette_dir or state_path / "cassettes")
        self.ledger = ledger or TokenLedger(
            state_path / "ledger.json",
            daily_token_cap=mandate.llm.daily_token_cap,
            soft_stop=mandate.llm.soft_stop,
            hard_stop=mandate.llm.hard_stop,
            clock=self.clock,
        )
        self.limiter = limiter or RateLimiter(on_wait=on_wait)
        self.breaker = breaker or CircuitBreaker()
        self._semaphore = asyncio.Semaphore(1)
        self._groq = (
            None
            if mode == "replay"
            else GroqClient(mandate, api_key or "", base_url=base_url, transport=transport)
        )

    async def aclose(self) -> None:
        if self._groq is not None:
            await self._groq.aclose()

    async def __aenter__(self) -> LLMClient:
        return self

    async def __aexit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        await self.aclose()
        return False

    def _request_schema(self, request: LLMRequest) -> dict[str, object]:
        return strict_schema(request.schema_)

    def _prompt_hash(self, request: LLMRequest, schema: dict[str, object]) -> str:
        messages = [
            {"role": message.role, "content": message.content} for message in request.messages
        ]
        return cache_key(DEFAULT_PROVIDER, self._model, messages, schema)

    @property
    def _model(self) -> str:
        return self.model

    def _from_fields(
        self, fields: Mapping[str, object], schema: object, prompt_hash: str
    ) -> LLMResult:
        parsed = fields.get("parsed")
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            try:
                parsed = schema.model_validate(parsed)
            except ValidationError as error:
                raise LLMAPIError("cached response failed schema validation") from error
        usage_value = fields.get("usage")
        usage = (
            LLMUsage.model_validate(usage_value) if isinstance(usage_value, dict) else LLMUsage()
        )
        finish_reason = fields.get("finish_reason")
        if not isinstance(finish_reason, str):
            finish_reason = "unknown"
        return LLMResult(
            parsed=parsed,
            usage=usage,
            finish_reason=finish_reason,
            mode=self.mode,
            prompt_hash=prompt_hash,
        )

    def _stored_fields(self, result: LLMResult) -> dict[str, object]:
        return {
            "parsed": _json_value(result.parsed),
            "usage": result.usage.model_dump(mode="json"),
            "finish_reason": result.finish_reason,
        }

    async def complete_json(self, request: LLMRequest) -> LLMResult:
        async with self._semaphore:
            schema = self._request_schema(request)
            messages = [
                {"role": message.role, "content": message.content} for message in request.messages
            ]
            prompt_hash = self._prompt_hash(request, schema)
            cached = await asyncio.to_thread(self.cache.get, prompt_hash)
            if cached is not None:
                return self._from_fields(cached, request.schema_, prompt_hash)
            if self.mode == "replay":
                cassette = await asyncio.to_thread(self.cassettes.read, prompt_hash)
                if cassette is None:
                    raise CassetteMiss("no matching replay cassette")
                return self._from_fields(cassette, request.schema_, prompt_hash)

            response, parsed, finish_reason = await self._complete_remote(
                request,
                messages,
                schema,
            )
            usage = _usage(response)
            if usage.total_tokens == 0:
                charged_tokens = response.extensions.get("marginalia.charged_tokens")
                if type(charged_tokens) is int and charged_tokens >= 0:
                    usage = LLMUsage(total_tokens=charged_tokens)
            fields = {
                "parsed": _json_value(parsed),
                "usage": usage.model_dump(mode="json"),
                "finish_reason": finish_reason,
            }
            await asyncio.to_thread(self.cache.put, prompt_hash, fields)
            if self.mode == "record":
                await asyncio.to_thread(
                    self.cassettes.write,
                    prompt_hash=prompt_hash,
                    provider=DEFAULT_PROVIDER,
                    model=self._model,
                    recorded_on=self.clock.now().date(),
                    parsed=fields["parsed"],
                    usage=fields["usage"],
                    finish_reason=finish_reason,
                )
            return self._from_fields(fields, request.schema_, prompt_hash)

    async def _complete_remote(
        self,
        request: LLMRequest,
        messages: list[dict[str, str]],
        schema: dict[str, object],
    ) -> tuple[httpx.Response, object, str]:
        if self._groq is None:
            raise CassetteMiss("live transport is unavailable in replay mode")
        repair_used = False
        length_retry_used = False
        strict_mode = True
        completion_cap = request.max_completion_tokens
        if completion_cap > self.max_completion_tokens_cap:
            raise ValueError("requested completion cap exceeds the configured maximum")
        while True:
            serialized = json.dumps(
                {"messages": messages, "schema": schema},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            # Conservative rough estimate: four UTF-8 bytes per token.
            input_estimate = (len(serialized.encode("utf-8")) + 3) // 4
            input_limit = min(self.mandate.llm.max_input_tokens_per_call, MAX_INPUT_ESTIMATE)
            if input_estimate > input_limit:
                raise ValueError("request exceeds the mandate input-token estimate")
            payload = self._payload(request, messages, schema, completion_cap, strict_mode)
            response = await self._post_with_retries(
                payload,
                input_estimate,
                completion_cap,
            )
            if strict_mode and self._strict_not_supported(response):
                strict_mode = False
                continue
            if response.status_code >= 400:
                raise LLMAPIError(f"provider returned HTTP {response.status_code}")
            body = response.json()
            finish_reason = _finish_reason(body)
            if finish_reason == "length":
                next_cap = min(completion_cap * 2, self.max_completion_tokens_cap)
                if not length_retry_used and next_cap > completion_cap:
                    length_retry_used = True
                    completion_cap = next_cap
                    continue
                raise LLMTruncated("completion remained truncated after one larger-cap retry")
            content = _content(body)
            try:
                parsed = json.loads(content)
                parsed = self._validate(parsed, request.schema_)
            except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as error:
                if repair_used:
                    raise LLMAPIError("response failed JSON or Pydantic validation") from error
                repair_used = True
                messages = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": (
                            "Repair the prior response to match the required JSON schema. "
                            "Return JSON only."
                        ),
                    },
                ]
                continue
            return response, parsed, finish_reason

    @staticmethod
    def _validate(parsed: object, schema: object) -> object:
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            return schema.model_validate(parsed)
        if isinstance(schema, dict):
            return parsed
        raise TypeError("request schema is not a Pydantic model")

    @staticmethod
    def _strict_not_supported(response: httpx.Response) -> bool:
        if response.status_code not in {400, 422}:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message", "") if isinstance(error, dict) else ""
        if not isinstance(message, str):
            return False
        return bool(
            re.search(r"json.?schema|structured output|response_format|strict", message, re.I)
        )

    def _payload(
        self,
        request: LLMRequest,
        messages: list[dict[str, str]],
        schema: dict[str, object],
        completion_cap: int,
        strict_mode: bool,
    ) -> dict[str, object]:
        response_format: dict[str, object]
        if strict_mode:
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": "marginalia_response", "strict": True, "schema": schema},
            }
        else:
            response_format = {"type": "json_object"}
        return {
            "model": self._model,
            "messages": messages,
            "response_format": response_format,
            "temperature": DEFAULT_TEMPERATURE,
            "reasoning_effort": request.reasoning_effort or DEFAULT_REASONING_EFFORT,
            "include_reasoning": DEFAULT_INCLUDE_REASONING,
            "max_completion_tokens": completion_cap,
        }

    async def _post_with_retries(
        self,
        payload: dict[str, object],
        input_estimate: int,
        completion_cap: int,
    ) -> httpx.Response:
        if self._groq is None:
            raise CassetteMiss("live transport is unavailable in replay mode")
        for attempt in range(MAX_HTTP_RETRIES + 1):
            self.breaker.before_call()
            token_reserve = self.mandate.llm.max_input_tokens_per_call + completion_cap
            await asyncio.to_thread(
                self.ledger.ensure_below_hard_stop,
                self._model,
                token_reserve,
            )
            try:
                response = await self._budgeted_post(payload, input_estimate, completion_cap)
            except httpx.HTTPError:
                self.breaker.failure()
                if attempt == MAX_HTTP_RETRIES:
                    raise
                await self.sleep(min(0.5 * (2**attempt), 2.0))
                continue
            self.limiter.update(response.headers)
            if response.status_code == 429 or response.status_code >= 500:
                if response.status_code >= 500:
                    self.breaker.failure()
                if attempt == MAX_HTTP_RETRIES:
                    return response
                delay = _retry_after(response.headers.get("retry-after"), self.clock)
                await self.sleep(delay if delay is not None else min(0.5 * (2**attempt), 2.0))
                continue
            self.breaker.success()
            return response
        raise LLMAPIError("provider retry loop ended unexpectedly")

    async def _budgeted_post(
        self,
        payload: dict[str, object],
        input_estimate: int,
        completion_cap: int,
    ) -> httpx.Response:
        if self._groq is None:
            raise CassetteMiss("live transport is unavailable in replay mode")
        reserved_tokens = self.mandate.llm.max_input_tokens_per_call + completion_cap
        lease = self.budget.reserve(self.item_id, {"tokens": reserved_tokens})
        try:
            await self.limiter.acquire(reserved_tokens)
            response = await self._groq.post(payload)
            body: object
            try:
                body = response.json()
            except ValueError:
                body = None
            usage = _usage(body)
            actual_tokens = usage.total_tokens or reserved_tokens
            charged_tokens = min(actual_tokens, reserved_tokens)
            lease.commit({"tokens": charged_tokens})
            await asyncio.to_thread(self.ledger.record, self._model, charged_tokens)
            response.extensions["marginalia.charged_tokens"] = charged_tokens
            return response
        except BaseException:
            lease.release()
            raise
