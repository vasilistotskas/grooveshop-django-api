"""An order's status changes only through the admin actions.

Production orders 242 and 213 (2026-09-08) were canceled by picking
CANCELED in the change form's status dropdown. The form wrote the column
straight to the row, so ``OrderCancellation.cancel_order`` never ran: no stock
restored, no reservation released, and the transition table in
``update_order_status`` was bypassed too (any status could follow any
other). The field is now read-only and every transition is an action
routed through the service.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from djmoney.money import Money

from order.admin.bulk_question import CONFIRMED, as_shown
from order.admin.order import OrderAdmin
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.inventory.stock import StockManager
from order.models.order import Order
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.viva import CANCEL_REFUSED, FakeVivaApi

pytestmark = pytest.mark.django_db


def _admin():
    return OrderAdmin(Order, AdminSite())


def _request(*orders):
    # The page that asks first was answered (``order.admin.bulk_question``).
    request = RequestFactory().post(
        "/", {CONFIRMED: [as_shown(o) for o in orders]}
    )
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    return request


def _order(status, payment_status=PaymentStatus.PENDING):
    return OrderFactory(
        status=status,
        payment_status=payment_status,
        pay_way=PayWayFactory(),
        num_order_items=0,
    )


def test_the_change_form_cannot_edit_status():
    order = _order(OrderStatus.PENDING)
    admin = _admin()

    assert "status" in admin.get_readonly_fields(_request(), order)
    form_class = admin.get_form(_request(), order)
    assert "status" not in form_class.base_fields


@pytest.mark.parametrize(
    "field", ["payment_status", "payment_id", "payment_method"]
)
def test_the_change_form_cannot_edit_the_payment(field):
    """A payment changes only through the ledger and the service paths: a
    form save wrote COMPLETED (or another intent's id) straight onto the
    row, with no charge behind it."""
    order = _order(OrderStatus.PENDING)
    admin = _admin()

    assert field in admin.get_readonly_fields(_request(), order)
    assert field not in admin.get_form(_request(), order).base_fields


def test_cancel_action_restores_the_stock_the_order_took():
    product = ProductFactory(stock=10, num_images=0, num_reviews=0)
    order = _order(OrderStatus.PROCESSING)
    StockManager.decrement_stock(
        product_id=product.id, quantity=2, order_id=order.id
    )
    product.refresh_from_db()
    assert product.stock == 8

    with patch.object(OrderAdmin, "message_user"):
        _admin().mark_as_canceled(
            _request(order), Order.objects.filter(pk=order.pk)
        )

    order.refresh_from_db()
    product.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    assert product.stock == 10


def test_returned_action_uses_the_transition_table_and_keeps_stock():
    """RETURNED leaves stock alone on purpose — the goods come back days
    later and may be damaged (docs/order/shipping-acs.md §5.1) — so the action
    must not restock, only move the status the legal way."""
    product = ProductFactory(stock=10, num_images=0, num_reviews=0)
    shipped = _order(OrderStatus.SHIPPED)
    StockManager.decrement_stock(
        product_id=product.id, quantity=1, order_id=shipped.id
    )
    pending = _order(OrderStatus.PENDING)

    with patch.object(OrderAdmin, "message_user") as message:
        _admin().mark_as_returned(
            _request(shipped, pending),
            Order.objects.filter(pk__in=[shipped.pk, pending.pk]),
        )

    shipped.refresh_from_db()
    pending.refresh_from_db()
    product.refresh_from_db()
    assert shipped.status == OrderStatus.RETURNED
    # An unpaid return settles its payment (``Order.settle_unpaid_payment``).
    assert shipped.payment_status == PaymentStatus.CANCELED
    assert product.stock == 9
    # PENDING → RETURNED is not a legal transition: skipped and reported.
    assert pending.status == OrderStatus.PENDING
    assert message.call_count == 2


def test_refunded_action_only_follows_a_return():
    returned = _order(OrderStatus.RETURNED, PaymentStatus.REFUNDED)
    completed = _order(OrderStatus.COMPLETED, PaymentStatus.COMPLETED)

    with patch.object(OrderAdmin, "message_user"):
        _admin().mark_as_refunded(
            _request(returned, completed),
            Order.objects.filter(pk__in=[returned.pk, completed.pk]),
        )

    returned.refresh_from_db()
    completed.refresh_from_db()
    assert returned.status == OrderStatus.REFUNDED
    assert completed.status == OrderStatus.COMPLETED


def _paid_viva_order():
    return OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        payment_id="b1a3067c-321b-4ec6-bc9d-1778aef2a19d",
        amount_due=Money(Decimal("21.10"), "EUR"),
        pay_way=PayWayFactory.create_online_payment("viva_wallet"),
        num_order_items=0,
    )


def test_cancel_action_says_so_when_the_refund_did_not_go_through():
    """The order is canceled either way; "marked as canceled" alone would
    read as a finished job while the money is still with the shop."""
    order = _paid_viva_order()

    with (
        FakeVivaApi(cancel=(200, CANCEL_REFUSED)),
        patch.object(OrderAdmin, "message_user") as message,
    ):
        _admin().mark_as_canceled(
            _request(order), Order.objects.filter(pk=order.pk)
        )

    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    assert order.payment_status == PaymentStatus.COMPLETED
    assert message.call_count == 2
    assert message.call_args_list[-1].kwargs == {"level": "error"}


def test_cancel_action_stays_quiet_when_the_refund_went_through():
    order = _paid_viva_order()

    with FakeVivaApi(), patch.object(OrderAdmin, "message_user") as message:
        _admin().mark_as_canceled(
            _request(order), Order.objects.filter(pk=order.pk)
        )

    order.refresh_from_db()
    assert order.payment_status == PaymentStatus.REFUNDED
    assert message.call_count == 1
