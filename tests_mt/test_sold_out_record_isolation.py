"""Selling out is recorded in the store that sold, and in no other: a product
of each has the same id."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django_tenants.utils import tenant_context

from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.factories.product import ProductFactory
from product.models import Product

pytestmark = pytest.mark.django_db

PK = 987_001


@pytest.fixture
def two_stores(mt_tenant, mt_tenant_b):
    stores = (mt_tenant, mt_tenant_b)
    for tenant in stores:
        with tenant_context(tenant):
            ProductFactory(
                pk=PK,
                sku="mt-sold-out",
                price=Decimal("10.00"),
                stock=2,
                active=True,
                num_images=0,
                num_reviews=0,
            )
    yield stores
    for tenant in stores:
        with tenant_context(tenant):
            Product.objects.filter(pk=PK).delete()


def on_sale(tenant) -> list[bool]:
    with tenant_context(tenant):
        return list(
            Product.objects.get(pk=PK)
            .price_spells.order_by("valid_from", "id")
            .values_list("on_sale", flat=True)
        )


def test_a_sell_out_is_the_store_s_own(two_stores):
    first, second = two_stores

    with tenant_context(first):
        StockManager.set_stock(
            PK, 0, reason_code=StockLogReason.CATALOGUE_IMPORT
        )

    assert on_sale(first) == [True, False]
    assert on_sale(second) == [True]
