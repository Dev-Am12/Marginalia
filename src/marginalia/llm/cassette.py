"""Labeled local replay cassettes containing response fields only, never HTTP headers."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from datetime import date
from pathlib import Path

from .cache import _canonical, _key_path


class CassetteStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def write(
        self,
        *,
        prompt_hash: str,
        provider: str,
        model: str,
        recorded_on: date,
        parsed: object,
        usage: Mapping[str, int],
        finish_reason: str,
    ) -> None:
        record = {
            "label": "Marginalia replay cassette",
            "provider": provider,
            "model": model,
            "date": recorded_on.isoformat(),
            "prompt_hash": prompt_hash,
            "parsed": parsed,
            "usage": dict(usage),
            "finish_reason": finish_reason,
        }
        path = _key_path(self.directory, prompt_hash)
        payload = _canonical(record)
        self.directory.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".cassette-", suffix=".tmp", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def read(self, prompt_hash: str) -> dict[str, object] | None:
        path = _key_path(self.directory, prompt_hash)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(value, dict) or value.get("prompt_hash") != prompt_hash:
            raise ValueError("cassette does not match its prompt hash")
        return value

    def missing_hashes(self, prompt_hashes: Iterable[str]) -> list[str]:
        return missing_cassette_hashes(prompt_hashes, self.directory)


def missing_cassette_hashes(prompt_hashes: Iterable[str], directory: Path) -> list[str]:
    """Pure query helper for a future cassette-check command."""
    missing = []
    for prompt_hash in prompt_hashes:
        if not re.fullmatch(r"[0-9a-f]{64}", prompt_hash):
            raise ValueError("prompt hash must be a SHA-256 hex digest")
        if not _key_path(Path(directory), prompt_hash).is_file():
            missing.append(prompt_hash)
    return sorted(set(missing))
