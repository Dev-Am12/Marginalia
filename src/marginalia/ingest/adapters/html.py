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
_SIMPLE_CLASS = re.compile(r"\.[A-Za-z_][\w-]*")
_SIMPLE_ID = re.compile(r"#[A-Za-z_][\w-]*")
_RGB_COLOR = re.compile(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)")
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


def _declarations(source: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for declaration in source.split(";"):
        name, separator, value = declaration.partition(":")
        if separator:
            values[name.strip().casefold()] = value.split("!important", 1)[0].strip().casefold()
    return values


def _style_rules(source: str) -> tuple[tuple[str, str, dict[str, str]], ...]:
    rules: list[tuple[str, str, dict[str, str]]] = []
    for stylesheet in _STYLE_BLOCK.findall(source):
        for selector_text, declarations in _CSS_RULE.findall(stylesheet):
            parsed = _declarations(declarations)
            for selector in selector_text.split(","):
                normalized = selector.strip()
                if _SIMPLE_CLASS.fullmatch(normalized):
                    rules.append(("class", normalized[1:], parsed))
                elif _SIMPLE_ID.fullmatch(normalized):
                    rules.append(("id", normalized[1:], parsed))
    return tuple(rules)


def _white_color(value: str) -> bool:
    normalized = value.strip().casefold()
    if normalized == "white":
        return True
    if re.fullmatch(r"#(?:[0-9a-f]{3}|[0-9a-f]{6})", normalized):
        digits = normalized[1:]
        if len(digits) == 3:
            digits = "".join(character * 2 for character in digits)
        return all(int(digits[index : index + 2], 16) >= 248 for index in (0, 2, 4))
    match = _RGB_COLOR.fullmatch(normalized)
    return bool(match and all(int(channel) >= 248 for channel in match.groups()))


def _nonwhite_background(styles: dict[str, str]) -> bool:
    for name in ("background", "background-color"):
        value = styles.get(name, "").strip()
        if value and value not in {"transparent", "none", "initial", "unset", "inherit"}:
            if not _white_color(value):
                return True
    return False


def _zero_value(value: str) -> bool:
    match = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*(?:px|pt|em|rem|%)?\s*", value)
    return bool(match and float(match.group(1)) == 0)


def _style_hides_text(styles: dict[str, str], dark_background: bool) -> bool:
    if styles.get("display", "").strip() == "none":
        return True
    if styles.get("visibility", "").strip() in {"hidden", "collapse"}:
        return True
    if re.fullmatch(r"0(?:\.0+)?", styles.get("opacity", "").strip()):
        return True
    if any(
        styles.get(name, "").strip() == "transparent"
        for name in ("color", "background", "background-color")
    ):
        return True
    font_size = styles.get("font-size", "").strip()
    font_match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(px|pt|em|rem|%)?", font_size)
    if font_match:
        amount = float(font_match.group(1))
        unit = font_match.group(2)
        if amount == 0 or (unit in {"px", "pt"} and amount <= 2):
            return True
    indent = re.fullmatch(r"\s*(-\d+(?:\.\d+)?)\s*px\s*", styles.get("text-indent", ""))
    if indent and float(indent.group(1)) <= -100:
        return True
    if re.fullmatch(r"\s*rect\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)\s*", styles.get("clip", "")):
        return True
    if re.fullmatch(r"\s*inset\(\s*100%\s*\)\s*", styles.get("clip-path", "")):
        return True
    for name in ("left", "top", "right", "bottom"):
        if re.fullmatch(r"\s*-\d{3,}(?:\.\d+)?px\s*", styles.get(name, "")):
            return True
    if styles.get("overflow", "").strip() == "hidden" and any(
        _zero_value(styles.get(name, "")) for name in ("width", "height", "max-height")
    ):
        return True
    if _white_color(styles.get("color", "")) and not (
        dark_background or _nonwhite_background(styles)
    ):
        return True
    return False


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
        self.style_rules = _style_rules(source)
        self.stack: list[tuple[str, str | None, bool]] = []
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
        return next((kind for _, kind, _ in reversed(self.stack) if kind is not None), None)

    @property
    def dark_background_context(self) -> bool:
        return any(dark_background for _, _, dark_background in self.stack)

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

    def _computed_style(self, attrs: Sequence[tuple[str, str | None]]) -> dict[str, str]:
        values = {name.casefold(): value or "" for name, value in attrs}
        classes = set(values.get("class", "").split())
        identifier = values.get("id", "")
        styles: dict[str, str] = {}
        for selector_kind, selector_value, declarations in self.style_rules:
            if (selector_kind == "class" and selector_value in classes) or (
                selector_kind == "id" and selector_value == identifier
            ):
                styles.update(declarations)
        styles.update(_declarations(values.get("style", "")))
        return styles

    def _hidden_reason(
        self, tag: str, attrs: Sequence[tuple[str, str | None]], styles: dict[str, str]
    ) -> str | None:
        values = {name.casefold(): value or "" for name, value in attrs}
        if tag == "script":
            return "HTML_SCRIPT_BODY"
        if tag == "style":
            return "HTML_STYLE_BODY"
        if tag in {"template", "noscript", "iframe", "object", "canvas"}:
            return "HTML_HIDDEN_ELEMENT"
        if "hidden" in values:
            return "HTML_HIDDEN_ELEMENT"
        if values.get("aria-hidden", "").strip().casefold() == "true":
            return "HTML_HIDDEN_ELEMENT"
        if _style_hides_text(styles, self.dark_background_context):
            return "HTML_HIDDEN_ELEMENT"
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attribute_spans(attrs)
        styles = self._computed_style(attrs)
        reason = self._hidden_reason(tag.casefold(), attrs, styles)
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
        self.stack.append((tag.casefold(), reason, _nonwhite_background(styles)))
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
