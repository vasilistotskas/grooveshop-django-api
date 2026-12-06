"""``BaseModelViewSet.update`` locks the addressed row before reading it.

Regression for #932: verifies both the SQL order (``FOR NO KEY UPDATE``
precedes the first plain SELECT of the target table) and that a malformed
lookup key on a ``<str:pk>`` route still answers 404 rather than 500.
"""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from country.factories import CountryFactory
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from pay_way.factories import PayWayFactory
from region.factories import RegionFactory
from shipping.enum.shipping_kind import ShippingKind
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_order_patch_locks_row_before_first_select():
    owner = UserAccountFactory(num_addresses=0)
    country = CountryFactory()
    region = RegionFactory(country=country)
    order = OrderFactory(
        user=owner,
        status=OrderStatus.PENDING,
        shipping_kind=ShippingKind.HOME_DELIVERY,
        pay_way=PayWayFactory(active=True),
        country=country,
        region=region,
        city="Athens",
        num_order_items=0,
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    url = reverse("order-detail", kwargs={"pk": order.pk})

    with CaptureQueriesContext(connection) as queries:
        response = client.patch(url, {"city": "Thessaloniki"}, format="json")

    assert response.status_code == status.HTTP_200_OK

    table = Order._meta.db_table
    order_queries = [q["sql"] for q in queries if f'"{table}"' in q["sql"]]
    assert order_queries, f"no queries touched {table}"

    lock_indexes = [
        idx
        for idx, sql in enumerate(order_queries)
        if "FOR NO KEY UPDATE" in sql.upper()
    ]
    plain_select_indexes = [
        idx
        for idx, sql in enumerate(order_queries)
        if sql.lstrip().upper().startswith("SELECT")
        and "FOR NO KEY UPDATE" not in sql.upper()
    ]

    assert lock_indexes, "expected a FOR NO KEY UPDATE lock query"
    assert lock_indexes[0] == 0, (
        f"first query on {table} was not FOR NO KEY UPDATE: {order_queries[0]}"
    )
    assert plain_select_indexes, "expected a plain SELECT after the lock"
    assert lock_indexes[0] < plain_select_indexes[0]


def test_malformed_pk_on_str_route_answers_404():
    user = UserAccountFactory(num_addresses=0)
    client = APIClient()
    client.force_authenticate(user=user)
    url = reverse("notification-user-detail", kwargs={"pk": "abc"})

    response = client.patch(url, {"seen": True}, format="json")

    assert response.status_code == status.HTTP_404_NOT_FOUND
