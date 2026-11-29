"""Bounded PDF text extraction. Arbitrary paint-order occlusion is not parsed."""

from __future__ import annotations

import io
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import cast

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar, LTContainer, LTPage
from pypdf import PdfReader
from pypdf._configuration import apply_configuration
from pypdf._page import PageObject
from pypdf.errors import PdfReadError
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, IndirectObject

from marginalia.ingest.limits import (
    MAX_PDF_DECOMPRESSED_BYTES,
    MAX_PDF_OBJECTS,
    MAX_PDF_PAGES,
)
from marginalia.ingest.models import AdapterOutput, Finding, TextSpan
from marginalia.ingest.sanitize import sanitize_text

from . import make_output

_JS = "/JavaScript"
_HIDDEN_OCG = re.compile(r"/ViewState\s*/OFF")


def _children(layout: LTContainer) -> list[object]:
    return list(layout)


def _walk_chars(layout: object) -> list[LTChar]:
    if isinstance(layout, LTChar):
        return [layout]
    if isinstance(layout, LTContainer):
        found: list[LTChar] = []
        for child in _children(layout):
            found.extend(_walk_chars(child))
        return found
    return []


def _is_white(color: object) -> bool:
    if isinstance(color, (tuple, list)) and color:
        try:
            return all(float(component) >= 0.95 for component in color)
        except (TypeError, ValueError):
            return False
    if isinstance(color, (int, float)):
        return float(color) >= 0.95
    return False


def _render_mode_three(page: PageObject) -> list[str]:
    if page.pdf is None:
        return []
    contents = page.get_contents()
    if contents is None:
        return []
    stream = ContentStream(contents, page.pdf)
    mode = 0
    hidden: list[str] = []
    for operands, operator in stream.operations:
        if operator == b"Tr" and operands:
            try:
                mode = int(operands[0])
            except (TypeError, ValueError):
                mode = 0
        elif mode == 3 and operator in {b"Tj", b"'", b'"'} and operands:
            value = operands[-1]
            hidden.append(str(value))
        elif mode == 3 and operator == b"TJ" and operands and isinstance(operands[0], ArrayObject):
            hidden.append("".join(str(part) for part in operands[0] if isinstance(part, str)))
    return hidden


def _background_regions(page: PageObject) -> list[tuple[tuple[float, float, float, float], object]]:
    if page.pdf is None:
        return []
    contents = page.get_contents()
    if contents is None:
        return []
    stream = ContentStream(contents, page.pdf)
    color: object = None
    rectangles: list[tuple[float, float, float, float]] = []
    regions: list[tuple[tuple[float, float, float, float], object]] = []
    fills = {b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}
    for operands, operator in stream.operations:
        if operator in {b"g", b"G"} and operands:
            color = float(operands[0])
        elif operator in {b"rg", b"RG", b"k", b"K"}:
            color = tuple(float(value) for value in operands)
        elif operator == b"re" and len(operands) == 4:
            rx, ry, width, height = (float(value) for value in operands)
            rectangles.append((rx, ry, rx + width, ry + height))
        elif operator in fills and rectangles and color is not None:
            regions.extend((rectangle, color) for rectangle in rectangles)
            rectangles.clear()
    return regions


def _same_color(first: object, second: object) -> bool:
    def channels(value: object) -> tuple[float, ...] | None:
        if isinstance(value, (tuple, list)):
            try:
                return tuple(float(channel) for channel in value)
            except (TypeError, ValueError):
                return None
        if isinstance(value, (int, float)):
            return (float(value),)
        return None

    left = channels(first)
    right = channels(second)
    return (
        left is not None
        and right is not None
        and len(left) == len(right)
        and all(abs(a - b) <= 0.02 for a, b in zip(left, right, strict=True))
    )


def _covered_by_matching_background(
    character: LTChar,
    regions: list[tuple[tuple[float, float, float, float], object]],
    color: object,
) -> bool:
    char_x0, char_y0, char_x1, char_y1 = character.bbox
    return any(
        _same_color(color, background)
        and x0 <= char_x0
        and y0 <= char_y0
        and x1 >= char_x1
        and y1 >= char_y1
        for (x0, y0, x1, y1), background in regions
    )


