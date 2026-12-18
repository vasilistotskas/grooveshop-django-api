"""A carrier shipment that locks its order's delivery is not deleted.

The lock is read from the shipment row (``order.edit_rules``): a deleted row
leaves an order with no shipment, whose address is free to change while the
courier still holds the parcel. Refused where the row is deleted (a
``pre_delete`` receiver, so ``delete()``, a queryset's ``delete()`` and the
admin's bulk action are all covered) and in the admin's delete permission.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import ProtectedError
from django.test import RequestFactory
from django.urls import reverse

from shipping.services import ShippingService
from shipping_acs.models import AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tests.utils.orders import registered_admin
from tests.utils.voucher_states import order_with_voucher

MODELS = {"acs": AcsShipment, "boxnow": BoxNowShipment}

#: A voucher or parcel, a request that may have reached the carrier, a
#: creation handed to staff, a parcel BoxNow may still hold.
LIVE = [
    ("acs", "live"),
    ("acs", "claim"),
    ("acs", "unknown"),
    ("acs", "canceled_unknown"),
    ("boxnow", "live"),
    ("boxnow", "claim"),
    ("boxnow", "uncertain"),
    ("boxnow", "handed_to_staff"),
    ("boxnow", "canceled_cancel_pending"),
    ("boxnow", "canceled_with_orphan"),
]
#: Nothing at the carrier: not requested, canceled, or settled.
FREE = [
    ("acs", None),
    ("acs", "canceled"),
    ("acs", "held"),
    ("boxnow", None),
    ("boxnow", "canceled"),
    ("boxnow", "cleared"),
    ("boxnow", "canceled_resolved"),
]

pytestmark = pytest.mark.django_db


def _superuser_request():
    request = RequestFactory().get("/")
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)
    return request


def _changelist(carrier: str) -> str:
    return reverse(
        f"admin:{MODELS[carrier]._meta.label_lower.replace('.', '_')}_changelist"
    )


def _bulk_delete(client, carrier: str, shipment):
    """The admin's "delete selected" action, confirmed."""
    return client.post(
        _changelist(carrier),
        {
            "action": "delete_selected",
            "_selected_action": [shipment.pk],
            "post": "yes",
        },
    )


@pytest.mark.parametrize(("carrier", "state"), LIVE)
class TestALiveShipmentStays:
    def test_deleting_the_row_is_refused(self, carrier, state):
        order = order_with_voucher(carrier, state)
        shipment = MODELS[carrier].objects.get(order=order)

        with pytest.raises(ProtectedError), transaction.atomic():
            shipment.delete()

        assert MODELS[carrier].objects.filter(pk=shipment.pk).exists()
        assert ShippingService.has_live_voucher(order)

    def test_deleting_a_queryset_is_refused(self, carrier, state):
        order = order_with_voucher(carrier, state)

        with pytest.raises(ProtectedError), transaction.atomic():
            MODELS[carrier].objects.filter(order=order).delete()

        assert MODELS[carrier].objects.filter(order=order).exists()

    def test_the_admin_offers_no_delete(self, carrier, state):
        order = order_with_voucher(carrier, state)
        shipment = MODELS[carrier].objects.get(order=order)
        shipment_admin = registered_admin(MODELS[carrier])
        request = _superuser_request()

        assert shipment_admin.has_delete_permission(request, shipment) is False

    def test_the_bulk_action_deletes_nothing(
        self, carrier, state, staff_client
    ):
        order = order_with_voucher(carrier, state)
        shipment = MODELS[carrier].objects.get(order=order)

        _bulk_delete(staff_client, carrier, shipment)

        assert MODELS[carrier].objects.filter(pk=shipment.pk).exists()


@pytest.mark.parametrize(("carrier", "state"), FREE)
class TestAShipmentWithNothingAtTheCarrierIsDeleted:
    def test_deleting_the_row_works(self, carrier, state):
        order = order_with_voucher(carrier, state)
        shipment = MODELS[carrier].objects.get(order=order)

        shipment.delete()

        assert not MODELS[carrier].objects.filter(order=order).exists()

    def test_the_admin_offers_delete(self, carrier, state):
        order = order_with_voucher(carrier, state)
        shipment = MODELS[carrier].objects.get(order=order)
        shipment_admin = registered_admin(MODELS[carrier])

        assert shipment_admin.has_delete_permission(
            _superuser_request(), shipment
        )
