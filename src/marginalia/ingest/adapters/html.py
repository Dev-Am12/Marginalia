"""Visible-text HTML extraction with hidden and attribute data quarantined.

Style handling covers inline declarations and simple class/id rules. It does not
resolve the full CSS cascade, external stylesheets, or complex selectors.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from html.parser import HTMLParser

from marginalia.ingest.models import AdapterOutput, Finding, TextSpan
from marginalia.ingest.sanitize import decode_utf8, sanitize_text

from . import make_output

_STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.IGNORECASE | re.DOTALL)
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_HIDDEN_CSS = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|"
    r"font-size\s*:\s*0(?:px|em|rem|%)?\b|opacity\s*:\s*0(?:\.0+)?(?:\s*!important)?\b|"
    r"(?:color|background(?:-color)?)\s*:\s*transparent|"
    r"(?:left|top|right|bottom)\s*:\s*-\d{3,}px)",
    re.IGNORECASE,
)
_BLOCK_TAGS = {
    "address",
    "article",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "h1",
    "h2",
    "h3",
    "h4",
    "li",
    "ol",
    "p",
    "pre",
    "section",
    "tr",
    "ul",
}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta"}
_ATTR_TEXT_NAMES = {"alt", "title", "aria-label"}


def _hidden_selectors(source: str) -> tuple[set[str], set[str]]:
    hidden_classes: set[str] = set()
    hidden_ids: set[str] = set()
    for stylesheet in _STYLE_BLOCK.findall(source):
        for selector_text, declarations in _CSS_RULE.findall(stylesheet):
            if not _HIDDEN_CSS.search(declarations):
                continue
            for selector in selector_text.split(","):
                normalized = selector.strip()
                if re.fullmatch(r"\.[A-Za-z_][\w-]*", normalized):
                    hidden_classes.add(normalized[1:])
                elif re.fullmatch(r"#[A-Za-z_][\w-]*", normalized):
                    hidden_ids.add(normalized[1:])
    return hidden_classes, hidden_ids


def _safe_span(
    kind: str, value: str, span: tuple[int, int] | None = None
) -> tuple[TextSpan, tuple[Finding, ...]]:
    sanitized = sanitize_text(value)
    return (
        TextSpan(kind=kind, text=sanitized.text[:20_000], span=span),
        sanitized.findings,
    )


class _VisibleHTML(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_classes, self.hidden_ids = _hidden_selectors(source)
        self.stack: list[tuple[str, str | None]] = []
        self.visible: list[str] = []
        self.hidden: list[tuple[str, str]] = []
        self.quarantined: list[tuple[str, str]] = []
        self.findings: list[Finding] = []
        self.suppressed_tags: set[str] = set()
        self.truncated = False

    def _mark_span_limit(self) -> None:
        if not self.truncated:
            self.truncated = True
            self.findings.append(
                Finding(
                    kind="HTML_SPAN_LIMIT",
                    severity="medium",
                    detail="HTML hidden or quarantined spans exceeded the configured limit",
                )
            )

    @property
    def hidden_context(self) -> str | None:
        return next((kind for _, kind in reversed(self.stack) if kind is not None), None)

    def _position(self) -> tuple[int, int]:
        line, column = self.getpos()
        return line, column

    def _attribute_spans(self, attrs: Sequence[tuple[str, str | None]]) -> None:
        found_text = False
        for name, value in attrs:
            if value is None:
                continue
            if name.casefold() in _ATTR_TEXT_NAMES or name.casefold().startswith("data-"):
                self.quarantined.append(("ATTR_TEXT", value[:20_000]))
                found_text = True
        if len(self.quarantined) > 2_000:
            del self.quarantined[2_000:]
            self._mark_span_limit()
        if found_text:
            self.findings.append(
                Finding(kind="HTML_ATTRIBUTE_TEXT", detail="Attribute text was quarantined")
            )

    def _hidden_reason(self, tag: str, attrs: Sequence[tuple[str, str | None]]) -> str | None:
        values = {name.casefold(): value or "" for name, value in attrs}
        if tag == "script":
            return "HTML_SCRIPT_BODY"
        if tag == "style":
            return "HTML_STYLE_BODY"
        if "hidden" in values:
            return "HTML_HIDDEN_ELEMENT"
        if values.get("aria-hidden", "").strip().casefold() == "true":
            return "HTML_HIDDEN_ELEMENT"
        if _HIDDEN_CSS.search(values.get("style", "")):
            return "HTML_HIDDEN_ELEMENT"
        classes = set(values.get("class", "").split())
        if classes & self.hidden_classes or values.get("id", "") in self.hidden_ids:
            return "HTML_HIDDEN_ELEMENT"
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attribute_spans(attrs)
        reason = self._hidden_reason(tag.casefold(), attrs)
        if (
            reason in {"HTML_SCRIPT_BODY", "HTML_STYLE_BODY"}
            and tag.casefold() not in self.suppressed_tags
        ):
            self.suppressed_tags.add(tag.casefold())
            self.findings.append(
                Finding(
                    kind=f"{tag.upper()}_BODY_SKIPPED",
                    severity="medium",
                    detail=f"{tag} body was excluded from visible text",
                )
            )
        self.stack.append((tag.casefold(), reason))
        if tag.casefold() in _BLOCK_TAGS and self.hidden_context is None:
            self.visible.append("\n")
        if tag.casefold() in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.casefold() not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        name = tag.casefold()
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == name:
                del self.stack[index:]
                break
        if name in _BLOCK_TAGS and self.hidden_context is None:
            self.visible.append("\n")

    def handle_data(self, data: str) -> None:
        reason = self.hidden_context
        if reason is None:
            self.visible.append(data)
        elif reason in {"HTML_SCRIPT_BODY", "HTML_STYLE_BODY"}:
            self.hidden.append((reason, data[:20_000]))
        else:
            self.hidden.append((reason, data[:20_000]))
        if len(self.hidden) > 2_000:
            del self.hidden[2_000:]
            self._mark_span_limit()

    def handle_comment(self, data: str) -> None:
        self.quarantined.append(("HTML_COMMENT", data[:20_000]))
        if len(self.quarantined) > 2_000:
            del self.quarantined[2_000:]
            self._mark_span_limit()


def adapt_html(data: bytes, *, source_truncated: bool = False) -> AdapterOutput:
    source, decode_finding = decode_utf8(data)
    parser = _VisibleHTML(source)
    parser.feed(source)
    parser.close()
    findings = list(parser.findings)
    if decode_finding is not None:
        findings.append(decode_finding)
    if source_truncated:
        findings.append(
            Finding(
                kind="FILE_BYTES_LIMIT",
                severity="medium",
                detail="Input was shortened to the file byte limit",
            )
        )
    hidden_spans: list[TextSpan] = []
    quarantined_spans: list[TextSpan] = []
    for kind, value in parser.hidden:
        span, extra = _safe_span(kind, value)
        hidden_spans.append(span)
        findings.extend(extra)
    for kind, value in parser.quarantined:
        span, extra = _safe_span(kind, value)
        quarantined_spans.append(span)
        findings.extend(extra)
    return make_output(
        "html",
        "".join(parser.visible),
        findings=findings,
        hidden_spans=hidden_spans,
        quarantined_spans=quarantined_spans,
        truncated=source_truncated or parser.truncated,
        stats={
            "html_hidden_spans": len(hidden_spans),
            "html_quarantined_spans": len(quarantined_spans),
        },
    )
