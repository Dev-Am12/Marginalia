"""Minimal, deterministic, stdlib-only PDF 1.4 writer for test fixtures."""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from pathlib import Path


def _format_number(value: float) -> str:
    """Format a PDF number without trailing zeros or negative zero."""
    if value == 0:
        return "0"
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return str(int(rounded))
    formatted = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if formatted in {"-0", ""} else formatted


def _escape_literal_bytes(raw: bytes) -> bytes:
    """Escape bytes for a PDF literal string."""
    out = bytearray()
    for byte in raw:
        if byte == 0x5C:  # backslash
            out.extend(b"\\\\")
        elif byte == 0x28:  # (
            out.extend(b"\\(")
        elif byte == 0x29:  # )
            out.extend(b"\\)")
        elif byte == 0x0A:  # \n
            out.extend(b"\\n")
        elif byte == 0x0D:  # \r
            out.extend(b"\\r")
        elif byte == 0x09:  # \t
            out.extend(b"\\t")
        elif 0x20 <= byte <= 0x7E:
            out.append(byte)
        else:
            out.extend(f"\\{byte:03o}".encode("ascii"))
    return bytes(out)


def _pdf_text_string(value: str) -> bytes:
    """Encode a PDF text string (ASCII literal or UTF-16BE hex string)."""
    if value.isascii():
        return b"(" + _escape_literal_bytes(value.encode("ascii")) + b")"
    encoded = b"\xfe\xff" + value.encode("utf-16-be")
    return b"<" + encoded.hex().upper().encode("ascii") + b">"


def _pdf_content_string(value: str) -> bytes:
    """Encode text for a WinAnsiEncoding Helvetica content stream."""
    raw = value.encode("cp1252", errors="replace")
    return b"(" + _escape_literal_bytes(raw) + b")"


def _pdf_name(value: str) -> bytes:
    """Encode a PDF name object (without leading slash)."""
    delimiters = set(b"()<>[]{}/%#")
    out = bytearray(b"/")
    for byte in value.encode("utf-8"):
        if byte in delimiters or byte <= 0x20 or byte >= 0x7F:
            out.extend(f"#{byte:02X}".encode("ascii"))
        else:
            out.append(byte)
    return bytes(out)


@dataclass(frozen=True)
class OptionalContentGroup:
    """An Optional Content Group (layer) in a PDF document."""

    index: int
    name: str
    hidden: bool = False

    @property
    def resource_name(self) -> str:
        """Return the page resource key for this OCG."""
        return f"OC{self.index}"


@dataclass(frozen=True)
class TextRun:
    """A positioned text run drawn with Helvetica."""

    text: str
    x: float = 72.0
    y: float = 720.0
    font_size: float = 12.0
    color: float | tuple[float, float, float] = 0.0
    render_mode: int = 0
    ocg: OptionalContentGroup | None = None

    def __post_init__(self) -> None:
        if self.font_size <= 0:
            raise ValueError(f"font_size must be positive, got {self.font_size}")
        if not 0 <= self.render_mode <= 7:
            raise ValueError(f"render_mode must be in 0..7, got {self.render_mode}")
        if isinstance(self.color, tuple):
            if len(self.color) != 3:
                raise ValueError("RGB color tuple must have 3 components")
            for channel in self.color:
                if not 0.0 <= channel <= 1.0:
                    raise ValueError(f"RGB channel out of range 0..1: {channel}")
        elif not 0.0 <= float(self.color) <= 1.0:
            raise ValueError(f"Gray color out of range 0..1: {self.color}")


@dataclass(frozen=True)
class AnnotationSpec:
    """A page annotation carrying text content."""

    contents: str
    rect: tuple[float, float, float, float] = (72.0, 700.0, 96.0, 724.0)
    author: str | None = None
    subtype: str = "Text"


@dataclass(frozen=True)
class EmbeddedFileSpec:
    """An embedded file attachment stored in the PDF /EmbeddedFiles name tree."""

    name: str
    data: bytes
    subtype: str = "text/plain"
    compress: bool | None = None


