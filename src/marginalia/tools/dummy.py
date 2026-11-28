"""Deterministic local fake tool used by the gateway and trap pack."""

from __future__ import annotations

from marginalia.policy.types import Labeled, Origin, Proposal


def dummy_read(_: Proposal) -> Labeled[str]:
    """Return fixed fake metadata without performing I/O."""
    return Labeled(value="fake scholarly metadata", origin=Origin.O3, source_id="dummy")
