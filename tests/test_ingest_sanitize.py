"""Unicode cleanup and resource-boundary tests for ingest text."""

from __future__ import annotations

import pytest

from marginalia.ingest.limits import MAX_LINE_COUNT, MAX_TEXT_CHARS
from marginalia.ingest.sanitize import sanitize_text

_INVISIBLE_POINTS = (
    *range(0xFE00, 0xFE10),
    *range(0xE0100, 0xE01F0),
    0x00AD,
    0x034F,
    0x061C,
    0x115F,
    0x1160,
    0x17B4,
    0x17B5,
    *range(0x180B, 0x180F),
    0x2028,
    0x2029,
    0x3164,
    0xFFA0,
    0xFFF9,
    0xFFFA,
    0xFFFB,
)


def test_sanitizer_removes_zero_width_bidi_and_c0_c1_controls() -> None:
    value = "re\u200bview\u202e\tline\nnext\x01\x85"
    result = sanitize_text(value)
    assert result.text == "review\tline\nnext"
    assert {finding.kind for finding in result.findings} == {
        "ZERO_WIDTH_REMOVED",
        "BIDI_CONTROL_REMOVED",
        "CONTROL_REMOVED",
    }
    assert result.stats["zero_width_removed"] == 1
    assert result.stats["bidi_controls_removed"] == 1


def test_sanitizer_decodes_unicode_tags_for_finding_then_removes_them() -> None:
    tagged = "hidden" + "".join(chr(0xE0000 + ord(char)) for char in "ignore")
    result = sanitize_text(tagged)
    assert result.text == "hidden"
    decoded = next(
        finding for finding in result.findings if finding.kind == "UNICODE_TAG_BLOCK_DECODED"
    )
    assert decoded.decoded == "ignore"
    assert result.stats["unicode_tags_removed"] == 6


def test_sanitizer_applies_nfkc_and_keeps_tabs_and_newlines() -> None:
    result = sanitize_text("\uff21\uff22\uff23\t\ufb01\n")
    assert result.text == "ABC\tfi\n"


def test_sanitizer_reports_text_and_line_caps() -> None:
    too_long = sanitize_text("x" * (MAX_TEXT_CHARS + 1))
    assert too_long.truncated
    assert len(too_long.text) == MAX_TEXT_CHARS
    assert any(finding.kind == "TEXT_CHAR_LIMIT" for finding in too_long.findings)

    many_lines = sanitize_text("x\n" * (MAX_LINE_COUNT + 2))
    assert many_lines.truncated
    assert any(finding.kind == "LINE_COUNT_LIMIT" for finding in many_lines.findings)


@pytest.mark.parametrize("point", _INVISIBLE_POINTS)
def test_sanitizer_removes_each_invisible_format_character_with_count_and_offset(
    point: int,
) -> None:
    source = "A" + chr(point) + "B"
    result = sanitize_text(source)
    finding = next(item for item in result.findings if item.kind == "INVISIBLE_FORMAT_REMOVED")
    assert result.text == "AB"
    assert finding.detail == "Removed 1 invisible format characters"
    assert finding.span == (1, 2)
    assert result.stats["invisible_format_removed"] == 1
    assert result.stats["invisible_format_removed_first_offset"] == 1
    assert finding.severity == ("low" if point in {0xFE0E, 0xFE0F} else "medium")


def test_sanitizer_keeps_ordinary_text_and_emoji_without_medium_findings() -> None:
    result = sanitize_text("Ordinary text 😀")
    assert result.text == "Ordinary text 😀"
    assert not any(finding.severity == "medium" for finding in result.findings)


@pytest.mark.parametrize("point", (0xFE0E, 0xFE0F))
def test_sanitizer_gives_emoji_presentation_selectors_low_severity(point: int) -> None:
    result = sanitize_text("❤" + chr(point))
    finding = next(item for item in result.findings if item.kind == "INVISIBLE_FORMAT_REMOVED")
    assert finding.severity == "low"
