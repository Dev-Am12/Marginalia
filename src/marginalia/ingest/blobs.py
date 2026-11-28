"""Create-only content-addressed storage for sanitized ingest text."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        if self.root.is_symlink():
            raise ValueError("blob directory cannot be a symlink")
        self.root.mkdir(parents=True, exist_ok=True)
        self.root = self.root.resolve(strict=True)

    def put(self, text: str) -> tuple[str, str]:
        payload = text.encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        target = self.root / f"{digest}.txt"
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise OSError("existing blob does not match its content address")
            return digest, digest
        descriptor, name = tempfile.mkstemp(prefix=".blob-", suffix=".tmp", dir=self.root)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                written = stream.write(payload)
                if written != len(payload):
                    raise OSError("short blob write")
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise OSError("existing blob does not match its content address") from None
            return digest, digest
        finally:
            temporary.unlink(missing_ok=True)
