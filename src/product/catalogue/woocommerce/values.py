"""What a cell of WooCommerce's export says, whatever its column."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from html import unescape
from typing import Any

import nh3
from django.utils import timezone
from django.utils.html import linebreaks

from core.utils.sanitize import lost_content, sanitize_html
from product.catalogue import adapted, cells
from product.catalogue.cells import CellError

#: What WooCommerce puts an apostrophe before, so that no spreadsheet runs it
#: (``WC_CSV_Exporter::escape_data``).
_ESCAPED = re.compile(r"'(?=[=+\-@\t\r])")
#: Between the values of a list; one that is part of a value has a backslash.
_BETWEEN = re.compile(r"(?<!\\),")

_BLOCK = (
    "table|thead|tfoot|caption|colgroup|tbody|tr|td|th|div|dl|dd|dt|ul|ol|li|"
    "pre|form|blockquote|address|p|h[1-6]|hr|fieldset|figure|figcaption|"
    "section|article|aside|header|footer|nav|details|summary|style|script"
)
_BLOCK_OPENS = re.compile(rf"(<(?:{_BLOCK})[\s/>])", re.IGNORECASE)
_BLOCK_ENDS = re.compile(rf"(</(?:{_BLOCK})>|<hr[^>]*>)", re.IGNORECASE)
_IN_A_BLOCK = re.compile(rf"</?(?:{_BLOCK})[\s/>]", re.IGNORECASE)
_EMPTY_LINES = re.compile(r"\n\s*\n")

_SHORTCODE = re.compile(r"\[(/?)([a-zA-Z][\w-]*)((?:\s[^\[\]]*)?)/?\]")
#: Those of WordPress and WooCommerce that may stand alone and bare.
_BARE = frozenset(
    {"gallery", "audio", "video", "playlist", "embed", "products", "cart"}
)

#: The columns with a date.
DATES = ("sale_from", "sale_to")
#: What the export writes; a date alone is what its import also takes.
_DATES = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


def text(cell: Any) -> str:
    """*cell* as WooCommerce has it."""
    found = adapted.text(cell)
    return found[1:] if _ESCAPED.match(found) else found


def listed(cell: str) -> list[str]:
    """The values of a list, each once."""
    values = (
        unescape(part.replace("\\,", ",")).strip()
        for part in _BETWEEN.split(cell)
    )
    return list(dict.fromkeys(filter(None, values)))


def number(cell: str) -> Decimal | str | None:
    """A price or a measure. WooCommerce writes one mark, for the decimals,
    and never one for thousands: 1,250 is 1.25. What is no number stays as it
    is, for the check to say."""
    try:
        return cells.NUMBER.read(cell)
    except CellError:
        return cell


def moment(cell: str) -> datetime | None:
    """A date of the export, which is in the shop's own time; ``None`` for
    what is none."""
    for pattern in _DATES:
        try:
            return timezone.make_aware(datetime.strptime(cell, pattern))
        except ValueError:
            continue
    return None


def name(cell: str) -> str:
    """A name, which can hold markup and entities."""
    return cells.tidy(unescape(nh3.clean(cell, tags=set())))


def _as_typed(cell: str) -> str:
    r"""A description with its line breaks: the export writes ``\n`` for one,
    and ``\\n`` for these two characters."""
    return "\\n".join(part.replace("\\n", "\n") for part in cell.split("\\\\n"))


def _without_shortcodes(html: str) -> tuple[str, list[str]]:
    """*html* without what WordPress would put something in the place of, and
    the names of those. Any other word in brackets is the text's own."""
    closed = {
        match[2] for match in _SHORTCODE.finditer(html) if match[1] == "/"
    }
    found: dict[str, None] = {}

    def taken(match: re.Match[str]) -> str:
        code = match[2]
        if not (
            code in closed or code in _BARE or "_" in code or "=" in match[3]
        ):
            return match.group()
        found[code] = None
        return ""

    return _SHORTCODE.sub(taken, html), list(found)


def _in_paragraphs(html: str) -> str:
    """WordPress keeps the text as it was typed and makes the paragraphs when
    it shows it (``wpautop``)."""
    html = _BLOCK_OPENS.sub(r"\n\n\1", html.replace("\r\n", "\n"))
    html = _BLOCK_ENDS.sub(r"\1\n\n", html)
    pieces = (piece.strip() for piece in _EMPTY_LINES.split(html))
    return "\n".join(
        piece if _IN_A_BLOCK.match(piece) else linebreaks(piece)
        for piece in pieces
        if piece
    )


def description(parts: Sequence[str]) -> tuple[str, list[str], list[str]]:
    """The texts *parts* as one of ours; the shortcodes and the markup that
    were left out of it."""
    typed = "\n\n".join(filter(None, map(_as_typed, parts)))
    html, codes = _without_shortcodes(typed)
    lost = lost_content(html)
    # As a save does. After it every tag has its end, which the patterns here
    # need: they would look for it to the end of the text, from each tag.
    html = sanitize_html(html).replace("<iframe></iframe>", "")
    return _in_paragraphs(html), codes, lost
