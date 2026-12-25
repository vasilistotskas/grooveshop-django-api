"""A price saved by staff while a sale takes the last units, on two real
connections: both are kept, and neither is refused."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection, transaction
from django_tenants.utils import schema_context

from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.factories import ProductFactory
from product.models import Product
from tests.utils.concurrency import in_thread
from vat.models import Vat

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 10


@pytest.mark.parametrize(
    ("update_fields", "stock", "last"),
    [
        (["price"], 0, (Decimal("24.80"), False)),
        # The whole form writes the stock it was opened with, and the record
        # says what is on the row.
        (None, 3, (Decimal("24.80"), True)),
    ],
    ids=["price", "form"],
)
def test_a_price_saved_while_the_last_units_sell(update_fields, stock, last):
    cup = ProductFactory(
        price=Decimal("10.00"),
        vat=Vat.objects.get_or_create(value=Decimal(24))[0],
        discount_percent=Decimal(0),
        stock=3,
        active=True,
        num_images=0,
        num_reviews=0,
    )
    opened = Product.objects.get(pk=cup.pk)
    opened.price = Decimal("20.00")
    schema = connection.schema_name
    failures: list[BaseException] = []

    def save_the_price() -> None:
        with schema_context(schema):
            opened.save(update_fields=update_fields)

    with transaction.atomic():
        StockManager.set_stock(
            cup.pk, 0, reason_code=StockLogReason.CATALOGUE_IMPORT
        )
        staff = in_thread(save_the_price, failures)
        assert staff.blocked_within(WAIT)
    staff.finish(WAIT)

    assert failures == []
    cup.refresh_from_db()
    assert (cup.price.amount, cup.stock) == (Decimal("20.00"), stock)
    assert [
        (spell.price.amount, spell.on_sale)
        for spell in cup.price_spells.order_by("valid_from", "id")
    ] == [(Decimal("12.40"), True), (Decimal("12.40"), False), last]
