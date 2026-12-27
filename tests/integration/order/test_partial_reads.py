"""An order read in part, or read again, knows what its row holds.

``Order`` tells a transition by comparing each of ``TRACKED_FIELDS`` with the
value the row was read with. Reading a deferred one to note it built another
partial order, which read the next, until the stack ended.
"""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.signals import order_status_changed
from pay_way.factories import PayWayFactory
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
