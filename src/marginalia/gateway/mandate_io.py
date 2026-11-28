"""Read and pin operator mandates without reading environment files."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from marginalia.policy.mandate import Mandate, mandate_hash


def load_mandate(path: Path) -> tuple[Mandate, str]:
    """Load YAML from the explicitly supplied path and return its validated hash."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("mandate root must be a mapping")
    mandate = Mandate.model_validate(raw)
    return mandate, mandate_hash(mandate)


def _is_loopback(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def effective_mandate(mandate: Mandate, env: Mapping[str, str]) -> tuple[Mandate, str]:
    """Merge the explicitly provided operator endpoint once and hash the result."""
    endpoint = env.get("LLM_BASE_URL", "").strip()
    if not endpoint:
        return mandate, mandate_hash(mandate)
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
        _ = parsed.port
    except ValueError as error:
        raise ValueError("invalid LLM_BASE_URL") from error
    if (
        host is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("LLM_BASE_URL must identify a host without credentials or query")
    if parsed.scheme == "https":
        pass
    elif parsed.scheme == "http" and mandate.llm.allow_insecure_loopback and _is_loopback(host):
        pass
    else:
        raise ValueError("LLM_BASE_URL must use HTTPS unless insecure loopback is enabled")
    endpoints = tuple(dict.fromkeys((*mandate.llm.endpoints, host.casefold())))
    effective_llm = mandate.llm.model_copy(update={"endpoints": endpoints})
    effective = mandate.model_copy(update={"llm": effective_llm})
    return effective, mandate_hash(effective)