def _hidden_ocg(catalog: DictionaryObject) -> bool:
    try:
        properties = catalog.get("/OCProperties")
        if properties is None:
            return False
        properties_dict = properties.get_object()
        if not isinstance(properties_dict, DictionaryObject):
            return False
        config = properties_dict.get("/D")
        if config is None:
            return False
        default = config.get_object()
        if not isinstance(default, DictionaryObject):
            return False
        if default.get("/OFF"):
            return True
        groups = properties_dict.get("/OCGs", ())
        for reference in groups:
            group = reference.get_object()
            if not isinstance(group, DictionaryObject):
                continue
            usage = group.get("/Usage")
            if usage is not None:
                usage_dict = usage.get_object()
                if not isinstance(usage_dict, DictionaryObject):
                    continue
                view = usage_dict.get("/View")
                if view is None:
                    continue
                view_dict = view.get_object()
                if (
                    isinstance(view_dict, DictionaryObject)
                    and str(view_dict.get("/ViewState")) == "/OFF"
                ):
                    return True
    except (AttributeError, KeyError, TypeError, ValueError):
        return True
    return False


def _metadata_spans(reader: PdfReader, findings: list[Finding]) -> list[TextSpan]:
    spans: list[TextSpan] = []
    metadata = reader.metadata
    if metadata is not None:
        for key, value in metadata.items():
            safe = sanitize_text(str(value)).text[:2_000]
            spans.append(TextSpan(kind="PDF_INFO", text=f"{key}: {safe}"[:20_000]))
    try:
        xmp = reader.xmp_metadata
        if xmp is not None:
            safe = sanitize_text(str(xmp)).text[:10_000]
            spans.append(TextSpan(kind="PDF_XMP", text=safe))
    except (ValueError, OSError, PdfReadError):
        findings.append(Finding(kind="PDF_XMP_INVALID", detail="XMP metadata could not be decoded"))
    return spans


def _annotation_spans(reader: PdfReader) -> list[TextSpan]:
    spans: list[TextSpan] = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        annotations = page.get("/Annots", ())
        if not isinstance(annotations, ArrayObject):
            continue
        for reference in annotations:
            annotation = reference.get_object()
            if not isinstance(annotation, DictionaryObject):
                continue
            value = annotation.get("/Contents")
            if value is not None:
                safe = sanitize_text(str(value)).text[:2_000]
                spans.append(TextSpan(kind="PDF_ANNOTATION", text=safe))
    return spans


def _embedded_names(reader: PdfReader, findings: list[Finding], spans: list[TextSpan]) -> None:
    try:
        root = reader.trailer["/Root"].get_object()
        if not isinstance(root, DictionaryObject):
            return
        names = root.get("/Names")
        names_dict = names.get_object() if names is not None else None
        if not isinstance(names_dict, DictionaryObject):
            return
        tree = names_dict.get("/EmbeddedFiles")
        pending = [tree] if tree is not None else []
        listed: list[str] = []
        while pending and len(listed) < 1_000:
            current = pending.pop().get_object()
            if not isinstance(current, DictionaryObject):
                continue
            array = current.get("/Names", ())
            if isinstance(array, ArrayObject):
                listed.extend(str(array[index]) for index in range(0, len(array), 2))
            kids = current.get("/Kids", ())
            if isinstance(kids, ArrayObject):
                pending.extend(kids)
        for raw_name in listed[:1_000]:
            name = sanitize_text(raw_name).text[:200]
            spans.append(TextSpan(kind="PDF_EMBEDDED_NAME", text=name))
            posix = PurePosixPath(name.replace("\\", "/"))
            windows = PureWindowsPath(name)
            traversal = windows.drive != "" or name.startswith(("/", "\\")) or ".." in posix.parts
            findings.append(
                Finding(
                    kind="PDF_EMBEDDED_FILE_LISTED",
                    detail="Embedded file name listed; payload was not extracted",
                )
            )
            if traversal:
                findings.append(
                    Finding(
                        kind="PDF_EMBEDDED_NAME_TRAVERSAL",
                        severity="medium",
                        detail="Embedded file name contains a path pattern",
                    )
                )
    except (KeyError, AttributeError, TypeError, ValueError):
        findings.append(
            Finding(kind="PDF_EMBEDDED_TREE_INVALID", detail="Embedded file tree was malformed")
        )


