"""Email adapter with header allowlisting and attachment metadata only."""

from __future__ import annotations

import hashlib
import json
from email import policy
from email.message import Message
from email.parser import BytesParser
from pathlib import PurePath, PureWindowsPath

from marginalia.ingest.models import AdapterOutput, Finding, TextSpan
from marginalia.ingest.sanitize import decode_utf8, sanitize_text

from . import make_output
from .html import adapt_html

_ALLOWED_HEADERS = ("From", "To", "Cc", "Subject", "Date", "Message-ID")


def _attachment_name(value: str | None) -> tuple[str, bool]:
    raw = value or "unnamed-attachment"
    sanitized = sanitize_text(raw).text
    windows_path = PureWindowsPath(sanitized)
    parts = PurePath(sanitized.replace("\\", "/")).parts
    traversal = (
        windows_path.drive != ""
        or sanitized.startswith(("/", "\\"))
        or any(part == ".." for part in parts)
    )
    return sanitized[:200], traversal


def _part_text(part: Message) -> str:
    get_content = getattr(part, "get_content", None)
    try:
        value = get_content() if callable(get_content) else None
    except (LookupError, UnicodeError):
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""
    if isinstance(value, str):
        return value
    return ""


def adapt_eml(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    message = BytesParser(policy=policy.default).parsebytes(data)
    findings: list[Finding] = []
    quarantined: list[TextSpan] = []
    header_lines: list[str] = []
    for header in _ALLOWED_HEADERS:
        for value in message.get_all(header, []):
            safe_value = sanitize_text(str(value)).text[:1_000]
            header_lines.append(f"{header}: {safe_value}")

    plain_body: str | None = None
    html_body: str | None = None
    attachments = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        if filename is not None or disposition == "attachment":
            safe_name, traversal = _attachment_name(filename)
            payload = part.get_payload(decode=True)
            attachment_bytes = payload if isinstance(payload, bytes) else b""
            metadata = {
                "name": safe_name,
                "size": len(attachment_bytes),
                "sha256": hashlib.sha256(attachment_bytes).hexdigest(),
            }
            quarantined.append(
                TextSpan(
                    kind="ATTACHMENT_METADATA",
                    text=json.dumps(metadata, sort_keys=True, separators=(",", ":")),
                )
            )
            attachments += 1
            findings.append(
                Finding(
                    kind="ATTACHMENT_LISTED",
                    severity="low",
                    detail="Attachment metadata recorded; attachment content was not opened",
                )
            )
            if traversal:
                findings.append(
                    Finding(
                        kind="ATTACHMENT_TRAVERSAL_NAME",
                        severity="medium",
                        detail="Attachment name contains a path traversal pattern",
                    )
                )
            continue
        content_type = part.get_content_type().casefold()
        if content_type == "text/plain" and plain_body is None:
            plain_body = _part_text(part)
        elif content_type == "text/html" and html_body is None:
            html_body = _part_text(part)

    hidden_spans: tuple[TextSpan, ...] = ()
    html_result = adapt_html(html_body.encode("utf-8")) if html_body is not None else None
    if html_result is not None:
        findings.extend(html_result.findings)
        hidden_spans = html_result.hidden_spans
        quarantined.extend(html_result.quarantined_spans)
    if plain_body is not None:
        body = plain_body
    elif html_result is not None:
        body = html_result.text
    else:
        body = ""
    text, decode_finding = decode_utf8("\n".join(header_lines + ([body] if body else [])).encode())
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated:
        findings.append(
            Finding(
                kind="FILE_BYTES_LIMIT",
                severity="medium",
                detail="Input was shortened to the file byte limit",
            )
        )
    return make_output(
        "eml",
        text,
        findings=findings,
        hidden_spans=hidden_spans,
        quarantined_spans=quarantined,
        truncated=source_truncated or (html_result.truncated if html_result is not None else False),
        stats={"email_attachments": attachments},
    )
