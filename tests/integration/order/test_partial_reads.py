"""An order read in part, or read again, knows what its row holds.

``Order`` tells a transition by comparing each of ``TRACKED_FIELDS`` with the
value the row was read with. Reading a deferred one to note it built another
partial order, which read the next, until the stack ended.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment_poll import PaymentPollService
from order.signals import order_status_changed
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_boxnow.services.tracking import BoxNowTracking
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def order():
    return OrderFactory(
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
    )


@pytest.fixture
def transitions():
    """The status changes announced, in order."""
    seen = []

    def note(sender, old_status, new_status, **kwargs):
        seen.append((old_status, new_status))

    order_status_changed.connect(note)
    yield seen
    order_status_changed.disconnect(note)


@pytest.mark.parametrize("name", [*Order.TRACKED_FIELDS, "email", "city"])
def test_an_order_read_without_a_column_loads_it_when_asked(
    order, name, django_assert_num_queries
):
    partial = Order.objects.only("id").get(pk=order.pk)

    with django_assert_num_queries(1):
        assert getattr(partial, name) == getattr(order, name)


def test_one_column_is_read_again_alone(order):
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.PROCESSING, city="Volos"
    )
    city = order.city

    order.refresh_from_db(fields=["status"])

    assert (order.status, order.city) == (OrderStatus.PROCESSING, city)


def test_the_way_to_pay_is_read_again_by_either_name(order):
    other = PayWayFactory()
    Order.objects.filter(pk=order.pk).update(pay_way=other)

    for name in ("pay_way", "pay_way_id"):
        partial = Order.objects.only("id").get(pk=order.pk)
        partial.refresh_from_db(fields=[name])
        assert partial._original_pay_way_id == other.pk


def test_a_change_someone_else_made_is_not_announced_again(order, transitions):
    seen_before = Order.objects.get(pk=order.pk)
    order.status = OrderStatus.PROCESSING
    order.save()

    seen_before.refresh_from_db()
    seen_before.save()

    assert transitions == [(OrderStatus.PENDING, OrderStatus.PROCESSING)]


@pytest.fixture
def stale():
    """An order read as SHIPPED, which somebody else has since delivered."""
    other = OrderFactory(
        num_order_items=0,
        status=OrderStatus.SHIPPED,
        payment_status=PaymentStatus.COMPLETED,
    )
    read_before = Order.objects.get(pk=other.pk)
    other.status = OrderStatus.DELIVERED
    other.save()
    return read_before


@pytest.mark.parametrize("silent", [True, False])
def test_completing_an_order_read_before_its_delivery_tells_only_that(
    stale, transitions, silent
):
    transitions.clear()

    done = OrderLifecycleService.maybe_advance_to_completed(
        stale, silent_for_customer=silent
    )

    assert done.status == OrderStatus.COMPLETED
    assert transitions == [(OrderStatus.DELIVERED, OrderStatus.COMPLETED)]


def test_a_return_keeps_a_payment_that_came_since_the_order_was_read():
    order = OrderFactory(
        num_order_items=0,
        status=OrderStatus.SHIPPED,
        payment_status=PaymentStatus.PENDING,
    )
    read_before = Order.objects.get(pk=order.pk)
    order.payment_status = PaymentStatus.COMPLETED
    order.save()

    OrderLifecycleService.update_order_status(read_before, OrderStatus.RETURNED)

    order.refresh_from_db()
    assert (order.status, order.payment_status, order.closed_unpaid_at) == (
        OrderStatus.RETURNED,
        PaymentStatus.COMPLETED,
        None,
    )


def test_a_status_the_row_has_already_is_not_announced(stale, transitions):
    transitions.clear()

    OrderLifecycleService.update_order_status(stale, OrderStatus.DELIVERED)
    stale.save()

    assert transitions == []


@pytest.mark.parametrize(
    "advance",
    [
        AcsOrderStatus._advance_pending_order_to_processing,
        BoxNowTracking._advance_pending_order_to_processing,
    ],
)
def test_a_voucher_moves_an_order_put_back_to_pending(transitions, advance):
    other = OrderFactory(num_order_items=0, status=OrderStatus.SHIPPED)
    read_before = Order.objects.get(pk=other.pk)
    Order.objects.filter(pk=other.pk).update(status=OrderStatus.PENDING)

    advance(read_before)

    assert transitions == [(OrderStatus.PENDING, OrderStatus.PROCESSING)]


def test_a_payment_somebody_else_recorded_is_not_this_orders_change(order):
    """Both ways a service hands the caller the payment state of the row."""
    polled = Order.objects.get(pk=order.pk)
    Order.objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.COMPLETED
    )

    PaymentPollService._apply_polled_payment_status(
        polled, PaymentStatus.FAILED
    )

    assert polled.payment_status == PaymentStatus.COMPLETED
    with mock.patch("order.signals.handlers.record_order_changed") as told:
        polled.save()
    told.assert_not_called()


def test_a_confirmed_transfer_is_not_told_again_by_the_callers_order(
    transitions,
):
    order = OrderFactory(
        num_order_items=1,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        pay_way=PayWayFactory(settlement=PaySettlement.OFFLINE_TRANSFER),
    )
    order.amount_due = order.calculate_order_total_amount()
    order.save()

    OfflineSettlementService.confirm_offline_payment(
        order, amount=order.amount_due, reference="T1", confirmed_by="staff"
    )
    order.save()

    assert order.payment_status == PaymentStatus.COMPLETED
    assert transitions == [(OrderStatus.PENDING, OrderStatus.PROCESSING)]


def test_a_status_not_written_yet_is_told_by_the_save_that_writes_it(
    order, transitions
):
    order.status = OrderStatus.PROCESSING
    order.save(update_fields=["metadata"])
    assert transitions == []

    order.save(update_fields=["status"])

    order.refresh_from_db()
    assert order.status == OrderStatus.PROCESSING
    assert order.status_updated_at is not None
    assert transitions == [(OrderStatus.PENDING, OrderStatus.PROCESSING)]


def test_a_partial_order_saved_whole_says_when(order):
    long_ago = timezone.now() - timedelta(days=3)
    Order.objects.filter(pk=order.pk).update(updated_at=long_ago)
    partial = Order.objects.only("id").get(pk=order.pk)

    partial.status = OrderStatus.PROCESSING
    partial.save()

    order.refresh_from_db()
    assert order.updated_at > long_ago + timedelta(days=2)


def test_the_columns_to_write_may_be_named_by_anything_that_yields_them(
    order, transitions
):
    order.status = OrderStatus.PROCESSING
    order.save(update_fields=(name for name in ["status"]))

    order.refresh_from_db()
    assert order.status == OrderStatus.PROCESSING
    assert transitions == [(OrderStatus.PENDING, OrderStatus.PROCESSING)]


@pytest.mark.parametrize("read_first", [True, False])
def test_a_status_set_on_a_partial_order_is_a_transition(
    order, transitions, read_first
):
    partial = Order.objects.only("id").get(pk=order.pk)
    if read_first:
        assert partial.status == OrderStatus.PENDING

    partial.status = OrderStatus.CANCELED
    partial.save(update_fields=["status"])

    order.refresh_from_db()
    assert order.status == OrderStatus.CANCELED
    # What ``save()`` does for a closing order was done as well.
    assert order.payment_status == PaymentStatus.CANCELED
    assert order.status_updated_at is not None
    assert transitions == [(OrderStatus.PENDING, OrderStatus.CANCELED)]


@pytest.mark.parametrize("guest", [True, False])
def test_the_lists_row_action_shows_the_customers_orders(guest):
    order = OrderFactory(
        num_order_items=0,
        user=None if guest else UserAccountFactory(),
        email="nikos+orders@example.com",
    )
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )

    response = client.get(
        reverse("admin:order_order_view_customer_orders_row", args=[order.pk])
    )

    assert response.status_code == 302
    orders = reverse("admin:order_order_changelist")
    assert response["Location"] == (
        f"{orders}?q=nikos%2Borders%40example.com"
        if guest
        else f"{orders}?user__id__exact={order.user_id}"
    )