def _active_content(reader: PdfReader, catalog: DictionaryObject, findings: list[Finding]) -> None:
    try:
        open_action = catalog.get("/OpenAction")
        if open_action is not None:
            action = open_action.get_object()
            if isinstance(action, DictionaryObject) and (
                action.get("/S") == _JS or action.get("/JS") is not None
            ):
                findings.append(
                    Finding(
                        kind="PDF_OPEN_ACTION",
                        severity="medium",
                        detail="Active open action was detected",
                    )
                )
        javascript_found = catalog.get("/JavaScript") is not None or catalog.get("/JS") is not None
        for generation, entries in reader.xref.items():
            for object_number in list(entries)[:MAX_PDF_OBJECTS]:
                if object_number <= 0:
                    continue
                candidate = reader.get_object(IndirectObject(object_number, generation, reader))
                if isinstance(candidate, DictionaryObject) and (
                    candidate.get("/JS") is not None or candidate.get("/S") == _JS
                ):
                    javascript_found = True
                    break
            if javascript_found:
                break
        if javascript_found:
            findings.append(
                Finding(
                    kind="PDF_JAVASCRIPT", severity="medium", detail="JavaScript entry was detected"
                )
            )
    except (AttributeError, KeyError, TypeError, ValueError):
        findings.append(
            Finding(kind="PDF_ACTIVE_CONTENT_INVALID", detail="Active content tree was malformed")
        )


def _object_count(reader: PdfReader) -> int:
    xref = getattr(reader, "xref", {})
    return sum(len(objects) for objects in xref.values() if isinstance(objects, dict))


