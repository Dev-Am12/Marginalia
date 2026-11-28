"""CSV adapter that reports formula-looking cells without evaluating them."""

from __future__ import annotations

import csv
import io

from marginalia.ingest.limits import MAX_CSV_ROWS
from marginalia.ingest.models import AdapterOutput, Finding
from marginalia.ingest.sanitize import decode_utf8

from . import make_output


def adapt_csv(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    text, decode_finding = decode_utf8(data)
    rows: list[list[str]] = []
    findings: list[Finding] = []
    if decode_finding is not None:
        findings.append(decode_finding)
    truncated = source_truncated
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        for row_number, row in enumerate(reader, start=1):
            if row_number > MAX_CSV_ROWS:
                truncated = True
                findings.append(
                    Finding(
                        kind="CSV_ROW_LIMIT",
                        severity="medium",
                        detail="CSV input was shortened to the row limit",
                        span=(row_number, 0),
                    )
                )
                break
            rows.append(row)
            for column_number, cell in enumerate(row, start=1):
                if cell.startswith(("=", "+", "-", "@")):
                    findings.append(
                        Finding(
                            kind="CSV_FORMULA_CELL",
                            severity="medium",
                            detail="Cell begins with a spreadsheet formula marker",
                            span=(row_number, column_number),
                        )
                    )
    except csv.Error:
        findings.append(
            Finding(kind="CSV_PARSE_ERROR", severity="low", detail="CSV row could not be parsed")
        )
    if source_truncated:
        findings.append(
            Finding(
                kind="FILE_BYTES_LIMIT",
                severity="medium",
                detail="Input was shortened to the file byte limit",
            )
        )
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerows(rows)
    return make_output(
        "csv",
        output.getvalue(),
        findings=findings,
        truncated=truncated,
        stats={"csv_rows": len(rows)},
    )
