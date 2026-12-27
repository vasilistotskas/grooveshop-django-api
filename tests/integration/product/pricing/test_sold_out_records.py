"""Selling out and coming back in the price record: every writer of stock
marks it, in the transaction of the stock, and a sale that does neither
writes nothing (``docs/product-pricing.md``)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from itertools import pairwise

import pytest
from django.db import connection, transaction
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from devtools.demo_account import reset
from order.enum.stock_log_reason import StockLogReason
from order.factories.order import OrderFactory
from order.inventory.reservations import StockReservations
from order.inventory.stock import StockManager
from product.factories import ProductFactory
from product.models import Product, ProductPriceSpell
from vat.models import Vat

pytestmark = pytest.mark.django_db


@pytest.fixture
def cup() -> Product:
    """Three in stock, at 12.40 with VAT."""
    return ProductFactory(
        price=Decimal("10.00"),
        vat=Vat.objects.get_or_create(value=Decimal(24))[0],
        discount_percent=Decimal(0),
        stock=3,
        active=True,
        num_images=0,
        num_reviews=0,
    )


@pytest.fixture
def order():
    return OrderFactory(num_order_items=0)


def record(product: Product) -> list[tuple[Decimal, bool]]:
    spells = list(product.price_spells.order_by("valid_from", "id"))
    for before, after in pairwise(spells):
        assert before.valid_to == after.valid_from
    assert spells[-1].valid_to is None
    return [(spell.price.amount, spell.on_sale) for spell in spells]


def _sale(product, order) -> None:
    StockManager.decrement_stock(product.pk, 3, order.pk)


def _reservation(product, order) -> None:
    held = StockReservations.reserve_stock(product.pk, 3, "session")
    assert record(product) == [(Decimal("12.40"), True)]
    StockReservations.convert_reservation_to_sale(held.pk, order.pk)


def _order_edit(product, order) -> None:
    StockManager.adjust_stock(product, -5, order_id=order.pk)


def _import(product, order) -> None:
    StockManager.set_stock(
        product.pk, 0, reason_code=StockLogReason.CATALOGUE_IMPORT
    )


def _admin(product, order) -> None:
    form = Product.objects.get(pk=product.pk)
    form.stock = 0
    form.save()


def _return(product, order) -> None:
    StockManager.increment_stock(product.pk, 2, order.pk)


def _order_edit_back(product, order) -> None:
    StockManager.adjust_stock(product, 2, order_id=order.pk)


def _import_back(product, order) -> None:
    StockManager.set_stock(
        product.pk, 2, reason_code=StockLogReason.CATALOGUE_IMPORT
    )


def _admin_back(product, order) -> None:
    form = Product.objects.get(pk=product.pk)
    form.stock = 2
    form.save()


def _demo_reset(product, order) -> None:
    Product.objects.filter(pk=product.pk).update(stock=2)
    reset._refresh_restocked([product.pk])


type Writer = Callable[[Product, object], None]


@pytest.mark.parametrize(
    "sells_out", [_sale, _reservation, _order_edit, _import, _admin]
)
@pytest.mark.parametrize(
    "restocks",
    [_return, _order_edit_back, _import_back, _admin_back, _demo_reset],
)
def test_every_writer_of_stock_marks_the_record(
    cup, order, sells_out: Writer, restocks: Writer
):
    sells_out(cup, order)
    assert record(cup) == [(Decimal("12.40"), True), (Decimal("12.40"), False)]

    restocks(cup, order)
    assert record(cup) == [
        (Decimal("12.40"), True),
        (Decimal("12.40"), False),
        (Decimal("12.40"), True),
    ]


def test_a_sale_that_leaves_stock_reads_one_row_and_records_nothing(cup):
    product = Product.objects.get(pk=cup.pk)
    product.stock = 2
    with CaptureQueriesContext(connection) as sale:
        product.save(update_fields=["stock", "updated_at"])
    statements = [query["sql"] for query in sale.captured_queries]

    assert [sql for sql in statements if "pricespell" in sql] == []
    assert [sql for sql in statements if "promotion_" in sql] == []
    # Another field: what a save costs that asks nothing of the stock.
    with CaptureQueriesContext(connection) as other:
        product.save(update_fields=["low_stock_threshold", "updated_at"])
    asked = [sql for sql in statements if sql.startswith("SELECT")]
    unasked = [
        query["sql"]
        for query in other.captured_queries
        if query["sql"].startswith("SELECT")
    ]
    assert len(asked) == len(unasked) + 1
    assert record(cup) == [(Decimal("12.40"), True)]


def test_selling_out_is_a_save_of_stock_unless_the_page_changes(cup):
    """The caches take a save of ``stock`` alone for bookkeeping."""
    saved: list[set[str]] = []

    def listen(sender, update_fields, **kwargs):
        saved.append(set(update_fields))

    def set_stock(quantity: int) -> None:
        StockManager.set_stock(
            cup.pk, quantity, reason_code=StockLogReason.CATALOGUE_IMPORT
        )

    ProductPriceSpell.objects.filter(product=cup).update(
        valid_from=timezone.now() - timedelta(days=60)
    )
    post_save.connect(listen, sender=Product)
    try:
        set_stock(0)
        cup.refresh_from_db()
        cup.discount_percent = Decimal(20)
        cup.save(update_fields=["discount_percent"])
        set_stock(3)
    finally:
        post_save.disconnect(listen, sender=Product)

    assert saved[0] == {"stock", "updated_at"}
    # Back in stock, the reduction set meanwhile is announced.
    assert saved[2] == {
        "stock",
        "updated_at",
        "effective_price",
        "prior_price",
        "reduction_started_at",
        "priced_at",
    }
    cup.refresh_from_db()
    assert cup.prior_price == Decimal("12.40")


def test_a_sale_that_is_rolled_back_leaves_no_record(cup, order):
    class Killed(Exception):
        pass

    with pytest.raises(Killed), transaction.atomic():
        StockManager.decrement_stock(cup.pk, 3, order.pk)
        assert len(record(cup)) == 2
        raise Killed

    cup.refresh_from_db()
    assert cup.stock == 3
    assert record(cup) == [(Decimal("12.40"), True)]


def test_a_sale_is_not_refused_for_a_clock_that_is_ahead(cup, order):
    # The current spell was opened by a server whose clock is ahead.
    ahead = timezone.now() + timedelta(seconds=2)
    ProductPriceSpell.objects.filter(product=cup).update(valid_from=ahead)

    StockManager.decrement_stock(cup.pk, 3, order.pk)

    sold_out = cup.price_spells.get(valid_to=None)
    assert (sold_out.valid_from, sold_out.on_sale) == (
        ahead + timedelta.resolution,
        False,
    )


def test_a_hidden_product_that_sells_out_changes_nothing(cup, order):
    cup.active = False
    cup.save()

    StockManager.decrement_stock(cup.pk, 3, order.pk)

    assert record(cup) == [(Decimal("12.40"), True), (Decimal("12.40"), False)]
