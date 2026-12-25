"""What a new campaign may start from: blocks in a usual order, their short
texts written, and what only the store can say left to fill in."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from newsletter.blocks import empty_content, new_block
from product.models import Product

#: The products "New products" starts with.
NEWEST = 4


def _both(name: str, el: str, en: str) -> dict[str, dict[str, str]]:
    return {"el": {name: el}, "en": {name: en}}


def _button(el: str, en: str, url: str) -> dict[str, Any]:
    return new_block(
        "button", settings={"url": url}, texts=_both("label", el, en)
    )


def _news() -> list[dict[str, Any]]:
    return [
        new_block("heading", texts=_both("text", "Τα νέα μας", "Our news")),
        new_block("picture"),
        new_block("text"),
        _button("Διαβάστε περισσότερα", "Read more", "/blog"),
    ]


def _new_products() -> list[dict[str, Any]]:
    newest = Product.objects.active().filter(
        effective_price__isnull=False, stock__gt=0
    )
    return [
        new_block(
            "heading", texts=_both("text", "Νέα προϊόντα", "New products")
        ),
        new_block("text"),
        new_block(
            "products",
            settings={
                "products": list(
                    newest.order_by("-pk").values_list("pk", flat=True)[:NEWEST]
                ),
                "per_row": 2,
            },
        ),
        _button("Δείτε τα όλα", "See them all", "/products"),
    ]


def _offer() -> list[dict[str, Any]]:
    return [
        new_block(
            "heading",
            texts=_both("text", "Μια προσφορά για εσάς", "An offer for you"),
        ),
        new_block("text"),
        new_block("coupon"),
        _button("Στο κατάστημα", "To the store", "/products"),
    ]


STARTS: dict[str, tuple[StrOrPromise, Callable[[], list[dict[str, Any]]]]] = {
    "news": (_("News"), _news),
    "new-products": (_("New products"), _new_products),
    "offer": (_("An offer"), _offer),
}


def start_content(name: str) -> dict[str, Any]:
    """The blocks *name* starts with; none for no such start. Their ids are
    the same each time, so that the page's post finds the texts of the other
    language."""
    if name not in STARTS:
        return empty_content()
    return {
        "blocks": [
            {**block, "id": f"start{number}"}
            for number, block in enumerate(STARTS[name][1](), start=1)
        ]
    }
