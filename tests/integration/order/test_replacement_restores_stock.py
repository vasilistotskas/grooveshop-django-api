"""A changed checkout replaces its cart's unpaid order only when that order's
stock came back (#694): the new order would otherwise be placed with the
earlier units still gone, and nobody told."""

from __future__ import annotations

import pytest

from cart.models.item import CartItem
from order.enum.status import OrderStatus
from order.exceptions import InvalidOrderDataError
from order.inventory.stock import StockManager
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from product.factories import ProductFactory
from tests.utils.guest_checkout import STOCK, GuestCheckout

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestStockThatDoesNotComeBack:
    """``cancel_order`` logs a product it could not restock and goes on."""

    @pytest.fixture(autouse=True)
    def _restore_fails(self, monkeypatch):
        def fail(**_kwargs):
            raise RuntimeError("no restock")

        monkeypatch.setattr(StockManager, "increment_stock", fail)

    def test_places_no_new_order(self):
        """The cart holds another product now, so nothing else would notice
        that the first one's units are still gone."""
        checkout = GuestCheckout()
        earlier = checkout.order()
        before = (earlier.status, earlier.payment_status, earlier.metadata)
        other = ProductFactory(stock=5, active=True, num_images=0)
        CartItem.objects.filter(pk=checkout.item.pk).update(product=other)

        with pytest.raises(InvalidOrderDataError):
            checkout.order()

        assert list(Order.objects.holding_stock_for_online_payment()) == [
            earlier
        ]
        earlier.refresh_from_db()
        assert (
            earlier.status,
            earlier.payment_status,
            earlier.metadata,
        ) == before
        assert checkout.stock() == STOCK - 1
        other.refresh_from_db()
        assert other.stock == 5

    def test_does_not_stop_a_cancel_of_its_own(self):
        checkout = GuestCheckout()
        order = checkout.order()

        OrderLifecycleService.cancel_order(order, customer_initiated=False)

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert checkout.stock() == STOCK - 1
