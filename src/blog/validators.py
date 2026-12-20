"""Validators for blog post rich-text fields.

The storefront splits an article around the inside-the-article section
marker (``splitBlogArticle`` in
``grooveshop-storefront-ui-node-nuxt/app/utils/blogHeadings.ts``) only
for the first marker at the top level and only when visible content
appears both before and after it. ``validate_blog_slot_marker`` enforces
that same contract on save so staff never save a placement the
storefront ignores.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from core.fields.rich_text import stored_rich_text
from core.utils.sanitize import (
    BLOG_POST_MIDDLE_SLOT,
    BUILDER_SLOT_ATTR,
    has_visible_content,
)

_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    }
)


class _SlotMarkerScanner(HTMLParser):
    """Find every inside-the-article marker and its nesting / top-level span."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=False)
        self._html = html
        self._line_starts = [0]
        pos = html.find("\n")
        while pos != -1:
            self._line_starts.append(pos + 1)
            pos = html.find("\n", pos + 1)
        self._open: list[str] = []
        self._active_top_start: int | None = None
        self.total_markers = 0
        self.has_nested = False
        self.top_level_spans: list[tuple[int, int]] = []

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_starts[line - 1] + col

    @staticmethod
    def _is_marker(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        return (
            tag == "div"
            and dict(attrs).get(BUILDER_SLOT_ATTR) == BLOG_POST_MIDDLE_SLOT
        )

    def handle_starttag(self, tag, attrs):
        if self._is_marker(tag, attrs):
            self.total_markers += 1
            if self._open:
                self.has_nested = True
            else:
                self._active_top_start = self._offset()
        if tag not in _VOID_ELEMENTS:
            self._open.append(tag)

    def handle_startendtag(self, tag, attrs):
        if self._is_marker(tag, attrs):
            self.total_markers += 1
            if self._open:
                self.has_nested = True
            else:
                start = self._offset()
                raw = self.get_starttag_text() or ""
                self.top_level_spans.append((start, start + len(raw)))

    def handle_endtag(self, tag):
        if tag in _VOID_ELEMENTS:
            return
        if self._open and self._open[-1] == tag:
            self._open.pop()
        elif tag in self._open:
            idx = len(self._open) - 1 - self._open[::-1].index(tag)
            del self._open[idx:]
        if (
            not self._open
            and self._active_top_start is not None
            and tag == "div"
        ):
            end = self._offset()
            close_end = self._html.find(">", end)
            self.top_level_spans.append(
                (
                    self._active_top_start,
                    close_end + 1 if close_end != -1 else len(self._html),
                )
            )
            self._active_top_start = None


def validate_blog_slot_marker(value: Any) -> None:
    """Refuse an inside-the-article marker the storefront cannot honour.

    Judges ``stored_rich_text(value)`` — the markup a save will store —
    and reports every broken rule in order:

    1. ``slot_marker_nested``: a marker sits inside another element.
    2. ``slot_marker_repeated``: more than one marker appears.
    3. ``slot_marker_edge``: a top-level marker has no visible content
       before it or after it.
    """
    if not isinstance(value, str) or BUILDER_SLOT_ATTR not in value:
        return

    html = stored_rich_text(value)
    if BUILDER_SLOT_ATTR not in html:
        return

    scanner = _SlotMarkerScanner(html)
    scanner.feed(html)
    scanner.close()

    if scanner.total_markers == 0:
        return

    errors: list[ValidationError] = []
    if scanner.has_nested:
        errors.append(
            ValidationError(
                _(
                    "The place of the inside-the-article section must sit "
                    "between paragraphs, not inside a list, table or quote."
                ),
                code="slot_marker_nested",
            )
        )
    if scanner.total_markers > 1:
        errors.append(
            ValidationError(
                _(
                    "An article can have only one place for the "
                    "inside-the-article section. Remove the extra ones."
                ),
                code="slot_marker_repeated",
            )
        )
    if any(
        not has_visible_content(html[:start])
        or not has_visible_content(html[end:])
        for start, end in scanner.top_level_spans
    ):
        errors.append(
            ValidationError(
                _(
                    "The place of the inside-the-article section needs text "
                    "above and below it. Move it between two paragraphs with "
                    "text."
                ),
                code="slot_marker_edge",
            )
        )
    if errors:
        raise ValidationError(errors)
