"""The carrier admin endpoints must answer, not assert.

`StoreStaffModelPermissions` is a `DjangoModelPermissions` subclass, and
DRF's `_queryset(view)` asserts that the view has a `queryset` or a
`get_queryset()` — it needs the model to build the permission codename.
On an `APIView` there was neither, so every AUTHENTICATED caller hit

    AssertionError: Cannot apply StoreStaffModelPermissions on a view
    that does not set `.queryset` or have a `.get_queryset()` method.

and got a 500. An anonymous caller was refused before that, which is why
the endpoints looked like they worked. Four views: BoxNow cancel, ACS
cancel, and both ACS pickup-list views.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework.test import APIClient

from shipping_acs.factories import AcsShipmentFactory
from shipping_boxnow.factories import BoxNowShipmentFactory
from tests.utils.staff import stamp_platform_identity
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

ROUTES = [
    ("shipping-boxnow-cancel", {"parcel_id": "1234567890"}),
    ("shipping-acs-cancel", {"voucher_no": "9001999001"}),
    ("shipping-acs-pickup-list-issue", {}),
]


@pytest.mark.parametrize(("route", "kwargs"), ROUTES)
def test_an_authenticated_caller_gets_an_answer_not_a_500(route, kwargs):
    """403 or 404 are correct answers here; a 500 never is.

    The point is that the permission RESOLVES. Whether this particular
    user is allowed, and whether the parcel exists, are separate
    questions the endpoint is now able to reach.
    """
    client = APIClient()
    client.force_authenticate(user=UserAccountFactory(num_addresses=0))

    response = client.post(reverse(route, kwargs=kwargs))

    assert response.status_code < 500, response.status_code


@pytest.mark.parametrize(("route", "kwargs"), ROUTES)
def test_an_anonymous_caller_is_still_refused(route, kwargs):
    response = APIClient().post(reverse(route, kwargs=kwargs))

    assert response.status_code in (401, 403), response.status_code


CANCELS = [
    pytest.param(
        "shipping-acs-cancel",
        AcsShipmentFactory,
        "voucher_no",
        "shipping_acs.services.voucher_repairs.AcsVoucherRepairs.cancel_voucher",
        id="acs",
    ),
    pytest.param(
        "shipping-boxnow-cancel",
        BoxNowShipmentFactory,
        "parcel_id",
        "shipping_boxnow.services.cancellation.BoxNowCancellation.cancel_shipment",
        id="boxnow",
    ),
]


def _staff_cancel(route, factory, number_field, body):
    """A store operator posts ``body`` to the cancel of a new shipment."""
    client = APIClient()
    client.force_authenticate(
        user=stamp_platform_identity(
            UserAccountFactory(
                is_superuser=True, is_staff=True, num_addresses=0
            )
        )
    )
    shipment = factory(**{number_field: "9001999001"})
    url = reverse(route, kwargs={number_field: "9001999001"})
    return shipment, client.post(url, body, format="json")


@pytest.mark.parametrize(
    ("route", "factory", "number_field", "cancel"), CANCELS
)
def test_a_body_that_is_not_an_object_is_a_400(
    route, factory, number_field, cancel
):
    with patch(cancel) as carrier:
        _, response = _staff_cancel(route, factory, number_field, ["reason"])

    assert response.status_code == 400
    assert response.json()["fields"]["nonFieldErrors"][0]["code"] == "invalid"
    carrier.assert_not_called()


@pytest.mark.parametrize(
    ("route", "factory", "number_field", "cancel"), CANCELS
)
def test_the_reason_reaches_the_carrier_service(
    route, factory, number_field, cancel
):
    with patch(cancel) as carrier:
        shipment, response = _staff_cancel(
            route, factory, number_field, {"reason": "Wrong address"}
        )

    assert response.status_code == 200
    carrier.assert_called_once_with(shipment, reason="Wrong address")


@pytest.mark.parametrize(
    ("route", "factory", "number_field", "cancel"), CANCELS
)
def test_a_reason_over_500_characters_is_a_400(
    route, factory, number_field, cancel
):
    with patch(cancel) as carrier:
        _, response = _staff_cancel(
            route, factory, number_field, {"reason": "x" * 501}
        )

    assert response.status_code == 400
    assert response.json()["fields"]["reason"][0]["code"] == "max_length"
    carrier.assert_not_called()
