"""Every settlement entry point locks the order's cart before the order.

Checkout takes the cart row, then the order (``order_to_resume``), and a
settlement that took them the other way round could deadlock against it
(#839). The order is read off the SQL each entry point issues, the only
place the lock order exists.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from djmoney.money import Money

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.item import OrderItem
from order.payments import stripe_settlement
from order.payments.service import PaymentSettlementService
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.sql_locks import first_lock_position
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def stripe_order():
    user = UserAccountFactory(num_addresses=0)
    product = ProductFactory(num_images=0, num_reviews=0)
    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=product, quantity=1)
    order = OrderFactory(
        user=user,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        payment_id="pi_lock_order",
        metadata={"cart_snapshot": {"cart_uuid": str(cart.uuid)}},
    )
    OrderItem.objects.create(
        order=order,
        product=product,
        quantity=1,
        price=Money(Decimal("10.00"), "EUR"),
        sort_order=1,
    )
    return order


def _assert_cart_then_order(queries):
    cart_at = first_lock_position(queries, "cart_cart")
    order_at = first_lock_position(queries, "order_order")
    assert cart_at is not None
    assert order_at is not None
    assert cart_at < order_at


def test_a_succeeded_payment_intent_locks_the_cart_first(stripe_order):
    with CaptureQueriesContext(connection) as ctx:
        PaymentSettlementService.handle_payment_succeeded(
            "pi_lock_order",
            captured=stripe_order.calculate_order_total_amount(),
        )
    _assert_cart_then_order(ctx.captured_queries)


def test_a_checkout_session_read_back_locks_the_cart_first(stripe_order):
    with CaptureQueriesContext(connection) as ctx:
        stripe_settlement.settle_checkout_session(
            stripe_order.pk,
            session_id="cs_lock_order",
            payment_intent_id="pi_lock_order",
            captured=stripe_order.calculate_order_total_amount(),
        )
    _assert_cart_then_order(ctx.captured_queries)


def test_a_sign_in_merge_locks_the_carts_before_the_orders():
    from unittest.mock import MagicMock

    from django.test import RequestFactory

    from cart.services import CartService

    product = ProductFactory(num_images=0, num_reviews=0)
    guest_cart = CartFactory(user=None, num_cart_items=0)
    CartItemFactory(cart=guest_cart, product=product, quantity=1)
    OrderFactory(
        user=None,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        num_order_items=0,
        metadata={"cart_snapshot": {"cart_uuid": str(guest_cart.uuid)}},
    )
    request = RequestFactory().get("/")
    request.user = UserAccountFactory(num_addresses=0)
    request.META["HTTP_X_CART_ID"] = str(guest_cart.uuid)
    request.session = MagicMock()

    with CaptureQueriesContext(connection) as ctx:
        CartService(request=request)
    _assert_cart_then_order(ctx.captured_queries)
