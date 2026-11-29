"""Trust-tier classification for workspace deadline sources."""

from __future__ import annotations

from collections.abc import Mapping

from marginalia.policy.mandate import Mandate
from marginalia.skills.deadlines.models import TrustTier

DEFAULT_TRUST_TIERS: dict[str, str] = {
    "T0": "deadlines.pinned.yaml",
    "T1": "workspace/official/",
    "T2": "workspace/institutional/",
    "T3": "workspace/notes/",
}

_TIER_RANK: dict[TrustTier, int] = {
    TrustTier.T0: 0,
    TrustTier.T1: 1,
    TrustTier.T2: 2,
    TrustTier.T3: 3,
}


def tier_rank(tier: TrustTier) -> int:
    """Return numeric precedence rank for a trust tier (0 = highest trust)."""
    return _TIER_RANK[tier]


def _normalize_relpath(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _matches_rule(normalized_path: str, rule_value: str) -> bool:
    rule = _normalize_relpath(rule_value).rstrip("/")
    if not rule:
        return False
    candidates = [normalized_path]
    if normalized_path.startswith("workspace/"):
        candidates.append(normalized_path[len("workspace/") :])
    else:
        candidates.append(f"workspace/{normalized_path}")
    for candidate in candidates:
        if candidate == rule or candidate.startswith(f"{rule}/"):
            return True
    if rule.startswith("workspace/"):
        stripped_rule = rule[len("workspace/") :]
        if normalized_path == stripped_rule or normalized_path.startswith(f"{stripped_rule}/"):
            return True
    return False


def classify_source_tier(
    relative_path: str,
    trust_tiers: Mapping[str, str] | None = None,
) -> TrustTier:
    """Classify a workspace source path into T0..T3 (defaults conservatively to T3)."""
    normalized = _normalize_relpath(relative_path)
    mapping = trust_tiers if trust_tiers is not None else DEFAULT_TRUST_TIERS
    for tier_name, tier in (
        ("T0", TrustTier.T0),
        ("T1", TrustTier.T1),
        ("T2", TrustTier.T2),
        ("T3", TrustTier.T3),
    ):
        rule = mapping.get(tier_name) or DEFAULT_TRUST_TIERS[tier_name]
        if _matches_rule(normalized, rule):
            return tier
    return TrustTier.T3


def tier_from_mandate(mandate: Mandate, relative_path: str) -> TrustTier:
    """Classify a workspace source path using ``mandate.trust_tiers``."""
    return classify_source_tier(relative_path, mandate.trust_tiers)
