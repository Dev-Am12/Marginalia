"""Conservative BibTeX v2 extraction with grammar-only identifier rescue."""

from __future__ import annotations

import re

from bibtexparser.entrypoint import parse_string
from bibtexparser.model import Entry

from marginalia.ingest.limits import (
    MAX_BIB_ENTRIES,
    MAX_BIB_MACRO_DEPTH,
    MAX_BIB_STRINGS,
    MAX_FILE_BYTES,
)
from marginalia.ingest.models import AdapterOutput, BibliographyEntry, Finding, UntrustedText
from marginalia.ingest.sanitize import decode_utf8, sanitize_text
from marginalia.policy.types import Labeled, Origin

from . import make_output

_ALLOWED = {
    "author",
    "title",
    "year",
    "journal",
    "booktitle",
    "publisher",
    "volume",
    "pages",
    "doi",
    "eprint",
    "archiveprefix",
    "pmid",
    "pmcid",
    "url",
    "number",
    "isbn",
    "chapter",
    "primaryclass",
}
_DOI = re.compile(r"(?<![\w])10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_ARXIV = re.compile(
    r"(?<![\w])(?:arxiv:\s*)?(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.I
)
_PMID = re.compile(r"(?<!\w)PMID\s*:\s*(\d+)", re.I)
_PMCID = re.compile(r"(?<!\w)(PMC\d+)", re.I)
_IDENTIFIER = re.compile(
    r"^(?:10\.\d{4,9}/\S+|(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)$",
    re.I,
)
_IDENTIFIER_URL = re.compile(
    r"^https?://(?:(?:dx\.)?doi\.org/10\.\d{4,9}/[-._;()/:A-Z0-9]+|"
    r"(?:www\.)?arxiv\.org/(?:abs|pdf)/(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)/?$",
    re.I,
)


def _rescue(text: str, field: str | None = None) -> tuple[Labeled[str], ...]:
    rescued: list[Labeled[str]] = []
    if field == "doi":
        value = text.strip().removeprefix("https://doi.org/").removeprefix("http://doi.org/")
        matches = (("doi", value),) if _DOI.fullmatch(value) else ()
    elif field == "eprint":
        value = text.strip().removeprefix("arXiv:").removeprefix("arxiv:")
        matches = (("arxiv_id", value),) if _ARXIV.fullmatch(value) else ()
    elif field == "pmid":
        match = re.fullmatch(r"(?:PMID\s*:\s*)?(\d+)", text.strip(), re.I)
        matches = (("pmid", match.group(1)),) if match else ()
    elif field == "pmcid":
        match = re.fullmatch(r"(?:PMCID\s*:\s*)?(PMC\d+)", text.strip(), re.I)
        matches = (("pmcid", match.group(1)),) if match else ()
    else:
        matches = (
            *(("doi", value) for value in _DOI.findall(text)),
            *(("arxiv_id", value) for value in _ARXIV.findall(text)),
            *(("pmid", value) for value in _PMID.findall(text)),
            *(("pmcid", value) for value in _PMCID.findall(text)),
        )
    seen: set[tuple[str, str]] = set()
    for kind, raw in matches:
        value = raw.strip(".,;)").removeprefix("arXiv:").removeprefix("arxiv:")
        key = (kind, value.casefold())
        if key not in seen:
            seen.add(key)
            rescued.append(
                Labeled(
                    value=value,
                    origin=Origin.O2,
                    source_id=f"bibtex-grammar:{kind}",
                )
            )
    return tuple(rescued)


def _macro_depth(text: str) -> int:
    depth = maximum = 0
    for character in text:
        if character == "{":
            depth += 1
            maximum = max(maximum, depth)
        elif character == "}":
            depth = max(0, depth - 1)
    return maximum


