"""Rate, ledger, breaker, cache, and cassette tests use synthetic local data."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from marginalia.llm.breaker import BreakerState, CircuitBreaker
from marginalia.llm.cache import LLMCache, cache_key
from marginalia.llm.cassette import CassetteStore, missing_cassette_hashes
from marginalia.llm.ledger import TokenLedger
from marginalia.llm.limiter import RateLimiter
from marginalia.llm.types import BreakerOpen, LedgerHardStop


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


def test_token_ledger_is_per_model_day_and_applies_soft_hard_stops(tmp_path: Path) -> None:
    clock = MutableClock(datetime(2026, 11, 29, 3, 0, tzinfo=UTC))
    ledger_path = tmp_path / "state" / "ledger.json"
    ledger = TokenLedger(
        ledger_path,
        daily_token_cap=100,
        soft_stop=0.8,
        hard_stop=0.95,
        reset_hour_utc=4,
        clock=clock,
    )

    assert ledger.record("model-a", 80) == 80
    assert ledger.soft_stop_reached("model-a")
    assert ledger.used("model-b") == 0
    assert json.loads(ledger_path.read_text(encoding="utf-8"))["models"]["model-a"] == {
        "2026-11-28": 80
    }
    ledger.record("model-a", 15)
    with pytest.raises(LedgerHardStop):
        ledger.ensure_below_hard_stop("model-a")

    clock.value = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    assert ledger.used("model-a") == 0


def test_token_ledger_fails_closed_when_storage_is_unavailable(tmp_path: Path) -> None:
    ledger = TokenLedger(tmp_path / "ledger.json", tool_available=False)
    with pytest.raises(LedgerHardStop, match="unavailable"):
        ledger.ensure_below_hard_stop("model")


def test_token_ledger_write_error_marks_storage_unavailable(tmp_path: Path) -> None:
    blocked_parent = tmp_path / "not-a-directory"
    blocked_parent.write_text("synthetic blocker", encoding="utf-8")
    ledger = TokenLedger(blocked_parent / "ledger.json")

    with pytest.raises(LedgerHardStop, match="cannot be written"):
        ledger.record("model", 1)

    assert not ledger.available
    with pytest.raises(LedgerHardStop, match="unavailable"):
        ledger.ensure_below_hard_stop("model")


def test_rate_limiter_waits_in_cancellable_five_second_slices_and_updates_headers() -> None:
    now = [0.0]
    waits: list[float] = []
    callbacks: list[str] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(
        requests_per_minute=60,
        tokens_per_minute=1,
        monotonic=lambda: now[0],
        sleep=fake_sleep,
        on_wait=lambda: callbacks.append("beat"),
    )

    async def exercise() -> None:
        await limiter.acquire(1)
        await limiter.acquire(1)

    asyncio.run(exercise())
    assert waits == pytest.approx([5.0] * 12)
    assert callbacks == ["beat"] * 12

    limiter.update(
        {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-remaining-tokens": "7000",
        }
    )
    assert limiter._requests.capacity == 60.0
    assert limiter._tokens.capacity == 8000.0
    assert limiter._tokens.tokens == 7000.0


def test_breaker_opens_then_allows_one_half_open_probe() -> None:
    now = [10.0]
    breaker = CircuitBreaker(
        failure_threshold=2,
        reset_after_s=5,
        monotonic=lambda: now[0],
    )
    breaker.failure()
    breaker.failure()
    assert breaker.state is BreakerState.OPEN
    with pytest.raises(BreakerOpen):
        breaker.before_call()

    now[0] += 5
    breaker.before_call()
    assert breaker.state is BreakerState.HALF_OPEN
    with pytest.raises(BreakerOpen):
        breaker.before_call()
    breaker.success()
    assert breaker.state is BreakerState.CLOSED


def test_invalid_rate_headers_leave_bucket_limits_unchanged() -> None:
    limiter = RateLimiter(requests_per_minute=30, tokens_per_minute=8_000)
    before = (
        limiter._requests.capacity,
        limiter._tokens.capacity,
        limiter._tokens.tokens,
    )

    limiter.update(
        {
            "x-ratelimit-limit-rpm": "invalid",
            "x-ratelimit-limit-tokens": "invalid",
            "x-ratelimit-remaining-tokens": "invalid",
        }
    )

    assert (
        limiter._requests.capacity,
        limiter._tokens.capacity,
        limiter._tokens.tokens,
    ) == before


def test_cache_and_cassette_store_response_fields_without_headers_or_prompt(tmp_path: Path) -> None:
    messages = ({"role": "user", "content": "private synthetic prompt"},)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    key = cache_key("groq", "model-a", messages, schema)
    cache = LLMCache(tmp_path / "cache")
    cache.put(key, {"parsed": {"ok": True}, "usage": {"total_tokens": 3}})
    assert cache.get(key) == {"parsed": {"ok": True}, "usage": {"total_tokens": 3}}

    fake_auth = "Bearer fake_" + "auth_value"
    cassettes = CassetteStore(tmp_path / "cassettes")
    cassettes.write(
        prompt_hash=key,
        provider="groq",
        model="model-a",
        recorded_on=datetime(2026, 11, 29, tzinfo=UTC).date(),
        parsed={"ok": True},
        usage={"total_tokens": 3},
        finish_reason="stop",
    )
    path = tmp_path / "cassettes" / f"{key}.json"
    recorded = path.read_text(encoding="utf-8")
    assert "Marginalia replay cassette" in recorded
    assert "Authorization" not in recorded
    assert fake_auth not in recorded
    assert "private synthetic prompt" not in recorded
    assert cassettes.read(key) is not None
    missing = "0" * 64
    assert missing_cassette_hashes([key, missing], tmp_path / "cassettes") == [missing]
