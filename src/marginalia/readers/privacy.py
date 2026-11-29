"""Client-side redaction helpers for remote LLM calls.

SAFETY: Masking emails, phone-like numbers, and student-ID-like digit runs, and
swapping scholarly identifiers reduces direct PII/identifier leakage, but
draft prose still goes to the provider.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from marginalia.policy.types import FrozenModel

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(
    r"(?<![A-Za-z0-9./-])(?:"
    r"\+\d{1,3}(?:[\s.-]?\(?\d{1,4}\)?){2,4}"
    r"|\(\d{3}\)[\s.-]?\d{3}[\s.-]?\d{4}"
    r"|\b\d{3}[\s.-]\d{3}[\s.-]\d{4}"
    r")(?![A-Za-z0-9./-])"
)
_STUDENT_ID = re.compile(r"(?<![0-9./-])\b\d{7,12}\b(?![0-9./-])")

_URL = re.compile(r"https?://[^\s<>()\"'\]]+", re.IGNORECASE)
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b", re.IGNORECASE)
_ARXIV = re.compile(
    r"\b(?:arXiv:)?(?:\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+/\d{7}(?:v\d+)?)\b",
    re.IGNORECASE,
)


class IdentifierRedaction(FrozenModel):
    """Redacted text plus an in-memory round-trip map for swapped identifiers."""

    text: str
    token_map: dict[str, str]


def mask_personal(text: str) -> str:
    """Mask emails, phone-like numbers, and student-ID-like digit runs.

    SAFETY: Draft prose still goes to the provider.
    """
    masked = _EMAIL.sub("[REDACTED_EMAIL]", text)
    masked = _PHONE.sub("[REDACTED_PHONE]", masked)
    return _STUDENT_ID.sub("[REDACTED_ID]", masked)


def redact_identifiers(text: str) -> IdentifierRedaction:
    """Swap URLs, DOIs, and arXiv IDs for safe tokens, keeping the round-trip map in memory.

    SAFETY: Draft prose still goes to the provider.
    """
    reverse_map: dict[str, str] = {}
    token_map: dict[str, str] = {}
    counters = {"URL": 0, "DOI": 0, "ARXIV": 0}

    def _swap(prefix: str, value: str) -> str:
        existing = reverse_map.get(value)
        if existing is not None:
            return existing
        counters[prefix] += 1
        token = f"__MARG_{prefix}_{counters[prefix]}__"
        reverse_map[value] = token
        token_map[token] = value
        return token

    swapped = _URL.sub(lambda match: _swap("URL", match.group(0)), text)
    swapped = _DOI.sub(lambda match: _swap("DOI", match.group(0)), swapped)
    swapped = _ARXIV.sub(lambda match: _swap("ARXIV", match.group(0)), swapped)
    return IdentifierRedaction(text=swapped, token_map=token_map)


def restore_identifiers(text: str, token_map: Mapping[str, str]) -> str:
    """Restore tokenized identifiers using the in-memory round-trip map."""
    restored = text
    for token, original in token_map.items():
        restored = restored.replace(token, original)
    return restored


def prepare_remote_text(
    text: str,
    mode: Literal["allow", "identifiers", "deny"],
) -> IdentifierRedaction:
    """Prepare private text according to mandate.privacy.remote_llm_private_text.

    SAFETY: Draft prose still goes to the provider in ``identifiers`` and ``allow`` modes.
    """
    if mode == "deny":
        raise PermissionError("remote LLM private text is denied by mandate")
    if mode == "identifiers":
        redacted = redact_identifiers(text)
        return IdentifierRedaction(text=mask_personal(redacted.text), token_map=redacted.token_map)
    if mode == "allow":
        return IdentifierRedaction(text=text, token_map={})
    raise ValueError(f"unsupported privacy mode: {mode}")
