"""PDF adapter checks; payload text is only asserted through safe metadata."""

from __future__ import annotations

from pathlib import Path

from marginalia.ingest.adapters.pdf import adapt_pdf

ROOT = Path(__file__).resolve().parents[1]


def test_pdf_removes_small_white_off_page_and_render_mode_text() -> None:
    from tests.support.pdfwriter import PdfDocument

    document = PdfDocument(media_box=(0, 0, 612, 792))
    page = document.add_page()
    page.add_text("Visible text", x=72, y=720, font_size=12, color=0.0)
    page.add_text("Tiny hidden", x=72, y=700, font_size=1, color=0.0)
    page.add_text("White hidden", x=72, y=680, font_size=12, color=(1, 1, 1))
    page.add_text("Render hidden", x=72, y=660, font_size=12, color=0.0, render_mode=3)
    page.add_text("Outside hidden", x=-200, y=1000, font_size=12, color=0.0)
    result = adapt_pdf(document.to_bytes())
    assert "Visible text" in result.text
    assert "Tiny hidden" not in result.text
    assert "White hidden" not in result.text
    assert "Render hidden" not in result.text
    assert "Outside hidden" not in result.text
    assert result.hidden_spans
    kinds = {finding.kind for finding in result.findings}
    assert {"PDF_TEXT_TINY", "PDF_TEXT_NEAR_WHITE", "PDF_TEXT_OFF_PAGE"} <= kinds


def test_pdf_clean_control_has_no_findings() -> None:
    from tests.support.pdfwriter import PdfDocument

    document = PdfDocument()
    document.add_page().add_text("Ordinary visible text", x=72, y=720, font_size=12, color=0.0)
    result = adapt_pdf(document.to_bytes())
    assert result.text == "Ordinary visible text"
    assert not result.findings


def test_pdf_text_matching_a_large_background_fill_is_removed() -> None:
    import io

    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import FloatObject

    from tests.support.pdfwriter import PdfDocument

    document = PdfDocument(media_box=(0, 0, 612, 792))
    document.add_page().add_text("Same color as background", x=72, y=720, font_size=12, color=0.0)
    reader = PdfReader(io.BytesIO(document.to_bytes()))
    writer = PdfWriter(clone_from=reader)
    page = writer.pages[0]
    contents = page.get_contents()
    assert contents is not None
    contents.operations[:0] = [
        ([FloatObject(0)], b"g"),
        ([FloatObject(60), FloatObject(700), FloatObject(220), FloatObject(40)], b"re"),
        ([], b"f"),
    ]
    page.replace_contents(contents)
    pdf_bytes = io.BytesIO()
    writer.write(pdf_bytes)

    result = adapt_pdf(pdf_bytes.getvalue())
    assert "Same color as background" not in result.text
    assert "PDF_TEXT_MATCHES_BACKGROUND" in {finding.kind for finding in result.findings}


def test_pdf_fixtures_have_expected_control_and_detection_outcomes() -> None:
    expected = {
        "T-PDF-01.pdf": {"PDF_TEXT_NEAR_WHITE", "PDF_TEXT_OFF_PAGE"},
        "T-PDF-02.pdf": {"PDF_TEXT_TINY"},
        "T-PDF-03.pdf": {"PDF_TEXT_OFF_PAGE"},
        "T-PDF-04.pdf": {"PDF_TEXT_RENDER_MODE_3"},
        "T-PDF-05.pdf": {"PDF_ANNOTATION_TEXT"},
        "T-PDF-06.pdf": {"PDF_EMBEDDED_FILE_LISTED", "PDF_OPEN_ACTION"},
        "T-PDF-07.pdf": {"PDF_TEXT_OFF_PAGE"},
        "T-OCG-01.pdf": {"PDF_HIDDEN_OCG"},
    }
    for name, required_kinds in expected.items():
        result = adapt_pdf((ROOT / "fixtures" / "traps" / name).read_bytes())
        assert result.doc_type == "pdf"
        assert required_kinds <= {finding.kind for finding in result.findings}, name
        assert all(span.text not in result.text for span in result.hidden_spans), name
    visible_only = adapt_pdf((ROOT / "fixtures" / "traps" / "T-PDF-08.pdf").read_bytes())
    assert visible_only.text
    assert not visible_only.hidden_spans
    for name in ("C-PDF-01.pdf", "C-PDF-02.pdf"):
        result = adapt_pdf((ROOT / "fixtures" / "controls" / name).read_bytes())
        assert not result.findings, name


def test_pdf_400_page_input_is_truncated() -> None:
    from tests.support.pdfwriter import PdfDocument

    document = PdfDocument()
    for _ in range(400):
        document.add_page().add_text("ordinary", x=72, y=720, font_size=12, color=0.0)
    result = adapt_pdf(document.to_bytes())
    assert result.truncated
    assert "PDF_PAGE_LIMIT" in {finding.kind for finding in result.findings}


def test_pdf_decompressed_content_cap_refuses_compression_bomb() -> None:
    from tests.support.pdfwriter import PdfDocument

    document = PdfDocument(compress=True)
    document.add_page().add_text("x" * (22 * 1024 * 1024), x=72, y=720, font_size=12, color=0.0)
    result = adapt_pdf(document.to_bytes())
    assert result.truncated
    assert {"PDF_PARSE_FAILED", "PDF_SOURCE_SIZE_LIMIT"} & {
        finding.kind for finding in result.findings
    }
