"""Local response cache keyed by provider, model, prompt and normalized schema hashes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def cache_key(
    provider: str,
    model: str,
    messages: Sequence[Mapping[str, str]],
    schema: Mapping[str, object],
) -> str:
    """Hash request identity without storing prompt bodies in a key file."""
    return hashlib.sha256(
        _canonical(
            {
                "provider": provider,
                "model": model,
                "messages": list(messages),
                "schema": schema,
            }
        )
    ).hexdigest()


def _key_path(directory: Path, key: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("cache key must be a SHA-256 hex digest")
    return directory / f"{key}.json"


class LLMCache:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def get(self, key: str) -> dict[str, object] | None:
        path = _key_path(self.directory, key)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(value, dict):
            raise ValueError("cached LLM response must be an object")
        return value

    def put(self, key: str, response_fields: Mapping[str, object]) -> None:
        path = _key_path(self.directory, key)
        payload = _canonical(dict(response_fields))
        self._write_atomic(path, payload)

    def _write_atomic(self, path: Path, payload: bytes) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".llm-cache-", suffix=".tmp", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
