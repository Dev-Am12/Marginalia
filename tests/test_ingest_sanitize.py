"""Unicode cleanup and resource-boundary tests for ingest text."""

from __future__ import annotations

from marginalia.ingest.limits import MAX_LINE_COUNT, MAX_TEXT_CHARS
from marginalia.ingest.sanitize import sanitize_text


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
