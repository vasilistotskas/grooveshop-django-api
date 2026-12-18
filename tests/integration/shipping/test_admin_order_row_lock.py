"""A save in the admin of an order, or of a carrier shipment, holds the
order's row lock from before the object is read to the commit, as the API's
``PUT``/``PATCH`` does, and a booked shipment cannot be moved to another
order.

The carrier paths take the order row (``shipping.locks``) before they write
a voucher or stamp a claim. The edit rules read the voucher
(``order.edit_rules``): a form judged without the lock could be written over
a voucher saved in between.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.test import Client, RequestFactory
from django.urls import reverse
from django_tenants.utils import schema_context

from order.admin.order import OrderAdmin
from order.factories.order import OrderFactory
from order.models.order import Order
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.models import AcsShipment
from shipping_boxnow.admin import BoxNowShipmentAdmin
from shipping_boxnow.models import BoxNowShipment
from tests.utils.admin_forms import submit_change_page
from tests.utils.concurrency import in_thread
from tests.utils.orders import registered_admin, shipment_change_form
from tests.utils.voucher_states import order_with_voucher

#: Seconds a probing thread has to finish.
WAIT = 10

#: PostgreSQL's ``lock_not_available``: what ``NOWAIT`` answers.
LOCK_NOT_AVAILABLE = "55P03"


@pytest.fixture
def staff_client():
    user = get_user_model().objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


def _order_page(order):
    return (
        reverse("admin:order_order_change", args=[order.pk]),
        {"customer_notes": "Call before delivery"},
    )


def _acs_page(order):
    shipment = AcsShipment.objects.get(order=order)
    return (
        reverse("admin:shipping_acs_acsshipment_change", args=[shipment.pk]),
        {"weight_grams": 700},
    )


def _boxnow_page(order):
    shipment = BoxNowShipment.objects.get(order=order)
    return (
        reverse(
            "admin:shipping_boxnow_boxnowshipment_change", args=[shipment.pk]
        ),
        {"weight_grams": 700},
    )


#: What each admin saves, the page it saves on and a change that save makes.
SAVES = {
    "order": (OrderAdmin, "acs", _order_page),
    "acs": (AcsShipmentAdmin, "acs", _acs_page),
    "boxnow": (BoxNowShipmentAdmin, "boxnow", _boxnow_page),
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("save", SAVES)
def test_a_save_holds_the_orders_row_lock_until_it_commits(save, staff_client):
    """A mint takes the order row with ``NOWAIT`` here: it is refused while
    the form's related objects are being saved, in the save's own
    transaction, and gets it once the save has committed."""
    admin_class, carrier, page = SAVES[save]
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    schema = connection.schema_name
    during: list[BaseException] = []
    after: list[BaseException] = []
    probed: list[bool] = []

    def take_the_row_as_a_mint_does() -> None:
        with schema_context(schema), transaction.atomic():
            Order.objects.select_for_update(nowait=True).get(pk=order.pk)

    original = admin_class.save_related

    def save_related_with_a_probe(self, request, form, formsets, change):
        original(self, request, form, formsets, change)
        in_thread(take_the_row_as_a_mint_does, during).finish(WAIT)
        probed.append(True)

    with patch.object(admin_class, "save_related", save_related_with_a_probe):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    assert probed == [True]
    assert [type(error) for error in during] == [OperationalError]
    assert during[0].__cause__.sqlstate == LOCK_NOT_AVAILABLE
    in_thread(take_the_row_as_a_mint_does, after).finish(WAIT)
    assert after == []
    # The save the probe watched was written, not stopped at a refusal.
    if save == "order":
        order.refresh_from_db()
        assert order.customer_notes == "Call before delivery"
    else:
        model = AcsShipment if save == "acs" else BoxNowShipment
        assert model.objects.get(order=order).weight_grams == 700


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "carrier", "state"),
    [
        (AcsShipment, "acs", "live"),
        (BoxNowShipment, "boxnow", "live"),
        (AcsShipment, "acs", None),
        (BoxNowShipment, "boxnow", None),
    ],
)
def test_a_shipment_cannot_be_moved_to_another_order(model, carrier, state):
    """The lock finds the voucher through the order's shipment: a booked
    shipment moved to an order that has none would unlock the first and
    lock nothing."""
    order = order_with_voucher(carrier, state)
    other = OrderFactory(num_order_items=0)
    shipment = model.objects.get(order=order)

    form = shipment_change_form(shipment, order=other.pk)

    assert "order" not in form.fields
    assert form.is_valid(), form.errors
    form.save()
    shipment.refresh_from_db()
    assert shipment.order_id == order.pk


@pytest.mark.django_db
@pytest.mark.parametrize("model", [AcsShipment, BoxNowShipment])
def test_a_new_shipment_names_its_order(model):
    shipment_admin = registered_admin(model)
    request = RequestFactory().get("/")
    request.user = get_user_model()(id=1, username="staff", is_superuser=True)

    assert "order" not in shipment_admin.get_readonly_fields(request, None)
    assert "order" in shipment_admin.get_readonly_fields(
        request, model(order_id=1)
    )