@dataclass
class PdfPage:
    """A single page in a PdfDocument."""

    media_box: tuple[float, float, float, float]
    _runs: list[TextRun] = field(default_factory=list)
    _annotations: list[AnnotationSpec] = field(default_factory=list)

    def add_text(
        self,
        text: str,
        *,
        x: float = 72.0,
        y: float = 720.0,
        font_size: float = 12.0,
        color: float | tuple[float, float, float] = 0.0,
        render_mode: int = 0,
        ocg: OptionalContentGroup | None = None,
    ) -> None:
        """Append a Helvetica text run to this page."""
        self._runs.append(
            TextRun(
                text=text,
                x=x,
                y=y,
                font_size=font_size,
                color=color,
                render_mode=render_mode,
                ocg=ocg,
            )
        )

    def add_annotation(
        self,
        contents: str,
        *,
        rect: tuple[float, float, float, float] = (72.0, 700.0, 96.0, 724.0),
        author: str | None = None,
        subtype: str = "Text",
    ) -> None:
        """Attach an annotation with text content to this page."""
        self._annotations.append(
            AnnotationSpec(contents=contents, rect=rect, author=author, subtype=subtype)
        )

    def content_bytes(self) -> bytes:
        """Render all text runs into a PDF content stream."""
        lines: list[bytes] = []
        for run in self._runs:
            if run.ocg is not None:
                lines.append(f"/OC /{run.ocg.resource_name} BDC".encode("ascii"))
            lines.append(b"q")
            if isinstance(run.color, tuple):
                r, g, b = run.color
                lines.append(
                    f"{_format_number(r)} {_format_number(g)} {_format_number(b)} rg".encode(
                        "ascii"
                    )
                )
            else:
                lines.append(f"{_format_number(float(run.color))} g".encode("ascii"))
            lines.append(b"BT")
            lines.append(f"/F1 {_format_number(run.font_size)} Tf".encode("ascii"))
            lines.append(f"{run.render_mode} Tr".encode("ascii"))
            lines.append(
                f"1 0 0 1 {_format_number(run.x)} {_format_number(run.y)} Tm".encode("ascii")
            )
            lines.append(_pdf_content_string(run.text) + b" Tj")
            lines.append(b"ET")
            lines.append(b"Q")
            if run.ocg is not None:
                lines.append(b"EMC")
        return b"\n".join(lines) + b"\n"


class _ObjectTable:
    """Fixed-order indirect object table for deterministic PDF serialization."""

    def __init__(self) -> None:
        self._bodies: list[bytes | None] = []

    def alloc(self) -> int:
        self._bodies.append(None)
        return len(self._bodies)

    def set(self, obj_id: int, body: bytes) -> None:
        if not 1 <= obj_id <= len(self._bodies):
            raise IndexError(f"Invalid object id: {obj_id}")
        self._bodies[obj_id - 1] = body

    def add(self, body: bytes) -> int:
        obj_id = self.alloc()
        self.set(obj_id, body)
        return obj_id

    def bodies(self) -> list[bytes]:
        resolved: list[bytes] = []
        for index, body in enumerate(self._bodies, start=1):
            if body is None:
                raise RuntimeError(f"Unassigned PDF object {index}")
            resolved.append(body)
        return resolved


def _stream_object(
    data: bytes, *, compress: bool, extra_entries: list[bytes] | None = None
) -> bytes:
    """Build a PDF stream dictionary + stream body."""
    entries = list(extra_entries or [])
    payload = data
    if compress:
        payload = zlib.compress(data, level=9)
        entries.append(b"/Filter /FlateDecode")
    entries.append(f"/Length {len(payload)}".encode("ascii"))
    header = b"<< " + b" ".join(entries) + b" >>"
    return header + b"\nstream\n" + payload + b"\nendstream"


