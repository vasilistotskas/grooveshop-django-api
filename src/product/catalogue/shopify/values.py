"""How individual cells of Shopify's product export are read."""

from __future__ import annotations

import re
from decimal import Decimal

from django.core.exceptions import ValidationError

from core.utils.sanitize import lost_content, sanitize_html
from product.catalogue import cells
from product.catalogue.cells import CellError
from product.validators import validate_gtin

#: Maximum number of barcodes Shopify puts in the ``Barcodes`` column.
_MAX_BARCODES = 20

#: Unescaped prefix such as ``gtin:``, ``ean:``, ``upc:``, ``isbn:``, ``mpn:``.
_PREFIX = re.compile(r"^([a-zA-Z][a-zA-Z0-9_-]*):(.+)$")


def number(cell: str) -> Decimal | str | None:
    try:
        return cells.NUMBER.read(cell)
    except CellError:
        return cell


def tags(cell: str) -> list[str]:
    """Comma-separated Shopify tags, deduplicated in order."""
    return list(
        dict.fromkeys(part.strip() for part in cell.split(",") if part.strip())
    )


def _split_barcodes(cell: str) -> list[tuple[str, bool]]:
    """Split *cell* on unescaped ``;`` and unescape ``\\``, ``\\;`` and ``\\:``.

    Returns ``(value, had_escaped_colon)`` pairs so a literal ``\\:`` is not
    mistaken for a scheme prefix like ``gtin:``.
    """
    items: list[tuple[str, bool]] = []
    current: list[str] = []
    escaped_colon = False
    index = 0
    length = len(cell)
    while index < length:
        char = cell[index]
        if char == "\\" and index + 1 < length:
            nxt = cell[index + 1]
            if nxt in ("\\", ";", ":"):
                if nxt == ":":
                    escaped_colon = True
                current.append(nxt)
                index += 2
                continue
        if char == ";":
            items.append(("".join(current).strip(), escaped_colon))
            current = []
            escaped_colon = False
            index += 1
            continue
        current.append(char)
        index += 1
    items.append(("".join(current).strip(), escaped_colon))
    return items


def _strip_excel_quote(value: str) -> str:
    """Older Shopify exports prefix numeric barcodes with ``'`` so Excel keeps
    leading zeros."""
    return value[1:] if len(value) > 1 and value.startswith("'") else value


def barcodes(cell: str) -> tuple[str | None, str | None, str | None]:
    """Read Shopify's ``Barcodes`` / ``Barcode`` / ``Variant Barcode`` cell.

    Returns ``(gtin, mpn, warned_code)``:
    - The first valid GTIN becomes ``gtin`` (no ``mpn``, no warning).
    - Otherwise, the first non-empty barcode becomes ``mpn`` with
      ``warned_code`` set so the row warns the merchant.
    - Empty cell returns ``(None, None, None)``.
    """
    if not cell:
        return None, None, None
    first_candidate: str | None = None
    for raw, had_escaped_colon in _split_barcodes(cell)[:_MAX_BARCODES]:
        value = _strip_excel_quote(raw)
        if not value:
            continue
        if not had_escaped_colon and (match := _PREFIX.match(value)):
            candidate = _strip_excel_quote(match[2].strip())
        else:
            candidate = value
        if not candidate:
            continue
        if first_candidate is None:
            first_candidate = candidate
        try:
            validate_gtin(candidate)
        except ValidationError:
            continue
        return candidate, None, None
    if first_candidate is not None:
        return None, first_candidate, first_candidate
    return None, None, None


def description(html: str) -> tuple[str, list[str]]:
    """Sanitise Shopify's HTML description and return ``(cleaned, lost)``."""
    lost = lost_content(html)
    cleaned = sanitize_html(html).replace("<iframe></iframe>", "")
    return cleaned, lost