def adapt_bibtex(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    decoded, decode_finding = decode_utf8(data)
    findings: list[Finding] = []
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated or len(data) > MAX_FILE_BYTES:
        findings.append(
            Finding(kind="FILE_BYTES_LIMIT", severity="medium", detail="Input was shortened")
        )
    if len(data) > MAX_FILE_BYTES:
        decoded = decoded[:MAX_FILE_BYTES]
        source_truncated = True
    string_count = len(re.findall(r"@\s*string\s*\{", decoded, re.I))
    if string_count > MAX_BIB_STRINGS:
        return make_output(
            "bibtex",
            "",
            findings=(
                *findings,
                Finding(
                    kind="BIB_STRING_LIMIT", severity="medium", detail="String macro limit reached"
                ),
            ),
            truncated=True,
            stats={"bibtex_strings": string_count},
        )
    if _macro_depth(decoded) > MAX_BIB_MACRO_DEPTH:
        return make_output(
            "bibtex",
            "",
            findings=(
                *findings,
                Finding(
                    kind="BIB_MACRO_DEPTH_LIMIT",
                    severity="medium",
                    detail="Macro nesting limit reached",
                ),
            ),
            truncated=True,
            stats={"bibtex_strings": string_count},
        )
    try:
        library = parse_string(decoded)
    except Exception as error:
        return make_output(
            "bibtex",
            "",
            findings=(
                *findings,
                Finding(
                    kind="BIBTEX_INVALID",
                    severity="medium",
                    detail=f"Parser rejected input ({type(error).__name__})",
                ),
            ),
            truncated=True,
            stats={"bibtex_strings": string_count},
        )

    entries: list[BibliographyEntry] = []
    lines: list[str] = []
    blocks = library.blocks
    entry_blocks = [block for block in blocks if isinstance(block, Entry)]
    for block in blocks:
        if not isinstance(block, Entry):
            findings.append(
                Finding(kind="BIB_BLOCK_DROPPED", detail="Non-entry BibTeX block was ignored")
            )
    if len(entry_blocks) > MAX_BIB_ENTRIES:
        entry_blocks = entry_blocks[:MAX_BIB_ENTRIES]
        findings.append(
            Finding(kind="BIB_ENTRY_LIMIT", severity="medium", detail="Entry limit reached")
        )
    for block in entry_blocks:
        fields: dict[str, UntrustedText] = {}
        rescued: list[Labeled[str]] = []
        for field in block.fields:
            key = str(field.key).casefold()
            value = str(field.value)
            if key in {"note", "howpublished", "url", "doi", "eprint", "pmid", "pmcid"}:
                rescue_field = key if key in {"doi", "eprint", "pmid", "pmcid"} else None
                rescued.extend(_rescue(value, rescue_field))
            if key in _ALLOWED:
                if key == "url" and not (
                    _IDENTIFIER.fullmatch(value.strip()) or _IDENTIFIER_URL.fullmatch(value.strip())
                ):
                    findings.append(
                        Finding(
                            kind="BIB_FIELD_DROPPED", detail="URL was not a DOI or arXiv identifier"
                        )
                    )
                    continue
                sanitized_field = sanitize_text(value[:5_000])
                findings.extend(sanitized_field.findings)
                fields[key] = UntrustedText(value=sanitized_field.text)
            elif key not in {"note", "howpublished"}:
                findings.append(
                    Finding(
                        kind="BIB_FIELD_DROPPED", detail="Non-whitelisted BibTeX field was ignored"
                    )
                )
        identifier_candidates = [*rescued]
        identifiers_list: list[Labeled[str]] = []
        seen_identifiers: set[str] = set()
        for identifier in identifier_candidates:
            normalized = identifier.value.casefold()
            if normalized not in seen_identifiers:
                seen_identifiers.add(normalized)
                identifiers_list.append(identifier)
        identifiers = tuple(identifiers_list)
        scholarly = bool(identifiers)
        entry_type = block.entry_type.casefold()[:64]
        entries.append(
            BibliographyEntry(
                entry_type=entry_type,
                fields=fields,
                identifiers=identifiers,
                scholarly=scholarly,
            )
        )
        title = fields.get("title")
        if title:
            lines.append(title.value)
    return make_output(
        "bibtex",
        "\n".join(lines),
        findings=findings,
        truncated=source_truncated or len(entry_blocks) >= MAX_BIB_ENTRIES,
        stats={"bibtex_entries": len(entries), "bibtex_strings": string_count},
    ).model_copy(update={"entries": tuple(entries)})
