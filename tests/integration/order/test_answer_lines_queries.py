"""An order that was just changed or canceled is answered with lines nothing
prefetched: their products are still read once, whatever the lines."""

from __future__ import annotations

import re
from collections import Counter

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from order.enum.status import OrderStatus
from order.factories import OrderFactory
from order.models import Order
from order.serializers.order_detail import OrderDetailSerializer
from product.factories.product import ProductFactory
from tests.utils.youtube import VIDEO, embed
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

TABLE = re.compile(r'(?:FROM|INTO|UPDATE) "(\w+)"')
#: Read from the cache, which the tests switch off.
SETTINGS = "extra_settings_setting"


@pytest.fixture
def order() -> Order:
    order: Order = OrderFactory(
        user=UserAccountFactory(num_addresses=0),
        status=OrderStatus.PENDING,
        num_order_items=0,
    )
    _add_line(order)
    return order


def _add_line(order: Order) -> None:
    product = ProductFactory(active=True, num_images=1, num_reviews=1, stock=20)
    product.set_current_language("el")
    product.description = embed(VIDEO)
    product.save()
    order.items.create(product=product, price=product.price, quantity=1)


def _tables(queries: CaptureQueriesContext) -> Counter[str]:
    """How many queries read or wrote each table, every one counted."""
    tables = Counter(
        # A statement without one (a savepoint) by its first word.
        found[1] if (found := TABLE.search(sql)) else sql.split()[0]
        for sql in (query["sql"] for query in queries)
    )
    del tables[SETTINGS]
    return tables


def _answer(order: Order) -> dict:
    # As the endpoints that change an order hold it: nothing prefetched.
    return OrderDetailSerializer(Order.objects.get(pk=order.pk)).data


def _change(order: Order) -> dict:
    client = APIClient()
    client.force_authenticate(user=order.user)
    response = client.patch(
        reverse("order-detail", args=[order.pk]),
        {"city": "Patras"},
        format="json",
    )
    assert response.status_code == 200
    return response.json()


def test_every_line_says_which_videos_its_product_has(order):
    _add_line(order)

    assert [
        line["product"]["embedded_videos"] for line in _answer(order)["items"]
    ] == [[{"video_id": VIDEO, "made_for_kids": None}]] * 2


@pytest.mark.parametrize("ask", [_answer, _change], ids=["answer", "patch"])
def test_the_queries_are_the_same_whatever_the_lines(order, ask):
    # What a process reads once, and what the first change alone writes.
    ask(order)

    with CaptureQueriesContext(connection) as for_one:
        ask(order)
    _add_line(order)
    _add_line(order)
    with CaptureQueriesContext(connection) as for_three:
        ask(order)

    assert _tables(for_three) == _tables(for_one)
