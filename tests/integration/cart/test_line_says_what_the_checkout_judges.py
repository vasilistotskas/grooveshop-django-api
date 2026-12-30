"""A line of the cart's answer says what the checkout judges it by (#1472):
whether its product is sold, and how many units this cart can have.

Each case is held to the checkout's own check: a cart it refuses has a line
that says why, and one it takes has none.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Protocol

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from cart.checkout_reminder import offered_lines
from cart.models import Cart, CartItem
from order.checkout.validation import CheckoutValidation
from order.enum.attribution import OrderSourceType
from order.exceptions import CartStockUnavailableError
from order.inventory.reservations import StockReservations
from order.models import OrderAttribution, StockReservation
from order.models.item import OrderItem
from order.models.order import AMOUNT_MISMATCH_FLAG
from product.factories import ProductFactory
from product.models import Product
from promotion.enum import PromotionTrigger
from promotion.factories.promotion import PromotionFactory
from tests.utils.guest_checkout import STOCK, GuestCheckout
from tests.utils.staff import stamp_platform_identity
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

OTHER_CART = "another-cart"


def _asks(checkout: GuestCheckout, quantity: int) -> None:
    CartItem.objects.filter(pk=checkout.item.pk).update(quantity=quantity)
    checkout.item.refresh_from_db()


def _ordered(quantity: int) -> GuestCheckout:
    """A checkout that has an unpaid order of *quantity*, all in the cart."""
    checkout = GuestCheckout()
    _asks(checkout, quantity)
    checkout.order()
    assert checkout.stock() == STOCK - quantity
    return checkout


def _held_elsewhere(checkout: GuestCheckout, quantity: int) -> None:
    StockReservations.reserve_stock(
        checkout.product.pk, quantity, session_id=OTHER_CART
    )


def _plain() -> GuestCheckout:
    return GuestCheckout()


def _own_order_took_all() -> GuestCheckout:
    return _ordered(STOCK)


def _own_order_took_part() -> GuestCheckout:
    checkout = _ordered(STOCK - 2)
    _asks(checkout, STOCK)
    return checkout


def _own_order_beside_enough_stock() -> GuestCheckout:
    return _ordered(3)


def _own_hold() -> GuestCheckout:
    checkout = GuestCheckout()
    _asks(checkout, STOCK)
    checkout.reserve()
    return checkout


def _another_carts_hold() -> GuestCheckout:
    checkout = GuestCheckout()
    _asks(checkout, STOCK)
    _held_elsewhere(checkout, 2)
    return checkout


def _another_carts_hold_that_ended() -> GuestCheckout:
    checkout = _another_carts_hold()
    StockReservation.objects.filter(session_id=OTHER_CART).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    return checkout


def _own_order_and_another_carts_hold() -> GuestCheckout:
    checkout = _own_order_took_part()
    _held_elsewhere(checkout, 2)
    return checkout


def _another_carts_hold_of_more_than_there_is() -> GuestCheckout:
    """Staff lowered the stock under a hold: 2 are left, of the 4 held."""
    return _stock_lowered_under_a_hold(GuestCheckout())


def _own_order_and_a_hold_of_more_than_there_is() -> GuestCheckout:
    return _stock_lowered_under_a_hold(_ordered(STOCK - 4))


def _stock_lowered_under_a_hold(checkout: GuestCheckout) -> GuestCheckout:
    _held_elsewhere(checkout, 4)
    Product.objects.filter(pk=checkout.product.pk).update(stock=2)
    return checkout


def _another_carts_order() -> GuestCheckout:
    checkout = _ordered(STOCK)
    checkout.cart = Cart.objects.create(user=None)
    checkout.item = CartItem.objects.create(
        cart=checkout.cart, product=checkout.product, quantity=1
    )
    return checkout


def _own_order_the_checkout_leaves_alone() -> GuestCheckout:
    checkout = _ordered(STOCK)
    order = OrderItem.objects.get(product=checkout.product).order
    order.metadata[AMOUNT_MISMATCH_FLAG] = {"received": "1.00"}
    order.save(update_fields=["metadata"])
    return checkout


def _an_agents_order() -> GuestCheckout:
    checkout = _ordered(STOCK)
    OrderAttribution.objects.update(source_type=OrderSourceType.AGENT)
    return checkout


def _switched_off() -> GuestCheckout:
    checkout = GuestCheckout()
    Product.objects.filter(pk=checkout.product.pk).update(active=False)
    return checkout


def _deleted() -> GuestCheckout:
    checkout = GuestCheckout()
    checkout.product.delete()
    return checkout


def _deleted_with_an_own_order() -> GuestCheckout:
    checkout = _ordered(STOCK)
    checkout.product.delete()
    return checkout


class _CaseBuilder(Protocol):
    __name__: str

    def __call__(self) -> GuestCheckout: ...


#: What happened, whether the product is sold, the units the cart can have, and
#: whether the checkout takes the cart.
CASES: list[tuple[_CaseBuilder, bool, int, bool]] = [
    (_plain, True, 10, True),
    (_own_order_took_all, True, 10, True),
    (_own_order_took_part, True, 10, True),
    # The order's 3 units are not needed, so the order is not read.
    (_own_order_beside_enough_stock, True, 7, True),
    (_own_hold, True, 10, True),
    (_another_carts_hold, True, 8, False),
    (_another_carts_hold_that_ended, True, 10, True),
    (_own_order_and_another_carts_hold, True, 8, False),
    (_another_carts_hold_of_more_than_there_is, True, 0, False),
    (_own_order_and_a_hold_of_more_than_there_is, True, 4, False),
    (_another_carts_order, True, 0, False),
    (_own_order_the_checkout_leaves_alone, True, 0, False),
    (_an_agents_order, True, 0, False),
    (_switched_off, False, 0, False),
    (_deleted, False, 0, False),
    (_deleted_with_an_own_order, False, 0, False),
]


def _get(cart: Cart, name: str = "cart-detail", **kwargs):
    response = APIClient().get(
        reverse(name, kwargs=kwargs), HTTP_X_CART_ID=str(cart.uuid)
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


@pytest.mark.parametrize(
    ("build", "sold", "units", "taken"),
    [pytest.param(*case, id=case[0].__name__.strip("_")) for case in CASES],
)
def test_the_line_says_what_the_checkout_judges(build, sold, units, taken):
    checkout = build()

    [line] = _get(checkout.cart)["items"]
    verdict = CheckoutValidation.validate_cart_for_checkout(checkout.cart)

    assert (line["isPurchasable"], line["availableQuantity"]) == (sold, units)
    assert verdict["valid"] is taken
    # Whoever goes by the two fields says the same as the checkout.
    assert (sold and units >= line["quantity"]) is taken
    assert verdict["insufficient_stock"] is (sold and not taken)
    # A reminder offers the line back when the checkout takes it.
    assert offered_lines(checkout.cart) == ([checkout.item] if taken else [])
    if sold and not taken:
        with pytest.raises(CartStockUnavailableError) as refused:
            checkout.reserve()
        [short] = refused.value.shortfalls
        assert short.available == units


def test_every_answer_with_the_line_says_it():
    checkout = _own_order_took_all()
    client = APIClient(HTTP_X_CART_ID=str(checkout.cart.uuid))
    named = {"pk": checkout.item.pk}

    cart = _get(checkout.cart)
    listed = _get(checkout.cart, "cart-item-list")["results"]
    alone = _get(checkout.cart, "cart-item-detail", **named)
    changed = client.patch(
        reverse("cart-item-detail", kwargs=named),
        {"quantity": STOCK - 1},
        format="json",
    ).json()

    for line in (*cart["items"], *listed, alone):
        assert line["isPurchasable"] is True
        assert line["availableQuantity"] == STOCK
    for line in (changed, *changed["cart"]["items"]):
        assert line["quantity"] == STOCK - 1
        assert line["availableQuantity"] == STOCK


def _reads(captured: CaptureQueriesContext, table: str) -> int:
    return sum(f'FROM "{table}"' in query["sql"] for query in captured)


@pytest.mark.parametrize("name", ["cart-detail", "cart-item-list"])
def test_the_queries_do_not_grow_with_the_lines(name):
    """One query for the units of all lines, and the unpaid orders once."""

    def queries(count: int) -> int:
        checkout = _ordered(STOCK)
        for product in ProductFactory.create_batch(
            count, num_images=0, num_reviews=0, stock=0, active=True
        ):
            CartItem.objects.create(
                cart=checkout.cart, product=product, quantity=1
            )
        _get(checkout.cart, name)  # what a first request caches
        with CaptureQueriesContext(connection) as captured:
            _get(checkout.cart, name)
        assert _reads(captured, "order_order") == 1
        assert _reads(captured, "order_stocklog") == 1
        return len(captured)

    assert queries(6) == queries(1)


@pytest.mark.parametrize("name", ["cart-list", "cart-item-list"])
def test_the_staffs_lists_read_the_units_of_all_carts_together(name):
    client = APIClient()
    client.force_authenticate(
        user=stamp_platform_identity(
            UserAccountFactory(is_staff=True, is_superuser=True)
        )
    )
    product = ProductFactory(num_images=0, num_reviews=0, stock=STOCK)
    for asked in (1, 2, 3):
        cart = Cart.objects.create(user=None)
        CartItem.objects.create(cart=cart, product=product, quantity=asked)
        StockReservations.reserve_stock(
            product.pk, asked, session_id=str(cart.uuid)
        )

    with CaptureQueriesContext(connection) as captured:
        body = client.get(reverse(name)).json()

    rows = body["results"]
    lines = [line for row in rows for line in row.get("items", [row])]
    # Each leaves out what the other two hold.
    assert {line["quantity"]: line["availableQuantity"] for line in lines} == {
        1: STOCK - 5,
        2: STOCK - 4,
        3: STOCK - 3,
    }
    assert sum('"held_quantity"' in q["sql"] for q in captured) == 1


@pytest.mark.parametrize("name", ["cart-detail", "cart-item-list"])
def test_the_orders_are_not_read_while_the_stock_suffices(name):
    checkout = _own_order_beside_enough_stock()

    with CaptureQueriesContext(connection) as captured:
        _get(checkout.cart, name)

    assert _reads(captured, "order_order") == 0
    assert _reads(captured, "order_stocklog") == 0


def test_a_write_reads_the_units_once_for_its_line_and_the_cart():
    checkout = GuestCheckout()

    with CaptureQueriesContext(connection) as captured:
        response = APIClient().post(
            reverse("cart-item-list"),
            {"product": ProductFactory(stock=STOCK).pk, "quantity": 1},
            format="json",
            HTTP_X_CART_ID=str(checkout.cart.uuid),
        )

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json()["availableQuantity"] == STOCK
    held = [q for q in captured if '"held_quantity"' in q["sql"]]
    assert len(held) == 1


def test_the_lines_and_the_promotions_read_the_orders_once():
    """A promotion with a limit leaves out what those orders used of it."""
    switch_store_settings(PROMOTIONS_ENABLED=True)
    PromotionFactory(trigger=PromotionTrigger.AUTOMATIC, usage_limit_total=5)
    checkout = _own_order_took_all()

    with CaptureQueriesContext(connection) as captured:
        cart = _get(checkout.cart)

    assert cart["appliedPromotions"]
    assert _reads(captured, "order_order") == 1


def test_the_counts_are_of_the_lines_beside_them():
    """A line added after the cart was read and before its lines were is in
    the list, so it is in the counts as well."""
    checkout = GuestCheckout()
    [late] = ProductFactory.create_batch(1, num_images=0, num_reviews=0)
    client = APIClient(HTTP_X_CART_ID=str(checkout.cart.uuid))
    lines_read = 0

    def add_before_the_lines_are_read(execute, sql, params, many, context):
        nonlocal lines_read
        # The answer's own read of the lines, with their cart beside them.
        if sql.startswith('SELECT "cart_cartitem"') and '"cart_cart"' in sql:
            lines_read += 1
            CartItem.objects.get_or_create(
                cart=checkout.cart, product=late, defaults={"quantity": 4}
            )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(add_before_the_lines_are_read):
        cart = client.get(reverse("cart-detail")).json()

    assert lines_read
    assert sorted(line["quantity"] for line in cart["items"]) == [1, 4]
    assert (cart["totalItems"], cart["totalItemsUnique"]) == (5, 2)