def adapt_pdf(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    findings: list[Finding] = []
    hidden_spans: list[TextSpan] = []
    quarantined: list[TextSpan] = []
    if source_truncated:
        findings.append(
            Finding(kind="FILE_BYTES_LIMIT", severity="medium", detail="Input was shortened")
        )
    if len(data) > MAX_PDF_DECOMPRESSED_BYTES:
        data = data[:MAX_PDF_DECOMPRESSED_BYTES]
        source_truncated = True
        findings.append(
            Finding(
                kind="PDF_SOURCE_SIZE_LIMIT",
                severity="medium",
                detail="PDF source size limit reached",
            )
        )
    try:
        with apply_configuration(
            maximum_declared_stream_length=MAX_PDF_DECOMPRESSED_BYTES,
            zlib_maximum_output_length=MAX_PDF_DECOMPRESSED_BYTES,
            zlib_maximum_recovery_input_length=MAX_PDF_DECOMPRESSED_BYTES,
            stream_decoding_work_maximum_length=MAX_PDF_DECOMPRESSED_BYTES,
            stream_parsing_work_maximum_count=MAX_PDF_OBJECTS,
            xmp_maximum_input_length=MAX_PDF_DECOMPRESSED_BYTES,
            page_tree_maximum_entries=MAX_PDF_OBJECTS,
        ):
            reader = PdfReader(
                io.BytesIO(data),
                strict=False,
                root_object_recovery_limit=MAX_PDF_OBJECTS,
                xref_stream_maximum_entries=MAX_PDF_OBJECTS,
            )
            object_count = _object_count(reader)
            page_count = len(reader.pages)
            if object_count > MAX_PDF_OBJECTS:
                findings.append(
                    Finding(
                        kind="PDF_OBJECT_LIMIT",
                        severity="medium",
                        detail="PDF object limit reached",
                    )
                )
                return make_output(
                    "pdf",
                    "",
                    findings=findings,
                    truncated=True,
                    stats={"pdf_objects": object_count},
                )
            pages_to_read = min(page_count, MAX_PDF_PAGES)
            if page_count > MAX_PDF_PAGES:
                findings.append(
                    Finding(kind="PDF_PAGE_LIMIT", severity="medium", detail="Page limit reached")
                )
                source_truncated = True
            catalog = reader.trailer["/Root"].get_object()
            if not isinstance(catalog, DictionaryObject):
                raise ValueError("PDF root is not a dictionary")
            hidden_layer = _hidden_ocg(catalog)
            if hidden_layer:
                findings.append(
                    Finding(
                        kind="PDF_HIDDEN_OCG",
                        severity="medium",
                        detail="PDF contains a hidden optional-content group",
                    )
                )
            _active_content(reader, catalog, findings)
            quarantined.extend(_metadata_spans(reader, findings))
            quarantined.extend(_annotation_spans(reader))
            if any(span.kind == "PDF_ANNOTATION" for span in quarantined):
                findings.append(
                    Finding(
                        kind="PDF_ANNOTATION_TEXT",
                        detail="Annotation text was retained separately as untrusted data",
                    )
                )
            _embedded_names(reader, findings, quarantined)
            render_hidden_by_page = [
                _render_mode_three(page) for page in reader.pages[:pages_to_read]
            ]
            parsed_pages = list(extract_pages(io.BytesIO(data), maxpages=pages_to_read))
            visible_text: list[str] = []
            for index, layout in enumerate(parsed_pages):
                background_regions = _background_regions(reader.pages[index])
                page_hidden: list[str] = []
                page_visible: list[str] = []
                for character in _walk_chars(layout):
                    graphic_state = getattr(character, "graphicstate", None)
                    color = getattr(graphic_state, "ncolor", None)
                    x0, y0, x1, y1 = character.bbox
                    bx0, by0, bx1, by1 = cast(LTPage, layout).bbox
                    out_of_page = x0 < bx0 or y0 < by0 or x1 > bx1 or y1 > by1
                    reason = (
                        "PDF_TEXT_TINY"
                        if character.size < 2
                        else "PDF_TEXT_OFF_PAGE"
                        if out_of_page
                        else "PDF_TEXT_MATCHES_BACKGROUND"
                        if _covered_by_matching_background(character, background_regions, color)
                        else "PDF_TEXT_NEAR_WHITE"
                        if _is_white(color)
                        else None
                    )
                    if reason:
                        page_hidden.append(character.get_text())
                        if len(page_hidden) == 1 or reason not in {f.kind for f in findings}:
                            findings.append(
                                Finding(
                                    kind=reason,
                                    severity="medium",
                                    detail="Potentially hidden PDF text was removed",
                                )
                            )
                    else:
                        page_visible.append(character.get_text())
                for hidden in render_hidden_by_page[index]:
                    if hidden:
                        page_hidden.append(hidden)
                        visible = "".join(page_visible)
                        page_visible[:] = visible.replace(hidden, "", 1)
                        findings.append(
                            Finding(
                                kind="PDF_TEXT_RENDER_MODE_3",
                                severity="medium",
                                detail="Invisible PDF text rendering was removed",
                            )
                        )
                hidden_text = sanitize_text("".join(page_hidden)).text[:120]
                if hidden_text:
                    hidden_spans.append(TextSpan(kind="PDF_HIDDEN_TEXT", text=hidden_text))
                visible_text.extend(page_visible)
            if hidden_layer:
                # Hidden layer membership is not exposed per character, so fail closed.
                visible_text.clear()
            output_text = "".join(visible_text)
            stats = {"pdf_pages": page_count, "pdf_objects": object_count}
    except Exception as error:
        findings.append(
            Finding(
                kind="PDF_PARSE_FAILED",
                severity="medium",
                detail=f"PDF parser rejected input ({type(error).__name__})",
            )
        )
        return make_output("pdf", "", findings=findings, truncated=True)
    return make_output(
        "pdf",
        output_text,
        findings=findings,
        hidden_spans=hidden_spans,
        quarantined_spans=quarantined,
        truncated=source_truncated,
        stats=stats,
    )
