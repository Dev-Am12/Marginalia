"""INV-6a verbatim quote normalization and substring verification."""

from __future__ import annotations

import re
import unicodedata

_LIGATURES = str.maketrans(
    {
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "st",
        "\ufb06": "st",
        "\u0132": "IJ",
        "\u0133": "ij",
        "\u00ad": "",
    }
)
_LINE_BREAKS = re.compile(r"\r\n|\r|\u2028|\u2029")
_HYPHEN_BREAK = re.compile(r"([A-Za-z0-9])-[ \t]*\n[ \t]*([A-Za-z0-9])")
_WHITESPACE = re.compile(r"\s+")


def normalize_document_text(text: str) -> str:
    """Normalize text via NFKC, ligature fold, line-break dehyphenation, and whitespace fold."""
    folded = text.translate(_LIGATURES)
    normalized = unicodedata.normalize("NFKC", folded)
    unified_breaks = _LINE_BREAKS.sub("\n", normalized)
    dehyphenated = _HYPHEN_BREAK.sub(r"\1\2", unified_breaks)
    return _WHITESPACE.sub(" ", dehyphenated).strip()


def find_quote(doc: str, quote: str) -> tuple[int, int] | None:
    """Return the normalized verbatim span of quote inside doc, or None if not verbatim."""
    normalized_doc = normalize_document_text(doc)
    normalized_quote = normalize_document_text(quote)
    if not normalized_doc or not normalized_quote:
        return None
    start = normalized_doc.find(normalized_quote)
    if start == -1:
        return None
    return (start, start + len(normalized_quote))
