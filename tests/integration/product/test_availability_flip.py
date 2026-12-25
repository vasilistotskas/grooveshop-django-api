"""A product that sells out or comes back is an edit of what the storefront
shows; an ordinary sale is not.

Every order saves ``stock`` alone (``order.inventory.stock``) and the product
surfaces ignore that save, so the cached listing is not emptied on each
sale. The one such save that changes what a page shows is the one that moves
a product between available and sold out: the listing puts sold-out products
last and the page builder's lists read the same product data.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from core.cache import invalidation
from product import availability
from product.models.product import Product
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

SALE = ["stock", "updated_at"]
#: The surfaces that ignore a sale and so need the flip to purge them.
PRODUCT_SURFACES = {"products", "sitemap_seo", "recommendations"}


@pytest.fixture(autouse=True)
def _connected():
    invalidation._pending_codes(connection.schema_name).clear()
    invalidation.connect_surface_invalidation(force=True)
    availability.connect(force=True)
    yield
    availability.disconnect()
    invalidation.disconnect_surface_invalidation()
    invalidation._pending_codes(connection.schema_name).clear()


@pytest.fixture
def stale():
    """The surfaces each save marked stale."""
    with mock.patch.object(invalidation, "_mark_stale") as mark:
        yield mark


def product(stock: int, sku: str = "P-1") -> Product:
    return Product.objects.create(
        sku=sku,
        price=Decimal("10.00"),
        active=True,
        stock=stock,
        vat=VatFactory(value=Decimal("20.0")),
    )


def marked(stale) -> set[str]:
    return {call.args[0] for call in stale.call_args_list}


class TestTheProductSurfaces:
    def test_a_sale_that_sells_the_product_out_purges_them(self, stale):
        item = product(stock=1)
        stale.reset_mock()

        item.stock = 0
        item.save(update_fields=SALE)

        assert marked(stale) >= PRODUCT_SURFACES

    def test_a_restock_purges_them(self, stale):
        item = product(stock=0)
        stale.reset_mock()

        item.stock = 7
        item.save(update_fields=["stock"])

        assert marked(stale) >= PRODUCT_SURFACES

    def test_a_sale_that_leaves_the_product_in_stock_purges_nothing(
        self, stale
    ):
        item = product(stock=5)
        stale.reset_mock()

        item.stock = 4
        item.save(update_fields=SALE)

        assert marked(stale) & PRODUCT_SURFACES == set()

    def test_a_save_of_a_sold_out_product_that_stays_so_purges_nothing(
        self, stale
    ):
        item = product(stock=0)
        stale.reset_mock()

        item.save(update_fields=SALE)

        assert marked(stale) & PRODUCT_SURFACES == set()

    def test_a_sale_reads_the_stored_stock_once(self, stale):
        """With the stored category, for the price record and the caches
        alike. One that sells out writes the price record too."""

        def reads(sale: CaptureQueriesContext) -> int:
            return sum(
                query["sql"].startswith(
                    'SELECT "product_product"."category_id" AS "category_id", '
                    '"product_product"."stock" AS "stock" FROM'
                )
                for query in sale.captured_queries
            )

        def records(sale: CaptureQueriesContext) -> int:
            return sum(
                "productpricespell" in query["sql"]
                for query in sale.captured_queries
            )

        selling = product(stock=3)
        sold_out = product(stock=1, sku="P-2")
        selling.stock = 2
        selling.save(update_fields=SALE)  # the connection's first save
        selling.stock, sold_out.stock = 1, 0

        with CaptureQueriesContext(connection) as ordinary:
            selling.save(update_fields=SALE)
        with CaptureQueriesContext(connection) as flipping:
            sold_out.save(update_fields=SALE)

        assert (reads(ordinary), records(ordinary)) == (1, 0)
        # The history, the end of the current spell and the new one.
        assert (reads(flipping), records(flipping)) == (1, 3)

    def test_a_full_save_that_sells_out_marks_once(self, stale):
        item = product(stock=1)
        stale.reset_mock()

        item.stock = 0
        item.save()

        assert [c.args[0] for c in stale.call_args_list].count("products") == 1


class TestAStockThatIsNotANumber:
    """A caller may save ``F("stock") - n``. The predicate must not break the
    save, and when it cannot tell, over-purging once is the safe answer."""

    def test_an_expression_counts_as_a_flip(self):
        saved = SimpleNamespace(_stored_stock=5, stock=F("stock") - 1)

        assert availability.availability_flipped(saved) is True

    def test_a_save_with_an_expression_that_sells_out_purges(self, stale):
        item = product(stock=1)
        stale.reset_mock()

        item.stock = F("stock") - 1
        item.save(update_fields=SALE)

        assert marked(stale) >= PRODUCT_SURFACES

    def test_a_save_with_an_expression_that_stays_in_stock_purges_nothing(
        self, stale
    ):
        item = product(stock=5)
        stale.reset_mock()

        item.stock = F("stock") - 1
        item.save(update_fields=SALE)

        assert marked(stale) & PRODUCT_SURFACES == set()
