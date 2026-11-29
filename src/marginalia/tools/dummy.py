"""Deterministic local fake tools used by the gateway, trap pack, and kill torture."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Coroutine

from marginalia.policy.mandate import Mandate
from marginalia.policy.types import Labeled, Origin, Proposal


def dummy_read(_: Proposal) -> Labeled[str]:
    """Return fixed fake metadata without performing I/O."""
    return Labeled(value="fake scholarly metadata", origin=Origin.O3, source_id="dummy")


async def dummy_fetch(
    _: Proposal,
    *,
    simulate_slow_fetch: bool = False,
    delay_s: float = 1.5,
) -> Labeled[str]:
    """Return fake fetched text, sleeping only when the mandate testing hook is on."""
    if not math.isfinite(delay_s) or delay_s < 0 or delay_s > 30.0:
        raise ValueError("delay_s must be finite and between 0 and 30 seconds")
    if simulate_slow_fetch and delay_s > 0:
        await asyncio.sleep(delay_s)
    return Labeled(value="fake fetched fulltext", origin=Origin.O3, source_id="dummy_fetch")


def make_dummy_fetch(
    mandate: Mandate,
    *,
    delay_s: float = 1.5,
) -> Callable[[Proposal], Coroutine[object, object, Labeled[str]]]:
    """Build a dummy fetch callable gated strictly by ``mandate.testing.simulate_slow_fetch``."""
    slow = bool(mandate.testing.simulate_slow_fetch)

    async def _fetch(proposal: Proposal) -> Labeled[str]:
        return await dummy_fetch(proposal, simulate_slow_fetch=slow, delay_s=delay_s)

    return _fetch
