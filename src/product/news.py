"""What shoppers are told when a product goes on sale again.

Shoppers who saved a product, or set an alert on it, are told of a lower
price and of a restock only while they can open it. What changed while it was
off sale is due when it returns, against what they saw last. The save that
takes a product off sale keeps that on the row (``OFF_SALE_FIELDS``): a
promotion moves the price without saving the product and the history is
purged after a year, so neither can answer it later.

The cases are the table in ``docs/product-pricing.md``.
"""

from __future__ import annotations

from collections.abc import Collection, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import Any

from product.models.product import Product
from product.pricing.service import price_paid

#: Product fields whose change can put it on sale or take it off
#: (``Product.is_purchasable``).
SALE_FIELDS = frozenset({"active", "is_deleted"})


_untold: ContextVar[bool] = ContextVar("product_news_untold", default=False)


@contextmanager
def untold() -> Generator[None]:
    """Save products in the block without a word to shoppers: a mistake put
    right is not a lower price or a restock (the undo of an import)."""
    token = _untold.set(True)
    try:
        yield
    finally:
        _untold.reset(token)


def is_untold() -> bool:
    return _untold.get()


class SaleMove(Enum):
    LEFT = auto()
    RETURNED = auto()


@dataclass(frozen=True, slots=True)
class ReturnNews:
    #: What a customer pays now, when shoppers are to be told of it.
    lower_price: Decimal | None
    #: It was sold out when shoppers last saw it, and has stock now.
    back_in_stock: bool


def on_sale(record: Any) -> bool:
    """Whether shoppers could open the product as *record*, one of its
    history rows, has it (``Product.is_purchasable``)."""
    return record.active and not record.is_deleted


def touches_sale(update_fields: Collection[str] | None) -> bool:
    """Whether a ``save(update_fields=...)`` can move it on or off sale."""
    return update_fields is None or not SALE_FIELDS.isdisjoint(update_fields)


def saved_value(
    product: Product,
    stored: Product,
    name: str,
    update_fields: Collection[str] | None,
) -> Any:
    """The value of *name* once *product* is saved with *update_fields*."""
    written = update_fields is None or name in update_fields
    return getattr(product if written else stored, name)


def sale_move(
    product: Product,
    stored: Product | None,
    update_fields: Collection[str] | None,
) -> SaleMove | None:
    """What saving *product* over *stored* does to its being on sale. A new
    product does neither: nobody saw it before."""
    if stored is None:
        return None
    on = saved_value(product, stored, "active", update_fields) and not (
        saved_value(product, stored, "is_deleted", update_fields)
    )
    if on == stored.is_purchasable:
        return None
    return SaleMove.RETURNED if on else SaleMove.LEFT


def keep_last_seen(
    product: Product, stored: Product | None, move: SaleMove | None
) -> None:
    """Set on *product* what shoppers saw last, as its save must leave it:
    taken from *stored* as it goes off sale, since that save may change the
    price and the stock too; empty once it is back."""
    if stored is None or move is SaleMove.RETURNED:
        last = (None, None, None)
    elif move is SaleMove.LEFT:
        last = (price_paid(stored), stored.final_price.amount, stored.stock)
    else:
        last = (
            stored.off_sale_price,
            stored.off_sale_own_price,
            stored.off_sale_stock,
        )
    (
        product.off_sale_price,
        product.off_sale_own_price,
        product.off_sale_stock,
    ) = last


def stock_moves_first(
    product: Product, *, was_on_sale: bool, stock: int
) -> bool:
    """Whether a change of *product* that also sets its *stock* writes the
    stock before the rest.

    One that goes back on sale is news against what shoppers saw last, so its
    stock is there before. One that sells out while on sale has the new price
    while nobody can buy it: the price record must not hold it as offered. One
    that goes off sale writes its stock after: the save that hides it keeps the
    stock shoppers saw last (:func:`keep_last_seen`)."""
    return product.is_purchasable and (stock == 0 or not was_on_sale)


def return_news(
    stored: Product, *, paid: Decimal, own_price: Decimal, stock: int
) -> ReturnNews:
    """What is new for shoppers as *stored*, off sale, returns at *paid*,
    with its own price (no promotion) at *own_price* and *stock* units.

    Both prices must be lower: *paid* alone falls when a promotion started
    meanwhile, *own_price* alone when one ended.
    """
    last_paid, last_own = stored.off_sale_price, stored.off_sale_own_price
    lower = (
        last_paid is not None
        and last_own is not None
        and paid < last_paid
        and own_price < last_own
    )
    return ReturnNews(
        lower_price=paid if lower else None,
        back_in_stock=stored.off_sale_stock == 0 and stock > 0,
    )


def news_if_returned(product: Product) -> ReturnNews:
    """What putting *product*, saved and off sale, on sale now would tell."""
    return return_news(
        product,
        paid=price_paid(product),
        own_price=product.final_price.amount,
        stock=product.stock,
    )
