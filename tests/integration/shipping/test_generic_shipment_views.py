"""Integration tests for the Phase 3 provider-agnostic shipment views.

* ``GET /order/{id}/shipment_label`` — looks up the order's carrier
  adapter and streams the label PDF.
* ``POST /order/{id}/shipment_cancel`` — admin-only cancellation.

Both endpoints exercise the registry dispatch path, and they are the
only order-scoped label and cancel routes: the per-carrier
``boxnow_label`` / ``acs_label`` / ``boxnow_cancel`` / ``acs_cancel``
order actions were removed (#581).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import NoReverseMatch, reverse
from rest_framework import status
from rest_framework.test import APIClient

from order.factories.order import OrderFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsShipmentFactory
from shipping_boxnow.factories import BoxNowShipmentFactory
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _attach_acs_shipment(order, voucher_no="7227891234"):
    acs = ShippingProvider.objects.get(code="acs")
    order.shipping_provider = acs
    order.shipping_kind = "home_delivery"
    order.save(update_fields=["shipping_provider", "shipping_kind"])
    return AcsShipmentFactory(order=order, voucher_no=voucher_no)


def test_shipment_label_404_when_no_provider_attached():
    user = UserAccountFactory()
    order = OrderFactory(user=user)

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        reverse("order-shipment-label", kwargs={"pk": order.id})
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_shipment_label_dispatches_to_acs_adapter():
    user = UserAccountFactory()
    order = OrderFactory(user=user)
    _attach_acs_shipment(order)

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        "shipping_acs.services.documents.AcsDocuments.fetch_label_bytes"
    ) as mock_fetch:
        mock_fetch.return_value = b"%PDF-1.7 fake bytes"
        response = client.get(
            reverse("order-shipment-label", kwargs={"pk": order.id})
        )

    assert response.status_code == status.HTTP_200_OK
    assert response["Content-Type"] == "application/pdf"
    assert mock_fetch.called


PDF = b"%PDF-1.7 fake bytes"


def _attach_boxnow_shipment(order, **shipment):
    order.shipping_provider = ShippingProvider.objects.get(code="boxnow")
    order.shipping_kind = "pickup_point"
    order.save(update_fields=["shipping_provider", "shipping_kind"])
    return BoxNowShipmentFactory(order=order, **shipment)


def _get_label(order):
    client = APIClient()
    client.force_authenticate(user=order.user)
    return client.get(
        reverse("order-shipment-label", kwargs={"pk": order.id}),
        HTTP_ACCEPT_LANGUAGE="en",
    )


def _assert_no_label_yet(response):
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {
        "detail": "No carrier shipment found for this order.",
        "code": "shipment_missing",
    }


def test_shipment_label_404_until_acs_mints_the_voucher():
    order = OrderFactory(user=UserAccountFactory(), num_order_items=0)
    _attach_acs_shipment(order, voucher_no=None)

    with patch("shipping_acs.client.AcsClient") as acs_client:
        response = _get_label(order)

    _assert_no_label_yet(response)
    acs_client.assert_not_called()


def test_shipment_label_404_until_boxnow_assigns_the_parcel():
    order = OrderFactory(user=UserAccountFactory(), num_order_items=0)
    _attach_boxnow_shipment(order, parcel_id=None)

    with (
        patch("shipping_boxnow.client.BoxNowClient") as boxnow_client,
        patch(
            "shipping_boxnow.services.labels.django_cache.cache"
        ) as label_cache,
    ):
        response = _get_label(order)

    _assert_no_label_yet(response)
    label_cache.get.assert_not_called()
    boxnow_client.assert_not_called()


def test_shipment_label_streams_the_acs_voucher():
    order = OrderFactory(user=UserAccountFactory(), num_order_items=0)
    shipment = _attach_acs_shipment(order, voucher_no="7227895630")

    with patch("shipping_acs.client.AcsClient") as acs_client:
        acs_client.return_value.print_voucher.return_value = PDF
        response = _get_label(order)

    assert response.status_code == status.HTTP_200_OK
    assert response["Content-Type"] == "application/pdf"
    assert b"".join(response.streaming_content) == PDF
    assert acs_client.return_value.print_voucher.call_args.args == (
        shipment.voucher_no,
    )


def test_shipment_label_streams_the_boxnow_voucher():
    order = OrderFactory(user=UserAccountFactory(), num_order_items=0)
    shipment = _attach_boxnow_shipment(order, parcel_id="9200005630")

    with patch("shipping_boxnow.client.BoxNowClient") as boxnow_client:
        boxnow_client.return_value.fetch_parcel_label.return_value = PDF
        response = _get_label(order)

    assert response.status_code == status.HTTP_200_OK
    assert response["Content-Type"] == "application/pdf"
    assert b"".join(response.streaming_content) == PDF
    boxnow_client.return_value.fetch_parcel_label.assert_called_once_with(
        shipment.parcel_id
    )


def test_shipment_cancel_admin_only():
    user = UserAccountFactory(is_staff=False)
    order = OrderFactory(user=user)
    _attach_acs_shipment(order)

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.post(
        reverse("order-shipment-cancel", kwargs={"pk": order.id})
    )
    assert response.status_code in (
        status.HTTP_403_FORBIDDEN,
        status.HTTP_401_UNAUTHORIZED,
    )


def test_shipment_cancel_dispatches_to_acs_adapter_for_admin():
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin)
    _attach_acs_shipment(order)

    client = APIClient()
    client.force_authenticate(user=admin)

    with patch(
        "shipping_acs.services.voucher_repairs.AcsVoucherRepairs.cancel_voucher"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id}),
            {"reason": "customer changed mind"},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    assert mock_cancel.called


def test_shipment_cancel_dispatches_to_boxnow_adapter_for_admin():
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    shipment = _attach_boxnow_shipment(order, parcel_id="9200005631")

    client = APIClient()
    client.force_authenticate(user=admin)

    with patch(
        "shipping_boxnow.services.cancellation.BoxNowCancellation.cancel_shipment"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id}),
            {"reason": "customer changed mind"},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    mock_cancel.assert_called_once_with(
        shipment, reason="customer changed mind"
    )


def test_shipment_cancel_accepts_empty_body():
    """#935 Imp3: reason is optional and defaults to empty string."""
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    shipment = _attach_boxnow_shipment(order, parcel_id="9200005633")

    client = APIClient()
    client.force_authenticate(user=admin)

    with patch(
        "shipping_boxnow.services.cancellation.BoxNowCancellation.cancel_shipment"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id})
        )

    assert response.status_code == status.HTTP_200_OK
    mock_cancel.assert_called_once_with(shipment, reason="")


