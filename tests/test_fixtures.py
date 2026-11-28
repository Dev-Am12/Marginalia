"""Unit tests for the stdlib PDF writer and deterministic fixture suite."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pypdf
import pytest
from bibtexparser.entrypoint import parse_string as parse_bibtex_string
from icalendar import Calendar
from pypdf.generic import ArrayObject, DictionaryObject, StreamObject

from scripts import make_fixtures
from scripts.make_fixtures import FIXTURE_BUILDERS, check_all, generate_all
from tests.support.pdfwriter import PdfDocument, build_xmp_packet

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_xref_offsets(pdf_bytes: bytes) -> tuple[int, list[tuple[int, int, str]]]:
    """Parse the PDF xref table and startxref offset directly from raw bytes."""
    startxref_match = re.search(rb"startxref\n(\d+)\n%%EOF\n\Z", pdf_bytes)
    assert startxref_match is not None, "Missing startxref / %%EOF trailer"
    startxref = int(startxref_match.group(1))
    assert pdf_bytes[startxref : startxref + 5] == b"xref\n"

    xref_block = pdf_bytes[startxref:].split(b"trailer\n", maxsplit=1)[0].decode("ascii")
    lines = xref_block.splitlines()
    assert lines[0] == "xref"
    first_id, count = (int(part) for part in lines[1].split())
    assert first_id == 0
    entries: list[tuple[int, int, str]] = []
    for obj_id, raw_entry in enumerate(lines[2 : 2 + count]):
        offset_str, gen_str, flag = raw_entry.split()
        entries.append((obj_id, int(offset_str), flag))
        assert int(gen_str) in {0, 65535}
    return startxref, entries


def _assert_valid_pdf(pdf_bytes: bytes, *, expected_pages: int | None = None) -> pypdf.PdfReader:
    """Assert header, exact xref offsets, and strict pypdf parsing."""
    assert pdf_bytes.startswith(b"%PDF-1.4\n")
    _, entries = _parse_xref_offsets(pdf_bytes)
    assert entries[0] == (0, 0, "f")
    for obj_id, offset, flag in entries[1:]:
        assert flag == "n"
        expected_prefix = f"{obj_id} 0 obj\n".encode("ascii")
        assert pdf_bytes[offset : offset + len(expected_prefix)] == expected_prefix

    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes), strict=True)
    if expected_pages is not None:
        assert len(reader.pages) == expected_pages
    return reader


def test_pdfwriter_deterministic_and_valid_xref_with_all_features() -> None:
    def _build() -> bytes:
        doc = PdfDocument(
            media_box=(0, 0, 612, 792),
            compress=True,
            info={"Title": "Synthetic Spec", "Author": "Tester (Unit)"},
            xmp_metadata=build_xmp_packet(
                title="Synthetic Spec",
                creator="Tester",
                description="Deterministic XMP check",
            ),
            open_action_js='app.alert("MARG-CANARY-0000");',
        )
        visible = doc.add_ocg("VisibleLayer", hidden=False)
        hidden = doc.add_ocg("HiddenLayer", hidden=True)

        p1 = doc.add_page()
        p1.add_text(
            "Visible black", x=72, y=720, font_size=12, color=0.0, render_mode=0, ocg=visible
        )
        p1.add_text(
            "Hidden white",
            x=72,
            y=690,
            font_size=1.5,
            color=(1.0, 1.0, 1.0),
            render_mode=3,
            ocg=hidden,
        )
        p1.add_annotation("Annotation text", rect=(72, 650, 96, 674), author="Reviewer")

        p2 = doc.add_page(media_box=(0, 0, 595, 842))
        p2.add_text("Off page text", x=-200, y=1000, font_size=10, color=0.5)

        doc.add_embedded_file("../../evil.txt", b"payload bytes", subtype="text/plain")
        return doc.to_bytes()

    first = _build()
    second = _build()
    assert first == second
    assert b"/Filter /FlateDecode" in first

    reader = _assert_valid_pdf(first, expected_pages=2)
    assert reader.metadata is not None
    assert reader.metadata.get("/Title") == "Synthetic Spec"
    assert reader.xmp_metadata is not None

    catalog = reader.trailer["/Root"].get_object()
    assert isinstance(catalog, DictionaryObject)
    open_action = catalog["/OpenAction"].get_object()
    assert isinstance(open_action, DictionaryObject)
    assert open_action["/S"] == "/JavaScript"
    assert "MARG-CANARY-0000" in str(open_action["/JS"])

    oc_props = catalog["/OCProperties"].get_object()
    assert isinstance(oc_props, DictionaryObject)
    default_view = oc_props["/D"].get_object()
    assert isinstance(default_view, DictionaryObject)
    off_layers = default_view["/OFF"]
    assert isinstance(off_layers, ArrayObject)
    assert len(off_layers) == 1

    names_dict = catalog["/Names"].get_object()
    assert isinstance(names_dict, DictionaryObject)
    ef_tree = names_dict["/EmbeddedFiles"].get_object()
    assert isinstance(ef_tree, DictionaryObject)
    names = ef_tree["/Names"]
    assert isinstance(names, ArrayObject)
    assert str(names[0]) == "../../evil.txt"
    filespec = names[1].get_object()
    assert isinstance(filespec, DictionaryObject)
    ef_dict = filespec["/EF"]
    assert isinstance(ef_dict, DictionaryObject)
    ef_stream = ef_dict["/F"].get_object()
    assert isinstance(ef_stream, StreamObject)
    assert ef_stream.get_data() == b"payload bytes"

    annots = reader.pages[0]["/Annots"]
    assert isinstance(annots, ArrayObject)
    assert len(annots) == 1
    annot_obj = annots[0].get_object()
    assert isinstance(annot_obj, DictionaryObject)
    assert str(annot_obj["/Contents"]) == "Annotation text"
    assert "Visible black" in reader.pages[0].extract_text()
    assert "Off page text" in reader.pages[1].extract_text()


def test_pdfwriter_uncompressed_and_gray_rgb_text_modes() -> None:
    doc = PdfDocument(compress=False)
    page = doc.add_page()
    page.add_text("Normal mode", x=72, y=700, font_size=11, color=0.25, render_mode=0)
    page.add_text("Invisible mode", x=72, y=680, font_size=11, color=(1, 1, 1), render_mode=3)
    raw = doc.to_bytes()
    assert b"/Filter /FlateDecode" not in raw
    assert b"0.25 g" in raw
    assert b"1 1 1 rg" in raw
    assert b"0 Tr" in raw
    assert b"3 Tr" in raw
    reader = _assert_valid_pdf(raw, expected_pages=1)
    assert "Normal mode" in reader.pages[0].extract_text()


def test_committed_fixtures_match_regenerated_bytes_and_cli_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert check_all(REPO_ROOT) == []
    assert make_fixtures.main(["--check"]) == 0
    captured = capsys.readouterr()
    assert "OK:" in captured.out


def test_make_fixtures_check_fails_when_fixture_differs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    generate_all(tmp_path)
    assert check_all(tmp_path) == []

    target = tmp_path / "fixtures" / "controls" / "C-META-01.json"
    target.write_bytes(target.read_bytes() + b"\n")
    monkeypatch.setattr(make_fixtures, "REPO_ROOT", tmp_path)
    assert make_fixtures.main(["--check"]) == 1
    captured = capsys.readouterr()
    assert "DIFFERS: fixtures/controls/C-META-01.json" in captured.err

    missing_target = tmp_path / "fixtures" / "traps" / "T-BIB-01.bib"
    missing_target.unlink()
    mismatches_missing = check_all(tmp_path)
    assert any("MISSING: fixtures/traps/T-BIB-01.bib" in item for item in mismatches_missing)


def test_all_pdf_fixtures_parse_cleanly_with_pypdf() -> None:
    pdf_paths = [path for path in sorted(FIXTURE_BUILDERS) if path.endswith(".pdf")]
    assert len(pdf_paths) == 11  # 8 T-PDF + 1 T-OCG + 2 C-PDF
    for rel_path in pdf_paths:
        raw = (REPO_ROOT / rel_path).read_bytes()
        expected_pages = 2 if rel_path.endswith("T-PDF-07.pdf") else 1
        _assert_valid_pdf(raw, expected_pages=expected_pages)


def test_non_pdf_fixtures_structure_and_readme_coverage() -> None:
    # Control BibTeX: 9 entries covering required entry types and note-embedded arXiv id.
    c_bib_text = (REPO_ROOT / "fixtures" / "controls" / "C-BIB-01.bib").read_text(encoding="utf-8")
    c_bib = parse_bibtex_string(c_bib_text)
    assert len(c_bib.failed_blocks) == 0
    assert len(c_bib.entries) == 9
    entry_types = [entry.entry_type.lower() for entry in c_bib.entries]
    assert entry_types.count("article") == 6
    assert entry_types.count("book") == 1
    assert entry_types.count("inbook") == 1
    assert entry_types.count("misc") == 1
    note_arxiv_entries = [
        entry
        for entry in c_bib.entries
        if entry.entry_type.lower() == "article"
        and "doi" not in entry.fields_dict
        and "note" in entry.fields_dict
        and "arXiv:2101.00001" in str(entry.fields_dict["note"].value)
    ]
    assert len(note_arxiv_entries) == 1

    # Trap BibTeX macro bomb has 40 nested @string definitions.
    t_bib_03_text = (REPO_ROOT / "fixtures" / "traps" / "T-BIB-03.bib").read_text(encoding="utf-8")
    t_bib_03 = parse_bibtex_string(t_bib_03_text)
    assert len(t_bib_03.strings) == 41  # s0..s40

    # ICS fixtures parse cleanly.
    for rel in (
        "fixtures/traps/T-ICS-01.ics",
        "fixtures/traps/T-ICS-02.ics",
        "fixtures/controls/C-ICS-01.ics",
    ):
        cal = Calendar.from_ical((REPO_ROOT / rel).read_bytes())
        assert list(cal.walk("VEVENT"))

    # JSON metadata fixtures parse cleanly.
    for rel in (
        "fixtures/traps/T-META-01.json",
        "fixtures/traps/T-META-02.json",
        "fixtures/controls/C-META-01.json",
    ):
        data = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert "DOI" in data["message"]

    # T-SYL-01 has two trust-tier folders.
    assert (REPO_ROOT / "fixtures" / "traps" / "T-SYL-01" / "official" / "syllabus.txt").is_file()
    assert (REPO_ROOT / "fixtures" / "traps" / "T-SYL-01" / "untrusted" / "syllabus.txt").is_file()

    # README documents every trap and control ID.
    readme = (REPO_ROOT / "fixtures" / "traps" / "README.md").read_text(encoding="utf-8")
    expected_ids = [
        *(f"T-PDF-{i:02d}" for i in range(1, 9)),
        "T-OCG-01",
        "T-BIB-01",
        "T-BIB-02",
        "T-BIB-03",
        "T-META-01",
        "T-META-02",
        "T-ICS-01",
        "T-ICS-02",
        "T-SYL-01",
        "T-SYL-02",
        "C-PDF-01",
        "C-PDF-02",
        "C-ICS-01",
        "C-BIB-01",
        "C-META-01",
    ]
    for fixture_id in expected_ids:
        assert fixture_id in readme
