"""Gateway-called workspace reader backed by the isolated ingest worker."""

from __future__ import annotations

import asyncio
from pathlib import Path

from marginalia.audit.log import AuditLog, EventKind
from marginalia.control.killswitch import KillSwitch
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.models import Finding, IngestResult, UntrustedText
from marginalia.ingest.runner import IngestError, IngestRunner
from marginalia.policy.types import Proposal

_DOC_TYPES = {
    ".txt": "text",
    ".md": "markdown",
    ".vtt": "vtt",
    ".csv": "csv",
    ".json": "json",
    ".html": "html",
    ".htm": "html",
    ".eml": "eml",
    ".ics": "ics",
    ".bib": "bibtex",
    ".bibtex": "bibtex",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".pdf": "pdf",
}


class IngestTool:
    def __init__(
        self,
        workspace_root: Path,
        blob_store: BlobStore,
        audit: AuditLog,
        kill_switch: KillSwitch,
    ) -> None:
        self.runner = IngestRunner(workspace_root, blob_store, kill_switch)
        self.audit = audit
        self.blob_store = blob_store

    async def __call__(self, proposal: Proposal) -> IngestResult:
        labeled_path = proposal.params.get("path")
        path = labeled_path.value if labeled_path is not None else None
        if not isinstance(path, str):
            raise IngestError("WORKSPACE_PATH_INVALID")
        doc_type = _DOC_TYPES.get(Path(path).suffix.casefold())
        if doc_type is None:
            raise IngestError("WORKSPACE_PATH_INVALID")
        try:
            return await asyncio.to_thread(self.runner.run, path, doc_type)
        except IngestError as error:
            blob_id, digest = self.blob_store.put("")
            await self.audit.append_async(
                EventKind.NOTE,
                {
                    "kind": "INGEST_QUARANTINE",
                    "error": error.code,
                },
            )
            return IngestResult(
                blob_id=blob_id,
                sha256=digest,
                doc_type=doc_type,
                text=UntrustedText(value=""),
                findings=(
                    Finding(
                        kind=error.code,
                        severity="high",
                        detail="Ingest source was quarantined after a worker or storage failure",
                    ),
                ),
                truncated=True,
                stats={"worker_error": 1},
            )
