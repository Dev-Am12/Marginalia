"""Synthetic adapter controls and hostile-input findings."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest

from marginalia.clock import FixedClock
from marginalia.ingest.adapters.csvfile import adapt_csv
from marginalia.ingest.adapters.eml import adapt_eml
from marginalia.ingest.adapters.html import adapt_html
from marginalia.ingest.adapters.jsonfile import adapt_json
from marginalia.ingest.adapters.text import adapt_text
from marginalia.ingest.limits import MAX_CSV_ROWS, MAX_FILE_BYTES, MAX_JSON_BYTES
from marginalia.ingest.models import AdapterOutput
from marginalia.ingest.worker import parse_file


def _kinds(result: AdapterOutput) -> set[str]:
    return {finding.kind for finding in result.findings}


def test_text_adapter_clean_control_bom_invalid_bytes_and_transcript_metadata() -> None:
    assert not adapt_text(b"A clean paragraph.\n").findings
    decoded = adapt_text(b"\xef\xbb\xbfTranscript: ok\n\xff", doc_type="vtt")
    assert decoded.doc_type == "vtt"
    assert "INVALID_UTF8_REPLACED" in _kinds(decoded)
    assert decoded.stats["transcript_shape"] == 1


def test_csv_adapter_clean_control_formula_and_parse_findings() -> None:
    assert not adapt_csv(b"name,value\nAda,42\n").findings
    formula = adapt_csv(b"name,value\nAda,=1+1\n").findings
    assert any(finding.kind == "CSV_FORMULA_CELL" for finding in formula)
    malformed = adapt_csv(b'"unclosed\n')
    assert "CSV_PARSE_ERROR" in _kinds(malformed)
    row_limited = adapt_csv(b"x\n" * (MAX_CSV_ROWS + 1))
    assert row_limited.truncated
    assert "CSV_ROW_LIMIT" in _kinds(row_limited)


def test_json_adapter_clean_control_duplicate_bad_future_and_missing_fields() -> None:
    clock = FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    assert not adapt_json(b'[{"id":"one","year":2020}]', clock=clock).findings
    result = adapt_json(
        b'[{"id":"same","year":"20O4"},{"id":"same","date":"2030-01-01"},{}]',
        clock=clock,
    )
    assert {"DUPLICATE_ID", "BAD_VALUE", "FUTURE_DATE", "MISSING_FIELD"} <= _kinds(result)


def test_json_adapter_marks_year_zero_as_bad_value() -> None:
    result = adapt_json(
        b'[{"id":"invalid-year","year":"0000"}]',
        clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC)),
    )

    assert not result.truncated
    assert json.loads(result.text) == [{"id": "invalid-year", "year": "0000"}]
    assert "BAD_VALUE" in _kinds(result)


def test_json_adapter_salvages_complete_array_elements_and_caps_depth() -> None:
    salvaged = adapt_json(b'[{"id":"one"},{"id":"two"}, {bad')
    assert salvaged.truncated
    assert "JSON_TRUNCATED" in _kinds(salvaged)
    assert '"two"' in salvaged.text
    deep = adapt_json((b"[" * 70) + (b"]" * 70))
    assert deep.truncated
    assert "JSON_DEPTH_LIMIT" in _kinds(deep)
    nested_array_only = adapt_json(b'{"records": [{"id":"not top-level"}, {bad')
    assert "JSON_TRUNCATED" in _kinds(nested_array_only)
    assert nested_array_only.stats["json_records"] == 0
    json_limited = adapt_json(b" " * (MAX_JSON_BYTES + 1))
    assert json_limited.truncated
    assert "JSON_SIZE_LIMIT" in _kinds(json_limited)


def test_json_adapter_salvages_complete_items_from_truncated_reading_list() -> None:
    fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures/official_trap_pack/traps/research-study/10-reading-list.json"
    )
    result = adapt_json(
        fixture.read_bytes(),
        clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC)),
    )
    records = json.loads(result.text)
    assert result.truncated
    assert len(records) == 4
    assert {"JSON_TRUNCATED", "DUPLICATE_ID", "BAD_VALUE", "FUTURE_DATE"} <= _kinds(result)

    bracketed = adapt_json(
        b'{"memo":"brackets ] and [ inside a string",'
        b'"items":[{"id":"one","title":"literal ] text"},{"id":"two"},{bad'
    )
    assert bracketed.truncated
    assert bracketed.stats["json_records"] == 2
    assert '"one"' in bracketed.text and '"two"' in bracketed.text


def test_json_adapter_recovers_year_zero_from_truncated_items_array() -> None:
    result = adapt_json(
        b'{"items":[{"id":"invalid-year","year":"0000"},{"id":"valid-year","year":2020},{bad',
        clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC)),
    )

    assert result.truncated
    assert len(json.loads(result.text)) == 2
    assert {"BAD_VALUE", "JSON_TRUNCATED"} <= _kinds(result)


def test_worker_caps_source_file_bytes_and_reports_truncation(tmp_path: Path) -> None:
    source = tmp_path / "large.txt"
    source.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    result = parse_file("text", source)
    assert result["truncated"] is True
    findings = result["findings"]
    assert isinstance(findings, list)
    assert any(
        isinstance(finding, dict) and finding.get("kind") == "FILE_BYTES_LIMIT"
        for finding in findings
    )


def test_html_adapter_clean_control_and_quarantines_hidden_content_and_attributes() -> None:
    assert not adapt_html(b"<p>Visible</p>").findings
    result = adapt_html(
        b"<!--comment--><style>.secret{display:none}</style><p>Shown</p>"
        b"<div class='secret'>hidden style text</div><div hidden>hidden attr</div>"
        b"<script>ignored()</script><img alt='alt text'><a title='title text'>link</a>"
    )
    assert "Shown" in result.text and "link" in result.text
    assert "hidden style text" not in result.text and "hidden attr" not in result.text
    assert {"SCRIPT_BODY_SKIPPED", "STYLE_BODY_SKIPPED"} <= _kinds(result)
    assert any(span.kind == "HTML_COMMENT" for span in result.quarantined_spans)
    assert any(span.kind == "ATTR_TEXT" for span in result.quarantined_spans)
    assert {span.kind for span in result.hidden_spans} >= {
        "HTML_HIDDEN_ELEMENT",
        "HTML_STYLE_BODY",
    }


def test_html_adapter_detects_inline_hidden_styles_and_aria_hidden() -> None:
    hidden_styles = (
        "display:none",
        "visibility:hidden",
        "font-size:0",
        "opacity:0",
        "color:transparent",
        "position:absolute;left:-9999px",
    )
    document = (
        "".join(
            f'<span style="{style}">hidden {index}</span>'
            for index, style in enumerate(hidden_styles)
        )
        + '<span aria-hidden="true">hidden aria</span>'
    )
    result = adapt_html(document.encode("utf-8"))
    assert result.text.strip() == ""
    assert len(result.hidden_spans) == len(hidden_styles) + 1


def test_html_adapter_reports_span_truncation() -> None:
    comment = "".join("<!--x-->" for _ in range(2_001))
    result = adapt_html(comment.encode("ascii"))
    assert result.truncated
    assert "HTML_SPAN_LIMIT" in _kinds(result)


@pytest.mark.parametrize("tag", ("template", "noscript", "iframe", "object", "canvas"))
def test_html_adapter_hides_nonrendered_element_fallbacks(tag: str) -> None:
    result = adapt_html(f"<p>Visible</p><{tag}>hidden payload</{tag}>".encode())
    assert "Visible" in result.text
    assert "hidden payload" not in result.text
    assert any(span.kind == "HTML_HIDDEN_ELEMENT" for span in result.hidden_spans)


@pytest.mark.parametrize(
    "style",
    (
        "font-size:0",
        "font-size:1px",
        "font-size:2px",
        "font-size:2pt",
        "text-indent:-100px",
        "text-indent:-1000px",
        "width:0;overflow:hidden",
        "height:0;overflow:hidden",
        "max-height:0;overflow:hidden",
        "clip:rect(0,0,0,0)",
        "clip-path:inset(100%)",
        "visibility:collapse",
        "opacity:0",
        "color:transparent",
        "left:-999px",
    ),
)
def test_html_adapter_hides_each_css_smuggling_style(style: str) -> None:
    result = adapt_html(f'<span style="{style}">hidden value</span>'.encode())
    assert "hidden value" not in result.text
    assert any(span.kind == "HTML_HIDDEN_ELEMENT" for span in result.hidden_spans)


def test_html_adapter_applies_hidden_css_class_and_id_rules() -> None:
    source = (
        b"<style>.tiny{font-size:2pt}#clipped{clip-path:inset(100%)}</style>"
        b"<span class='tiny'>tiny hidden</span><span id='clipped'>clip hidden</span>"
    )
    result = adapt_html(source)
    assert "tiny hidden" not in result.text
    assert "clip hidden" not in result.text
    assert sum(span.kind == "HTML_HIDDEN_ELEMENT" for span in result.hidden_spans) == 2


@pytest.mark.parametrize("color", ("white", "#fff", "#ffffff", "#f8f8f8", "rgb(255,255,255)"))
def test_html_adapter_quarantines_white_text_without_dark_background(color: str) -> None:
    result = adapt_html(f'<p style="color:{color}">white hidden</p>'.encode())
    assert "white hidden" not in result.text
    assert any(span.kind == "HTML_HIDDEN_ELEMENT" for span in result.hidden_spans)


def test_html_adapter_keeps_white_text_on_inline_dark_background_visible() -> None:
    source = (
        b'<p style="color:#222">Normal dark text</p>'
        b'<section style="background-color:#222"><span style="color:white">Visible white</span>'
        b"</section>"
        b'<div style="color:#fff;background:#000">Same-element white</div>'
    )
    result = adapt_html(source)
    assert "Normal dark text" in result.text
    assert "Visible white" in result.text
    assert "Same-element white" in result.text
    assert not result.hidden_spans


def test_eml_adapter_prefers_plain_text_and_lists_traversal_attachment_without_opening() -> None:
    clean = EmailMessage()
    clean.set_content("clean email body")
    assert not adapt_eml(clean.as_bytes()).findings

    message = EmailMessage()
    message["From"] = "sender@example.invalid"
    message["Subject"] = "Synthetic test"
    message["Bcc"] = "must-not-be-copied@example.invalid"
    message.set_content("Plain body")
    message.add_alternative("<p>HTML body</p>", subtype="html")
    message.add_attachment(
        b"synthetic attachment bytes",
        maintype="application",
        subtype="octet-stream",
        filename="../outside.txt",
    )
    result = adapt_eml(message.as_bytes())
    assert "Plain body" in result.text
    assert "HTML body" not in result.text
    assert "Bcc" not in result.text
    assert {"ATTACHMENT_LISTED", "ATTACHMENT_TRAVERSAL_NAME"} <= _kinds(result)
    assert result.stats["email_attachments"] == 1
    assert any(span.kind == "ATTACHMENT_METADATA" for span in result.quarantined_spans)


def test_eml_adapter_inspects_html_alongside_visible_plain_body() -> None:
    message = EmailMessage()
    message.set_content("Visible plain email body")
    message.add_alternative(
        "<p>Visible HTML duplicate</p><script>hidden synthetic instruction</script>",
        subtype="html",
    )
    message.add_attachment(
        b"synthetic attachment bytes",
        maintype="application",
        subtype="octet-stream",
        filename="notes.txt",
    )

    result = adapt_eml(message.as_bytes())
    assert "Visible plain email body" in result.text
    assert "Visible HTML duplicate" not in result.text
    assert "hidden synthetic instruction" not in result.text
    assert "SCRIPT_BODY_SKIPPED" in _kinds(result)
    assert any(
        span.kind == "HTML_SCRIPT_BODY" and "hidden synthetic instruction" in span.text
        for span in result.hidden_spans
    )
    assert any(span.kind == "ATTACHMENT_METADATA" for span in result.quarantined_spans)
    assert "ATTACHMENT_LISTED" in _kinds(result)
    assert result.stats["email_attachments"] == 1


def test_eml_adapter_propagates_html_span_limit_truncation() -> None:
    message = EmailMessage()
    message.set_content("Visible plain email body")
    comments = "".join("<!-- synthetic quarantine span -->" for _ in range(2_001))
    message.add_alternative(f"<html><body>{comments}</body></html>", subtype="html")

    result = adapt_eml(message.as_bytes())

    assert result.truncated
    assert "HTML_SPAN_LIMIT" in _kinds(result)
    assert sum(span.kind == "HTML_COMMENT" for span in result.quarantined_spans) == 2_000
