"""The text a reader sees in a piece of HTML."""

from __future__ import annotations

from html.parser import HTMLParser

from core.utils.sanitize import VOID_ELEMENTS, hides_content


class _VisibleText(HTMLParser):
    """Collects text, with a space where any tag was.

    A space at every tag boundary, so ``<p>a</p><p>b</p>`` reads
    ``a b`` and not the one word ``ab`` that ``strip_tags`` makes of it.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        self.parts.append(" ")

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        self.parts.append(" ")


#: Elements after which a reader starts a new line.
_BLOCKS = frozenset(
    {
        "blockquote",
        "br",
        "caption",
        "details",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "li",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tr",
        "ul",
    }
)


class _LinkedText(HTMLParser):
    """The text with a line per block, each link followed by its address and
    each image replaced by its alternative text. What the HTML hides
    (``hides_content``) is left out."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._links: list[tuple[str, int]] = []
        #: Whether each open element hides what it holds.
        self._open: list[bool] = []

    def handle_data(self, data):
        if not any(self._open):
            self.parts.append(data.replace("\n", " "))

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        hidden = hides_content(tag, attributes)
        shown = not hidden and not any(self._open)
        if tag not in VOID_ELEMENTS:
            self._open.append(hidden)
        if not shown:
            return
        if tag == "a":
            self._links.append((attributes.get("href") or "", len(self.parts)))
        elif tag == "img":
            self.parts.append(f" {attributes.get('alt') or ''} ")
        self.parts.append("\n" if tag in _BLOCKS else " ")

    def handle_endtag(self, tag):
        if tag in VOID_ELEMENTS or not self._open:
            return
        hidden = any(self._open)
        self._open.pop()
        if hidden:
            return
        if tag == "a" and self._links:
            href, start = self._links.pop()
            shown = "".join(self.parts[start:]).strip()
            if href and not href.startswith("#") and href != shown:
                self.parts.append(f" ({href})")
        self.parts.append("\n" if tag in _BLOCKS else " ")


def text_with_links(html: str) -> str:
    """``html`` as plain text for a message: one paragraph per block, every
    link's address kept beside its text."""
    parser = _LinkedText()
    parser.feed(html)
    parser.close()
    lines = (
        " ".join(line.split()) for line in "".join(parser.parts).split("\n")
    )
    return "\n\n".join(line for line in lines if line)


def visible_text(html: str | None) -> str | None:
    """``html`` as the single-spaced text it shows, entities decoded.

    What a search index should hold of a rich-text field: the words, not
    the tag and attribute text (``src`` paths, ``style``, ``class``,
    ``data-*``) around them. ``None`` stays ``None``.
    """
    if html is None:
        return None
    parser = _VisibleText()
    parser.feed(html)
    parser.close()
    return " ".join("".join(parser.parts).split())
