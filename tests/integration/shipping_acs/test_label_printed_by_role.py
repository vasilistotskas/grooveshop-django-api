"""Which downloads mark an ACS voucher printed: the store's, never the
customer's, over the two label routes."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from order.factories.order import OrderFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsShipmentFactory
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

PDF = b"%PDF-1.7 label"
ROUTES = ["order", "shipment"]


def _shipment(**order_fields):
    order = OrderFactory(num_order_items=0, **order_fields)
    order.shipping_provider = ShippingProvider.objects.get(code="acs")
    order.shipping_kind = "home_delivery"
    order.save(update_fields=["shipping_provider", "shipping_kind"])
    return AcsShipmentFactory(
        order=order, voucher_no="7227895630", label_printed_at=None
    )


def _download(route, shipment, user=None, query=""):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    url = (
        reverse("order-shipment-label", kwargs={"pk": shipment.order_id})
        if route == "order"
        else reverse(
            "shipping-acs-label", kwargs={"voucher_no": shipment.voucher_no}
        )
    )
    with patch("shipping_acs.client.AcsClient") as acs_client:
        acs_client.return_value.print_voucher.return_value = PDF
        return client.get(url + query)


def _printed(shipment) -> bool:
    shipment.refresh_from_db()
    return shipment.label_printed_at is not None


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("is_staff_flag", [False, True])
def test_a_shoppers_download_never_marks_it(route, is_staff_flag):
    # A store customer's ``is_staff`` flag does not make them the store.
    shopper = UserAccountFactory(is_staff=is_staff_flag)
    shipment = _shipment(user=shopper)

    response = _download(route, shipment, user=shopper)

    assert response.status_code == status.HTTP_200_OK
    assert not _printed(shipment)


def test_a_guests_download_never_marks_it():
    shipment = _shipment(user=None)

    response = _download(
        "shipment", shipment, query=f"?uuid={shipment.order.uuid}"
    )

    assert response.status_code == status.HTTP_200_OK
    assert not _printed(shipment)


def test_the_order_route_is_closed_to_a_guest():
    shipment = _shipment(user=None)

    response = _download(
        "order", shipment, query=f"?uuid={shipment.order.uuid}"
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert not _printed(shipment)


@pytest.mark.parametrize("route", ROUTES)
def test_a_staff_download_marks_it(route):
    staff = UserAccountFactory(is_staff=True, is_superuser=True)
    shipment = _shipment(user=UserAccountFactory())

    response = _download(route, shipment, user=staff)

    assert response.status_code == status.HTTP_200_OK
    assert _printed(shipment)
