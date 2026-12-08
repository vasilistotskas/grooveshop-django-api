"""An owner's PATCH to an order must not overwrite a concurrent settlement.

Regression for #932: ``BaseModelViewSet.update`` read the row outside its
transaction without a lock and then saved the whole instance, overwriting
status and payment columns written by a webhook or poll that committed in
between.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from country.factories import CountryFactory
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.serializers.order_write import OrderWriteSerializer
from pay_way.factories import PayWayFactory
from region.factories import RegionFactory
from shipping.enum.shipping_kind import ShippingKind
from tests.utils.concurrency import Worker, in_thread
from user.factories.account import UserAccountFactory

WAIT = 10

pytestmark = pytest.mark.django_db(transaction=True)


def test_owner_patch_waits_and_keeps_concurrent_settlement():
    owner = UserAccountFactory(num_addresses=0)
    country = CountryFactory()
    region = RegionFactory(country=country)
    order = OrderFactory(
        user=owner,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        payment_id="",
        shipping_kind=ShippingKind.HOME_DELIVERY,
        pay_way=PayWayFactory(active=True),
        country=country,
        region=region,
        city="Athens",
        num_order_items=0,
    )

    schema = connection.schema_name
    errors: list[BaseException] = []
    blocked = False
    writer: Worker | None = None

    def settle_concurrently() -> None:
        with schema_context(schema):
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.PROCESSING,
                payment_status=PaymentStatus.COMPLETED,
                payment_id="pi_settled",
            )

    original_update = OrderWriteSerializer.update

    def update_with_concurrent_writer(self, instance, validated_data):
        nonlocal blocked, writer
        writer = in_thread(settle_concurrently, errors)
        blocked = writer.blocked_within(WAIT)
        return original_update(self, instance, validated_data)

    client = APIClient()
    client.force_authenticate(user=owner)
    url = reverse("order-detail", kwargs={"pk": order.pk})

    with patch.object(
        OrderWriteSerializer,
        "update",
        autospec=True,
        side_effect=update_with_concurrent_writer,
    ):
        response = client.patch(url, {"city": "Thessaloniki"}, format="json")

    assert writer is not None
    writer.finish(WAIT)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    assert blocked, "concurrent settlement was not blocked by the update lock"

    order.refresh_from_db()
    assert order.status == OrderStatus.PROCESSING
    assert order.payment_status == PaymentStatus.COMPLETED
    assert order.payment_id == "pi_settled"
    assert order.city == "Thessaloniki"
