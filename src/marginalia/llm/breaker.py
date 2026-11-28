"""A small injected-clock circuit breaker for provider failures."""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from .types import BreakerOpen


class BreakerState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        reset_after_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1 or reset_after_s <= 0:
            raise ValueError("invalid circuit breaker limits")
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self._monotonic = monotonic
        self.state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False

    def before_call(self) -> None:
        if self.state is BreakerState.OPEN:
            if self._monotonic() - self._opened_at < self.reset_after_s:
                raise BreakerOpen("provider circuit is open")
            self.state = BreakerState.HALF_OPEN
            self._probe_in_flight = False
        if self.state is BreakerState.HALF_OPEN:
            if self._probe_in_flight:
                raise BreakerOpen("provider half-open probe is already running")
            self._probe_in_flight = True

    def success(self) -> None:
        self.state = BreakerState.CLOSED
        self._failures = 0
        self._probe_in_flight = False

    def failure(self) -> None:
        self._failures += 1
        self._probe_in_flight = False
        if self.state is BreakerState.HALF_OPEN or self._failures >= self.failure_threshold:
            self.state = BreakerState.OPEN
            self._opened_at = self._monotonic()
