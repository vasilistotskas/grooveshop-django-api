"""An XML document read in a test: an element or a text that is missing fails
there, naming the path, instead of reading as ``None``."""

from __future__ import annotations

from xml.etree.ElementTree import Element


def find_element(parent: Element, path: str) -> Element:
    found = parent.find(path)
    assert found is not None, f"missing XML element {path}"
    return found


def element_text(parent: Element, path: str) -> str:
    text = find_element(parent, path).text
    assert text is not None, f"empty XML element {path}"
    return text
