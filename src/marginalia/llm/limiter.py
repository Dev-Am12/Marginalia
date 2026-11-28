"""Cancellable request and token buckets updated from Groq rate-limit headers."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Mapping

# UNVERIFIED free-plan defaults: 30 requests/minute and 8,000 tokens/minute per model.
DEFAULT_REQUESTS_PER_MINUTE = 30
DEFAULT_TOKENS_PER_MINUTE = 8_000
# UNVERIFIED free-plan request/day default; provider headers report this separately from RPM.
DEFAULT_REQUESTS_PER_DAY = 1_000

WaitCallback = Callable[[], object | Awaitable[object]]
Sleep = Callable[[float], Awaitable[None]]


def _header_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


class _Bucket:
    def __init__(self, capacity: float, period_s: float, now: float) -> None:
        self.capacity = capacity
        self.period_s = period_s
        self.tokens = capacity
        self.updated_at = now

    def refill(self, now: float) -> None:
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.capacity / self.period_s)
        self.updated_at = now

    def wait_for(self, amount: float, now: float) -> float:
        self.refill(now)
        if amount > self.capacity:
            raise ValueError("request exceeds the configured token bucket capacity")
        missing = max(0.0, amount - self.tokens)
        return missing * self.period_s / self.capacity

    def take(self, amount: float, now: float) -> None:
        self.refill(now)
        self.tokens = max(0.0, self.tokens - amount)


class RateLimiter:
    def __init__(
        self,
        *,
        requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        tokens_per_minute: int = DEFAULT_TOKENS_PER_MINUTE,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        on_wait: WaitCallback | None = None,
    ) -> None:
        if requests_per_minute < 1 or tokens_per_minute < 1:
            raise ValueError("rate limits must be positive")
        self._monotonic = monotonic
        self._sleep = sleep
        self._on_wait = on_wait
        now = monotonic()
        self._requests = _Bucket(float(requests_per_minute), 60.0, now)
        self._tokens = _Bucket(float(tokens_per_minute), 60.0, now)
        self._lock = asyncio.Lock()

    async def acquire(self, token_estimate: int) -> None:
        if token_estimate < 0:
            raise ValueError("token estimate cannot be negative")
        async with self._lock:
            waited_since_callback = 0.0
            while True:
                now = self._monotonic()
                wait_s = max(
                    self._requests.wait_for(1.0, now),
                    self._tokens.wait_for(float(token_estimate), now),
                )
                if wait_s <= 0:
                    self._requests.take(1.0, now)
                    self._tokens.take(float(token_estimate), now)
                    return
                slice_s = min(5.0 - waited_since_callback, wait_s)
                await self._sleep(slice_s)
                waited_since_callback += slice_s
                if waited_since_callback >= 5.0 or wait_s <= slice_s:
                    await self._notify_wait()
                    waited_since_callback = 0.0

    async def _notify_wait(self) -> None:
        if self._on_wait is None:
            return
        result = self._on_wait()
        if inspect.isawaitable(result):
            await result

    def update(self, headers: Mapping[str, str]) -> None:
        normalized = {name.lower(): value for name, value in headers.items()}
        # Groq's limit-requests value is daily (1,000 in the supplied probe), not RPM.
        request_limit = _header_int(normalized.get("x-ratelimit-limit-rpm"))
        if request_limit is not None and request_limit > 0:
            self._requests.capacity = float(request_limit)
        token_limit = _header_int(normalized.get("x-ratelimit-limit-tokens"))
        if token_limit is not None and token_limit > 0:
            self._tokens.capacity = float(token_limit)
        remaining_tokens = _header_int(normalized.get("x-ratelimit-remaining-tokens"))
        if remaining_tokens is not None:
            self._tokens.tokens = min(self._tokens.capacity, float(remaining_tokens))
            self._tokens.updated_at = self._monotonic()
