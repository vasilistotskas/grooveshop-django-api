"""A cart line counts what the cart's own unpaid order holds as available
(#1212), as the next checkout does (``ReplaceableOrders``)."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from order.inventory.reservations import StockReservations
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from tests.utils.guest_checkout import STOCK, GuestCheckout

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


def _set(item: CartItem, quantity: int):
    return APIClient().patch(
        reverse("cart-item-detail", kwargs={"pk": item.pk}),
        {"quantity": quantity},
        format="json",
        HTTP_X_CART_ID=str(item.cart.uuid),
    )


def _add(cart: Cart, product_id: int, quantity: int):
    return APIClient().post(
        reverse("cart-item-list"),
        {"product": product_id, "quantity": quantity},
        format="json",
        HTTP_X_CART_ID=str(cart.uuid),
    )


def _checkout(quantity: int) -> tuple[GuestCheckout, Order]:
    """A checkout and its unpaid order of *quantity* of the ``STOCK``."""
    checkout = GuestCheckout()
    CartItem.objects.filter(pk=checkout.item.pk).update(quantity=quantity)
    order = checkout.order()
    assert checkout.stock() == STOCK - quantity
    return checkout, order


def _refusal(checkout: GuestCheckout, available: int, requested: int) -> str:
    name = checkout.product.safe_translation_getter("name", any_language=True)
    return (
        f"Not enough stock for '{name}'. Available: {available}, "
        f"Requested: {requested}"
    )


def _assert_refused(response, detail: str) -> None:
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "insufficient_stock"
    assert response.data["non_field_errors"] == [detail]


def _order_reads(captured: CaptureQueriesContext) -> int:
    return sum(
        'FROM "order_order"' in query["sql"]
        or 'FROM "order_stocklog"' in query["sql"]
        for query in captured
    )


class TestChangingALine:
    def test_it_goes_up_to_the_stock_and_the_orders_units(self):
        checkout, _order = _checkout(STOCK - 2)

        raised = _set(checkout.item, STOCK)
        refused = _set(checkout.item, STOCK + 1)

        assert raised.status_code == status.HTTP_200_OK
        assert raised.data["quantity"] == STOCK
        _assert_refused(refused, _refusal(checkout, STOCK, STOCK + 1))
        checkout.item.refresh_from_db()
        assert checkout.item.quantity == STOCK

    def test_lowering_is_never_refused_for_stock(self):
        """No order explains the shortfall here: the units were sold to
        somebody else since."""
        checkout = GuestCheckout()
        CartItem.objects.filter(pk=checkout.item.pk).update(quantity=5)
        checkout.product.stock = 1
        checkout.product.save(update_fields=["stock"])

        lowered = _set(checkout.item, 3)
        kept = _set(checkout.item, 3)
        raised = _set(checkout.item, 4)

        assert lowered.status_code == status.HTTP_200_OK
        assert kept.status_code == status.HTTP_200_OK
        _assert_refused(raised, _refusal(checkout, 1, 4))

    def test_another_carts_order_gives_nothing(self):
        checkout, _order = _checkout(STOCK)
        other = Cart.objects.create(user=None)
        line = CartItem.objects.create(
            cart=other, product=checkout.product, quantity=1
        )

        _assert_refused(_set(line, 2), _refusal(checkout, 0, 2))

    def test_what_another_cart_holds_is_not_offered(self):
        checkout, _order = _checkout(STOCK - 2)
        StockReservations.reserve_stock(
            checkout.product.pk, 2, session_id="another-cart"
        )

        refused = _set(checkout.item, STOCK)

        _assert_refused(refused, _refusal(checkout, STOCK - 2, STOCK))

    def test_a_refusal_never_names_less_than_it_accepts(self):
        checkout = GuestCheckout()
        StockReservations.reserve_stock(
            checkout.product.pk, STOCK, session_id="another-cart"
        )

        accepted = _set(checkout.item, STOCK)
        refused = _set(checkout.item, STOCK + 1)

        assert accepted.status_code == status.HTTP_200_OK
        _assert_refused(refused, _refusal(checkout, STOCK, STOCK + 1))

    def test_an_order_the_checkout_leaves_alone_gives_nothing(self):
        checkout, order = _checkout(STOCK)
        order.metadata[AMOUNT_MISMATCH_FLAG] = {"received": "1.00"}
        order.save(update_fields=["metadata"])

        _assert_refused(
            _set(checkout.item, STOCK + 1), _refusal(checkout, 0, STOCK + 1)
        )


class TestAddingToTheCart:
    def test_it_goes_up_to_the_stock_and_the_orders_units(self):
        checkout, _order = _checkout(STOCK - 2)

        added = _add(checkout.cart, checkout.product.pk, 2)
        refused = _add(checkout.cart, checkout.product.pk, 1)

        assert added.status_code == status.HTTP_201_CREATED
        assert added.data["quantity"] == STOCK
        _assert_refused(refused, _refusal(checkout, STOCK, STOCK + 1))


class TestTheOrdersAreReadOnlyWhenTheStockIsShort:
    def test_the_stock_suffices(self):
        checkout = GuestCheckout()

        with CaptureQueriesContext(connection) as captured:
            assert _set(checkout.item, STOCK).status_code == status.HTTP_200_OK

        assert _order_reads(captured) == 0

    def test_the_stock_is_short_and_the_cart_has_no_order(self):
        checkout = GuestCheckout()

        with CaptureQueriesContext(connection) as captured:
            assert (
                _set(checkout.item, STOCK + 1).status_code
                == status.HTTP_400_BAD_REQUEST
            )

        assert _order_reads(captured) == 1
