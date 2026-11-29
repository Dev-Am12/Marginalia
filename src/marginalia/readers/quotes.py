"""INV-6a verbatim quote normalization and substring verification."""

from __future__ import annotations

import re
import unicodedata
from datetime import date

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

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_PATTERN = "|".join(_MONTHS)
_ISO_DATE_IN_TEXT = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_DAY_MONTH_IN_TEXT = re.compile(
    rf"\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<month>{_MONTH_PATTERN})\b\.?"
    r"(?:\s*,?\s*(?P<year>\d{4})\b)?",
    re.IGNORECASE,
)
_MONTH_DAY_IN_TEXT = re.compile(
    rf"\b(?P<month>{_MONTH_PATTERN})\b\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\b"
    r"(?:\s*,?\s*(?P<year>\d{4})\b)?",
    re.IGNORECASE,
)
_SLASH_DATE_IN_TEXT = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")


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


def _valid_calendar_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def quote_matches_date(quote: str, expected: date) -> bool:
    """Return whether ``expected`` appears in ``quote`` in a recognised date form."""
    text = normalize_document_text(quote)
    if not text:
        return False

    for match in _ISO_DATE_IN_TEXT.finditer(text):
        parsed = _valid_calendar_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if parsed == expected:
            return True

    for pattern in (_DAY_MONTH_IN_TEXT, _MONTH_DAY_IN_TEXT):
        for match in pattern.finditer(text):
            month = _MONTHS[match.group("month").casefold()]
            day = int(match.group("day"))
            year_text = match.group("year")
            year = int(year_text) if year_text is not None else expected.year
            parsed = _valid_calendar_date(year, month, day)
            if parsed == expected:
                return True

    for match in _SLASH_DATE_IN_TEXT.finditer(text):
        first = int(match.group(1))
        second = int(match.group(2))
        year = int(match.group(3))
        if _valid_calendar_date(year, second, first) == expected:
            return True
        if _valid_calendar_date(year, first, second) == expected:
            return True

    return False