@pytest.mark.parametrize(
    "bad_reason",
    [["not", "a", "string"], {"nested": "dict"}, True],
)
def test_shipment_cancel_rejects_non_string_reason(bad_reason):
    """#935 Imp3: a non-string reason answers 400 with field errors."""
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    _attach_boxnow_shipment(order, parcel_id="9200005634")

    client = APIClient()
    client.force_authenticate(user=admin)

    with patch(
        "shipping_boxnow.services.cancellation.BoxNowCancellation.cancel_shipment"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id}),
            {"reason": bad_reason},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert body["code"] == "invalid"
    assert body["fields"]["reason"][0]["code"] == "invalid"
    mock_cancel.assert_not_called()


def test_shipment_cancel_rejects_reason_exceeding_max_length():
    """#935 Imp3: reason is bounded to 500 characters."""
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    _attach_boxnow_shipment(order, parcel_id="9200005635")

    client = APIClient()
    client.force_authenticate(user=admin)

    with patch(
        "shipping_boxnow.services.cancellation.BoxNowCancellation.cancel_shipment"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id}),
            {"reason": "x" * 501},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.json()
    assert body["code"] == "max_length"
    assert body["fields"]["reason"][0]["code"] == "max_length"
    mock_cancel.assert_not_called()


@pytest.mark.parametrize(
    ("method", "action"),
    [
        ("get", "boxnow_label"),
        ("get", "acs_label"),
        ("post", "boxnow_cancel"),
        ("post", "acs_cancel"),
    ],
)
def test_the_per_carrier_order_routes_are_gone(method, action):
    """``shipment_label`` and ``shipment_cancel`` serve both carriers;
    the per-carrier order actions no longer exist (#581)."""
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    _attach_boxnow_shipment(order, parcel_id="9200005632")

    with pytest.raises(NoReverseMatch):
        reverse(f"order-{action.replace('_', '-')}", kwargs={"pk": order.id})

    client = APIClient()
    client.force_authenticate(user=admin)
    detail = reverse("order-detail", kwargs={"pk": order.id})
    response = getattr(client, method)(f"{detail}/{action}")

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_shipment_cancel_404_when_the_carrier_has_no_shipment():
    """A carrier is attached but no parcel was ever booked: nothing to
    cancel, and the carrier API is never called."""
    admin = UserAccountFactory(is_staff=True, is_superuser=True)
    order = OrderFactory(user=admin, num_order_items=0)
    order.shipping_provider = ShippingProvider.objects.get(code="acs")
    order.shipping_kind = "home_delivery"
    order.save(update_fields=["shipping_provider", "shipping_kind"])

    client = APIClient()
    client.force_authenticate(user=admin)
    with patch(
        "shipping_acs.services.voucher_repairs.AcsVoucherRepairs.cancel_voucher"
    ) as mock_cancel:
        response = client.post(
            reverse("order-shipment-cancel", kwargs={"pk": order.id}),
            {"reason": "never shipped"},
            format="json",
            HTTP_ACCEPT_LANGUAGE="en",
        )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["detail"] == (
        "No carrier shipment found for this order."
    )
    mock_cancel.assert_not_called()


def test_order_detail_exposes_shipment_provider_code():
    """The new SerializerMethodField returns 'acs' / 'boxnow' / null
    so frontends can switch on a single key."""
    user = UserAccountFactory()
    order = OrderFactory(user=user)
    _attach_acs_shipment(order)

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(reverse("order-detail", kwargs={"pk": order.id}))

    assert response.status_code == status.HTTP_200_OK
    assert response.json().get("shipmentProviderCode") == "acs"


def test_order_detail_shipment_field_returns_acs_payload():
    user = UserAccountFactory()
    order = OrderFactory(user=user)
    _attach_acs_shipment(order)

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(reverse("order-detail", kwargs={"pk": order.id}))

    body = response.json()
    shipment = body.get("shipment")
    assert shipment is not None
    # The payload is the AcsShipmentDetailSerializer dict — check for
    # a known camel-cased field that survives the renderer.
    assert "voucherNo" in shipment or "voucher_no" in shipment
