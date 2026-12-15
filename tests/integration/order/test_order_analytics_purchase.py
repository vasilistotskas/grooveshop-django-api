"""``analyticsPurchase`` on ``GET /api/v1/order/uuid/<uuid>``.

Verifies the API returns the exact GA4 purchase figures produced by
``ga4_mp.services.build_purchase_payload`` (camelCased), returns ``null``
and logs an ERROR when discount snapshots do not add up, adds zero DB
queries on a ``for_detail()`` order, and is absent from list responses.
"""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest
from django.urls import reverse
from djmoney.money import Money
from rest_framework.test import APIClient

from ga4_mp.services import build_purchase_payload
from order.accounting.taxation import ChargeKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.models.order import Order
from order.models.vat_line import OrderVatLine
from order.serializers.order_detail import OrderDetailSerializer
from product.factories.product import ProductFactory
from tests.unit.ga4_mp.conftest import ga4_context, micros_ago
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _order_with_discount(user):
    order = OrderFactory(
        user=user,
        num_order_items=0,
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        shipping_price=Money("4.50", "EUR"),
        discount_amount=Money("24.80", "EUR"),
        metadata={"ga4": ga4_context()},
    )
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(num_images=0, num_reviews=0),
        price=Money("124.00", "EUR"),
        quantity=1,
        vat_rate=Decimal("24.0"),
        discount_allocation=Money("24.80", "EUR"),
        product_name="Olive oil",
    )
    OrderVatLine.objects.create(
        order=order,
        item=item,
        kind=ChargeKind.GOODS,
        vat_rate=Decimal("24.0"),
        net=Decimal("80.00"),
        vat=Decimal("19.20"),
    )
    OrderVatLine.objects.create(
        order=order,
        kind=ChargeKind.SHIPPING,
        vat_rate=Decimal("24.0"),
        net=Decimal("3.63"),
        vat=Decimal("0.87"),
    )
    return order


def test_retrieve_by_uuid_returns_analytics_purchase_matching_payload():
    user = UserAccountFactory(num_addresses=0)
    order = _order_with_discount(user)
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(
        reverse("order-retrieve-by-uuid", kwargs={"uuid": str(order.uuid)})
    )

    assert response.status_code == 200
    payload = build_purchase_payload(
        order, order.metadata["ga4"], purchased_at_micros=micros_ago(minutes=1)
    )
    params = payload["events"][0]["params"]
    expected = {
        "currency": params["currency"],
        "value": params["value"],
        "tax": params["tax"],
        "shipping": params["shipping"],
        "items": [
            {
                "itemId": item["item_id"],
                "itemName": item["item_name"],
                "quantity": item["quantity"],
                "price": item["price"],
                **(
                    {"discount": item["discount"]} if "discount" in item else {}
                ),
            }
            for item in params["items"]
        ],
    }
    assert response.json()["analyticsPurchase"] == expected
    assert expected["shipping"] == 3.63
    assert expected["tax"] == 20.07


def test_retrieve_by_uuid_returns_null_and_logs_error_for_broken_snapshots(
    caplog,
):
    user = UserAccountFactory(num_addresses=0)
    order = OrderFactory(
        user=user,
        num_order_items=0,
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        discount_amount=Money("10.00", "EUR"),
    )
    OrderItemFactory(
        order=order,
        product=ProductFactory(num_images=0, num_reviews=0),
        price=Money("50.00", "EUR"),
        quantity=1,
        vat_rate=Decimal("24.0"),
        discount_allocation=Money("0.00", "EUR"),
    )
    client = APIClient()
    client.force_authenticate(user=user)

    with caplog.at_level(logging.ERROR):
        response = client.get(
            reverse("order-retrieve-by-uuid", kwargs={"uuid": str(order.uuid)})
        )

    assert response.status_code == 200
    assert response.json()["analyticsPurchase"] is None
    assert any(
        record.levelno == logging.ERROR and str(order.pk) in record.getMessage()
        for record in caplog.records
    )


def test_retrieve_by_uuid_query_count_and_zero_extra_queries(
    django_assert_num_queries, django_assert_max_num_queries
):
    user = UserAccountFactory(num_addresses=0)
    order = OrderFactory(
        user=user,
        num_order_items=0,
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
    )
    for _ in range(3):
        OrderItemFactory(
            order=order,
            product=ProductFactory(num_images=0, num_reviews=0),
            vat_rate=Decimal("24.0"),
        )

    fetched = Order.objects.for_detail().get(pk=order.pk)
    serializer = OrderDetailSerializer()
    with django_assert_num_queries(0):
        figures = serializer.get_analytics_purchase(fetched)
    assert figures is not None
    assert len(figures["items"]) == 3

    client = APIClient()
    client.force_authenticate(user=user)
    with django_assert_max_num_queries(25):
        response = client.get(
            reverse("order-retrieve-by-uuid", kwargs={"uuid": str(order.uuid)})
        )
    assert response.status_code == 200
    assert response.json()["analyticsPurchase"] is not None


def test_order_list_does_not_include_analytics_purchase():
    user = UserAccountFactory(num_addresses=0)
    _order_with_discount(user)
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(reverse("order-list"))

    assert response.status_code == 200
    assert "analyticsPurchase" not in response.json()["results"][0]
