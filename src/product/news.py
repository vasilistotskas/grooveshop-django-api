"""What is new for shoppers about a product that goes on sale again.

Shoppers who saved a product, or set an alert on it, are told of a lower
price and of a restock only while they can open it. What changed while it was
not on sale is due when it returns: it is compared with what they last saw,
read from the product's history and its price records.

The history is kept for a year, so a product off sale for longer returns
without a message, as one that was never on sale does.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from product.models.price_spell import ProductPriceSpell
from product.models.product import Product
from product.pricing.service import price_paid

#: The columns of a history row that make its price.
_PRICE_COLUMNS = ("price", "discount_percent", "vat_id")


@dataclass(frozen=True, slots=True)
class ReturnNews:
    #: What a customer paid when shoppers last saw it and pays now, when
    #: that is less.
    lower_price: tuple[Decimal, Decimal] | None
    #: It was sold out when shoppers last saw it, and has stock now.
    back_in_stock: bool


def on_sale(record: Any) -> bool:
    """Whether shoppers could open the product as *record*, one of its
    history rows, has it (``Product.is_purchasable``)."""
    return record.active and not record.is_deleted


def returned_with_last_save(product: Product) -> bool:
    """Whether the save just made put *product* on sale."""
    last, *before = product.history.order_by("-history_id")[:2]
    return on_sale(last) and bool(before) and not on_sale(before[0])


def return_news(product: Product, *, before: int | None = None) -> ReturnNews:
    """What is new about *product*, on sale now or about to be, since
    shoppers last saw it. *before* is the id of the history row that put it
    on sale, when that is saved already."""
    rows = product.history.all()
    if before is not None:
        rows = rows.filter(history_id__lt=before)
    seen = (
        rows.filter(active=True, is_deleted=False)
        .order_by("-history_id")
        .first()
    )
    if seen is None:
        return ReturnNews(None, False)
    now = price_paid(product)
    old = _price_last_seen(rows, seen)
    return ReturnNews(
        lower_price=(old, now) if old is not None and now < old else None,
        back_in_stock=seen.stock <= 0 < product.stock,
    )


def _price_last_seen(rows: Any, seen: Any) -> Decimal | None:
    """What a customer paid as the product went off sale, after *seen*, the
    last of its history *rows* that has it on sale."""
    off = rows.filter(history_id__gt=seen.history_id).order_by("history_id")
    off_sale = off.first()
    if off_sale is None:
        return None
    # The save that took it off sale may have changed its price as well,
    # and nobody saw that one.
    repriced = any(
        getattr(seen, name) != getattr(off_sale, name)
        for name in _PRICE_COLUMNS
    )
    until = seen.history_date if repriced else off_sale.history_date
    return (
        ProductPriceSpell.objects.filter(
            product_id=seen.id, valid_from__lte=until
        )
        .order_by("-valid_from")
        .values_list("price", flat=True)
        .first()
    )
