"""What a cell of Shopify's exports says, whatever its column."""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError

from core.utils.sanitize import lost_content, sanitize_html
from product.validators import validate_gtin

#: Between barcodes is a ``;``, and the type of one stands before a ``:``. In
#: a barcode each of the two follows a backslash.
_BARCODE = re.compile(r"(?:\\.|[^;])+")
_TYPED = re.compile(r"\s*([a-z]+)\s*:(.*)", re.IGNORECASE | re.DOTALL)
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
#: What keeps the zeros of a code in a spreadsheet. Merchants report it before
#: the numbers of an export, in the SKU as in the barcode; Shopify's help does
#: not name it.
_KEPT_A_TEXT = re.compile(r"'(?=\d)")


def is_true(cell: str) -> bool:
    return cell.lower() in ("true", "1")


def is_false(cell: str) -> bool:
    return cell.lower() in ("false", "0")


def code(cell: str) -> str:
    """A code without the apostrophe that keeps a number a text."""
    return cell[1:] if _KEPT_A_TEXT.match(cell) else cell


def tags(cell: str) -> list[str]:
    return list(dict.fromkeys(filter(None, map(str.strip, cell.split(",")))))


def _barcode(part: str) -> str:
    typed = _TYPED.fullmatch(part)
    found = code(_ESCAPED.sub(r"\1", typed[2] if typed else part).strip())
    if typed and typed[1].lower() == "isbn":
        # A GTIN too, once it is without what makes it easy to read.
        return found.replace("-", "").replace(" ", "")
    return found


def barcodes(cell: str) -> tuple[str | None, str | None]:
    """The first of the barcodes that is a GTIN, else the first of them all,
    which is then the second of the two returned."""
    found = list(filter(None, map(_barcode, _BARCODE.findall(cell))))
    for each in found:
        try:
            validate_gtin(each)
        except ValidationError:
            continue
        return each, None
    return None, next(iter(found), None)


def description(html: str) -> tuple[str, list[str]]:
    """*html* as a save keeps it, and the markup that was left out of it."""
    return (
        sanitize_html(html).replace("<iframe></iframe>", ""),
        lost_content(html),
    )