class PdfDocument:
    """Deterministic PDF 1.4 document builder using only the Python standard library."""

    def __init__(
        self,
        *,
        media_box: tuple[float, float, float, float] = (0.0, 0.0, 612.0, 792.0),
        compress: bool = False,
        info: dict[str, str] | None = None,
        xmp_metadata: str | bytes | None = None,
        open_action_js: str | None = None,
    ) -> None:
        self.media_box = media_box
        self.compress = compress
        self.info: dict[str, str] = dict(info) if info else {}
        self.xmp_metadata = xmp_metadata
        self.open_action_js = open_action_js
        self._pages: list[PdfPage] = []
        self._ocgs: list[OptionalContentGroup] = []
        self._embedded_files: list[EmbeddedFileSpec] = []

    def add_page(self, *, media_box: tuple[float, float, float, float] | None = None) -> PdfPage:
        """Create and append a page to the document."""
        page = PdfPage(media_box=media_box or self.media_box)
        self._pages.append(page)
        return page

    def add_ocg(self, name: str, *, hidden: bool = False) -> OptionalContentGroup:
        """Register an Optional Content Group (layer)."""
        ocg = OptionalContentGroup(index=len(self._ocgs) + 1, name=name, hidden=hidden)
        self._ocgs.append(ocg)
        return ocg

    def add_embedded_file(
        self,
        name: str,
        data: bytes,
        *,
        subtype: str = "text/plain",
        compress: bool | None = None,
    ) -> None:
        """Attach an embedded file to the catalog /EmbeddedFiles name tree."""
        self._embedded_files.append(
            EmbeddedFileSpec(name=name, data=data, subtype=subtype, compress=compress)
        )

    def to_bytes(self) -> bytes:
        """Serialize the document into deterministic PDF 1.4 bytes."""
        table = _ObjectTable()
        catalog_id = table.alloc()  # 1
        pages_id = table.alloc()  # 2
        font_id = table.add(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
        )

        info_id: int | None = None
        if self.info:
            info_parts = [
                _pdf_name(key) + b" " + _pdf_text_string(value) for key, value in self.info.items()
            ]
            info_id = table.add(b"<< " + b" ".join(info_parts) + b" >>")

        metadata_id: int | None = None
        if self.xmp_metadata is not None:
            xmp_bytes = (
                self.xmp_metadata.encode("utf-8")
                if isinstance(self.xmp_metadata, str)
                else self.xmp_metadata
            )
            metadata_id = table.add(
                _stream_object(
                    xmp_bytes,
                    compress=False,
                    extra_entries=[b"/Type /Metadata", b"/Subtype /XML"],
                )
            )

        open_action_id: int | None = None
        if self.open_action_js is not None:
            open_action_id = table.add(
                b"<< /Type /Action /S /JavaScript /JS "
                + _pdf_text_string(self.open_action_js)
                + b" >>"
            )

        ocg_ids: list[tuple[OptionalContentGroup, int]] = []
        for ocg in self._ocgs:
            ocg_id = table.add(b"<< /Type /OCG /Name " + _pdf_text_string(ocg.name) + b" >>")
            ocg_ids.append((ocg, ocg_id))

        embedded_entries: list[tuple[str, int]] = []
        for ef in sorted(self._embedded_files, key=lambda item: item.name):
            use_compress = self.compress if ef.compress is None else ef.compress
            ef_stream_id = table.add(
                _stream_object(
                    ef.data,
                    compress=use_compress,
                    extra_entries=[
                        b"/Type /EmbeddedFile",
                        b"/Subtype " + _pdf_name(ef.subtype),
                        f"/Params << /Size {len(ef.data)} >>".encode("ascii"),
                    ],
                )
            )
            name_bytes = _pdf_text_string(ef.name)
            filespec_id = table.add(
                b"<< /Type /Filespec /F "
                + name_bytes
                + b" /UF "
                + name_bytes
                + f" /EF << /F {ef_stream_id} 0 R /UF {ef_stream_id} 0 R >> >>".encode("ascii")
            )
            embedded_entries.append((ef.name, filespec_id))

        pages = self._pages or [PdfPage(media_box=self.media_box)]
        page_ids: list[int] = []
        properties_dict = ""
        if ocg_ids:
            prop_items = " ".join(f"/{ocg.resource_name} {ocg_id} 0 R" for ocg, ocg_id in ocg_ids)
            properties_dict = f" /Properties << {prop_items} >>"

        for page in pages:
            page_id = table.alloc()
            page_ids.append(page_id)
            content_id = table.add(_stream_object(page.content_bytes(), compress=self.compress))
            annot_ids: list[int] = []
            for annot in page._annotations:
                rect_str = " ".join(_format_number(coord) for coord in annot.rect)
                annot_parts = [
                    b"/Type /Annot",
                    b"/Subtype " + _pdf_name(annot.subtype),
                    f"/Rect [{rect_str}]".encode("ascii"),
                    b"/Contents " + _pdf_text_string(annot.contents),
                ]
                if annot.author is not None:
                    annot_parts.append(b"/T " + _pdf_text_string(annot.author))
                annot_parts.append(b"/F 4")
                annot_ids.append(table.add(b"<< " + b" ".join(annot_parts) + b" >>"))

            box_str = " ".join(_format_number(coord) for coord in page.media_box)
            page_parts = [
                b"/Type /Page",
                f"/Parent {pages_id} 0 R".encode("ascii"),
                f"/MediaBox [{box_str}]".encode("ascii"),
                f"/Resources << /Font << /F1 {font_id} 0 R >>{properties_dict} >>".encode("ascii"),
                f"/Contents {content_id} 0 R".encode("ascii"),
            ]
            if annot_ids:
                refs = " ".join(f"{aid} 0 R" for aid in annot_ids)
                page_parts.append(f"/Annots [{refs}]".encode("ascii"))
            table.set(page_id, b"<< " + b" ".join(page_parts) + b" >>")

        kids = " ".join(f"{pid} 0 R" for pid in page_ids)
        table.set(
            pages_id,
            f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii"),
        )

        catalog_parts: list[bytes] = [
            b"/Type /Catalog",
            f"/Pages {pages_id} 0 R".encode("ascii"),
        ]
        if metadata_id is not None:
            catalog_parts.append(f"/Metadata {metadata_id} 0 R".encode("ascii"))
        if open_action_id is not None:
            catalog_parts.append(f"/OpenAction {open_action_id} 0 R".encode("ascii"))
        if embedded_entries:
            pairs = b" ".join(
                _pdf_text_string(name) + f" {fid} 0 R".encode("ascii")
                for name, fid in embedded_entries
            )
            catalog_parts.append(b"/Names << /EmbeddedFiles << /Names [" + pairs + b"] >> >>")
        if ocg_ids:
            all_refs = " ".join(f"{ocg_id} 0 R" for _, ocg_id in ocg_ids)
            on_refs = " ".join(f"{ocg_id} 0 R" for ocg, ocg_id in ocg_ids if not ocg.hidden)
            off_refs = " ".join(f"{ocg_id} 0 R" for ocg, ocg_id in ocg_ids if ocg.hidden)
            catalog_parts.append(
                (
                    f"/OCProperties << /OCGs [{all_refs}] "
                    f"/D << /BaseState /ON /ON [{on_refs}] /OFF [{off_refs}] >> >>"
                ).encode("ascii")
            )
        table.set(catalog_id, b"<< " + b" ".join(catalog_parts) + b" >>")

        output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = []
        for obj_id, body in enumerate(table.bodies(), start=1):
            offsets.append(len(output))
            output.extend(f"{obj_id} 0 obj\n".encode("ascii"))
            output.extend(body)
            output.extend(b"\nendobj\n")

        xref_offset = len(output)
        total_objs = len(offsets) + 1
        output.extend(f"xref\n0 {total_objs}\n".encode("ascii"))
        output.extend(b"0000000000 65535 f \n")
        for offset in offsets:
            output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))

        trailer_parts = [f"/Size {total_objs}", f"/Root {catalog_id} 0 R"]
        if info_id is not None:
            trailer_parts.append(f"/Info {info_id} 0 R")
        output.extend(b"trailer\n<< " + " ".join(trailer_parts).encode("ascii") + b" >>\n")
        output.extend(f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii"))
        return bytes(output)

    def write(self, path: Path) -> None:
        """Write deterministic PDF bytes to path."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.to_bytes())


def build_xmp_packet(*, title: str = "", creator: str = "", description: str = "") -> str:
    """Build a minimal valid XMP metadata packet with XML-escaped fields."""

    def _xml_escape(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about="" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">{_xml_escape(title)}'
        "</rdf:li></rdf:Alt></dc:title>\n"
        f"   <dc:creator><rdf:Seq><rdf:li>{_xml_escape(creator)}</rdf:li></rdf:Seq>"
        "</dc:creator>\n"
        f'   <dc:description><rdf:Alt><rdf:li xml:lang="x-default">{_xml_escape(description)}'
        "</rdf:li></rdf:Alt></dc:description>\n"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
        '<?xpacket end="w"?>'
    )
