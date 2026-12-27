"""A line removed while a merge joins its cart with another.

``CartService.merge_carts`` gives a product both carts hold one line, the
joined cart's, and deletes the other. A removal of the deleted line found
nothing and still answered 204, with the product in the joined cart. The
removal takes the cart's row lock, as the merge does, so it comes before the
whole merge or after it, and one with nothing left to remove says so.

Every merge here commits on a connection of its own.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.lines import CartLines
from cart.models import Cart, CartItem
from cart.services import CartService
from cart.views.item import CartItemViewSet
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.concurrency import in_thread
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)


def _merge(guest_cart: Cart, own_cart: Cart) -> None:
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    CartService(request=request).merge_carts(guest_cart, own_cart)


@pytest.fixture
def product():
    return ProductFactory(num_images=0, num_reviews=0, stock=10)


@pytest.fixture
def own_cart():
    return Cart.objects.create(user=UserAccountFactory(num_addresses=0))


@pytest.fixture
def guest_line(product):
    return CartItemFactory(
        cart=Cart.objects.create(user=None), product=product, quantity=1
    )


@pytest.fixture
def remove_after_the_merge(monkeypatch, guest_line, own_cart):
    """``DELETE cart/item/{id}`` of the guest's line, the merge committing
    once the request has read the line and before it removes it."""
    read = CartItemViewSet.get_object

    def merged_after_the_read(view):
        line = read(view)
        failures: list[BaseException] = []
        in_thread(lambda: _merge(guest_line.cart, own_cart), failures).finish(
            timeout=30
        )
        assert not failures, failures
        return line

    monkeypatch.setattr(CartItemViewSet, "get_object", merged_after_the_read)
    return lambda: APIClient().delete(
        reverse("cart-item-detail", args=[guest_line.pk]),
        headers={"X-Cart-Id": str(guest_line.cart.uuid)},
    )


def test_a_line_joined_with_the_other_carts_is_not_reported_removed(
    remove_after_the_merge, own_cart, product
):
    CartItemFactory(cart=own_cart, product=product, quantity=2)

    response = remove_after_the_merge()

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["code"] == "cart_item_forbidden"
    assert own_cart.items.get(product=product).quantity == 3


def test_a_line_that_moved_is_removed_from_the_joined_cart(
    remove_after_the_merge, own_cart
):
    response = remove_after_the_merge()

    assert response.status_code == status.HTTP_204_NO_CONTENT
    assert not own_cart.items.exists()


def test_a_removal_waits_for_the_merge_that_counted_the_line(
    monkeypatch, guest_line, own_cart, product
):
    """The merge has judged the guest's unpaid order by the line and not
    yet locked it: a removal let in here would leave the order a unit its
    cart never brought."""
    CartItemFactory(cart=own_cart, product=product, quantity=2)
    guest_cart = guest_line.cart
    OrderFactory(
        user=None,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        metadata={
            "cart_snapshot": {"cart_uuid": str(guest_cart.uuid)},
            "checkout_fingerprint": {"lines": {str(product.pk): 1}},
        },
    )
    removed: list[int] = []
    failures: list[BaseException] = []
    removals = []
    judged = CartService.orders_awaiting_on

    def remove_meanwhile(cart):
        removals.append(
            in_thread(
                lambda: removed.append(
                    CartLines.remove(CartItem.objects.filter(pk=guest_line.pk))
                ),
                failures,
            )
        )
        assert removals[0].blocked_within(10), "the removal did not wait"
        return judged(cart)

    monkeypatch.setattr(
        CartService, "orders_awaiting_on", staticmethod(remove_meanwhile)
    )

    with transaction.atomic():
        _merge(guest_cart, own_cart)
    removals[0].finish(timeout=30)

    assert not failures, failures
    assert removed == [0]
    assert CartItem.objects.get(product=product).quantity == 3
