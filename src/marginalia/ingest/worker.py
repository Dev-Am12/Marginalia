"""Isolated parser worker; accepts a document type and one file path."""

from __future__ import annotations

import argparse
import json
import math
import time
from collections.abc import Sequence
from pathlib import Path

from marginalia.ingest.adapters.bibtex import adapt_bibtex
from marginalia.ingest.adapters.csvfile import adapt_csv
from marginalia.ingest.adapters.eml import adapt_eml
from marginalia.ingest.adapters.html import adapt_html
from marginalia.ingest.adapters.ics import adapt_ics
from marginalia.ingest.adapters.jsonfile import adapt_json
from marginalia.ingest.adapters.pdf import adapt_pdf
from marginalia.ingest.adapters.text import adapt_text
from marginalia.ingest.adapters.yamlfile import adapt_yaml
from marginalia.ingest.limits import MAX_FILE_BYTES

_ADAPTERS = {
    "text": lambda data, truncated: adapt_text(data, source_truncated=truncated),
    "markdown": lambda data, truncated: adapt_text(
        data, doc_type="markdown", source_truncated=truncated
    ),
    "vtt": lambda data, truncated: adapt_text(data, doc_type="vtt", source_truncated=truncated),
    "csv": lambda data, truncated: adapt_csv(data, source_truncated=truncated),
    "json": lambda data, truncated: adapt_json(data, source_truncated=truncated),
    "html": lambda data, truncated: adapt_html(data, source_truncated=truncated),
    "eml": lambda data, truncated: adapt_eml(data, source_truncated=truncated),
    "ics": lambda data, truncated: adapt_ics(data, source_truncated=truncated),
    "bibtex": lambda data, truncated: adapt_bibtex(data, source_truncated=truncated),
    "yaml": lambda data, truncated: adapt_yaml(data, source_truncated=truncated),
    "pdf": lambda data, truncated: adapt_pdf(data, source_truncated=truncated),
}


def parse_file(
    doc_type: str,
    path: Path,
    *,
    slow_delay_s: float = 0.0,
) -> dict[str, object]:
    if not math.isfinite(slow_delay_s) or slow_delay_s < 0 or slow_delay_s > 30.0:
        raise ValueError("slow_delay_s must be finite and between 0 and 30 seconds")
    adapter = _ADAPTERS.get(doc_type)
    if adapter is None:
        raise ValueError("unsupported document type")
    if slow_delay_s > 0:
        time.sleep(slow_delay_s)
    with Path(path).open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    source_truncated = len(data) > MAX_FILE_BYTES
    output = adapter(data[:MAX_FILE_BYTES], source_truncated)
    return output.model_dump(mode="json")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="marginalia.ingest.worker")
    parser.add_argument("doc_type", choices=tuple(_ADAPTERS))
    parser.add_argument("path", type=Path)
    parser.add_argument("--slow-delay-s", type=float, default=0.0)
    arguments = parser.parse_args(argv)
    result = parse_file(
        arguments.doc_type,
        arguments.path,
        slow_delay_s=arguments.slow_delay_s,
    )
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
