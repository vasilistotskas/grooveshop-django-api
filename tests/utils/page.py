"""A page as a tree a test can walk.

``django.test.html.parse_html`` refuses a page whose tags do not balance, and
Unfold's ``display_header`` closes a ``<span>`` with a ``</div>``. This reads a
page as a browser does: an end tag closes what is open inside its element, and
one that has no start in the same table cell is dropped.
"""

from __future__ import annotations

from collections.abc import Iterator
from html.parser import HTMLParser

VOID = frozenset(
    [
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
    ]
)
CELLS = frozenset({"td", "th"})
TABLE = CELLS | {"tr", "tbody", "thead", "table"}
ICON = "material-symbols-outlined"


class Element:
    def __init__(self, tag: str, attrs: dict[str, str]):
        self.tag = tag
        self.attrs = attrs
        self.children: list[Element | str] = []

    @property
    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def walk(self) -> Iterator[Element]:
        """Every element inside, in the order of the page."""
        for child in self.children:
            if isinstance(child, Element):
                yield child
                yield from child.walk()

    def all(self, tag: str = "", **attrs: str | None) -> list[Element]:
        """The elements inside of that *tag* with those attributes: a class
        among its classes (``class_``), any other whole (``data_card``)."""
        wanted = {
            name.rstrip("_").replace("_", "-"): value
            for name, value in attrs.items()
        }
        return [
            element
            for element in self.walk()
            if (not tag or element.tag == tag)
            and all(
                value in element.classes
                if name == "class"
                else element.attrs.get(name) == value
                for name, value in wanted.items()
            )
        ]

    def one(self, tag: str = "", **attrs: str | None) -> Element:
        (element,) = self.all(tag, **attrs)
        return element

    @property
    def words(self) -> str:
        """The text inside without the icons, which are words in a font."""
        return " ".join(" ".join(self._texts()).split())

    def _texts(self) -> Iterator[str]:
        for child in self.children:
            if isinstance(child, str):
                yield child
            elif ICON not in child.classes:
                yield from child._texts()


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.open = [Element("", {})]

    def handle_starttag(self, tag, attrs):
        element = Element(tag, {name: value or "" for name, value in attrs})
        self.open[-1].children.append(element)
        if tag not in VOID:
            self.open.append(element)

    def handle_endtag(self, tag):
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth].tag == tag:
                del self.open[depth:]
                return
            if self.open[depth].tag in CELLS and tag not in TABLE:
                return

    def handle_data(self, data):
        self.open[-1].children.append(data)


def read_page(html: str) -> Element:
    reader = _Reader()
    reader.feed(html)
    reader.close()
    return reader.open[0]
