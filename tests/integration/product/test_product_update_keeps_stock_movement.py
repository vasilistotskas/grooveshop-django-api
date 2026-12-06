"""A staff product PATCH must not overwrite a concurrent stock movement.

Regression for #932: ``BaseModelViewSet.update`` read the product row
without a lock and saved the whole instance, overwriting a concurrent
``StockManager.adjust_stock`` decrement that committed in between.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from order.inventory.stock import StockManager
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.serializers.product import ProductWriteSerializer
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db(transaction=True)


def test_product_patch_waits_and_keeps_concurrent_stock_movement():
    staff = UserAccountFactory(
        is_superuser=True,
        is_staff=True,
        num_addresses=0,
    )
    initial_stock = 10
    product = ProductFactory(
        category=ProductCategoryFactory(),
        vat=VatFactory(),
        stock=initial_stock,
        mpn="MPN-OLD",
        num_images=0,
        num_reviews=0,
    )

    schema = connection.schema_name
    errors: list[BaseException] = []
    blocked = False
    writer: threading.Thread | None = None

    def adjust_stock_concurrently() -> None:
        try:
            with schema_context(schema), transaction.atomic():
                StockManager.adjust_stock(
                    product,
                    -2,
                    reason="concurrent order",
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    original_update = ProductWriteSerializer.update

    def update_with_concurrent_writer(self, instance, validated_data):
        nonlocal blocked, writer
        writer = threading.Thread(target=adjust_stock_concurrently)
        writer.start()
        writer.join(1.0)
        blocked = writer.is_alive()
        return original_update(self, instance, validated_data)

    client = APIClient()
    client.force_authenticate(user=staff)
    url = reverse("product-detail", args=[product.pk])

    with patch.object(
        ProductWriteSerializer,
        "update",
        autospec=True,
        side_effect=update_with_concurrent_writer,
    ):
        response = client.patch(url, {"mpn": "MPN-NEW"}, format="json")

    assert writer is not None
    writer.join(20)

    assert errors == []
    assert response.status_code == status.HTTP_200_OK
    assert blocked, "concurrent stock adjustment was not blocked by the lock"

    product.refresh_from_db()
    assert product.stock == initial_stock - 2
    assert product.mpn == "MPN-NEW"
