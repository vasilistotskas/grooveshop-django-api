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
from django.test import RequestFactory
from django.urls import reverse
from django_tenants.utils import schema_context
from djmoney.money import Money

from order.admin.order import OrderAdmin
from order.factories.order import OrderFactory
from order.models.order import Order
from shipping_acs.admin.shipment import AcsShipmentAdmin
from shipping_acs.models import AcsShipment
from shipping_boxnow.admin.shipment import BoxNowShipmentAdmin
from shipping_boxnow.models import BoxNowShipment
from tests.utils.admin_forms import submit_change_page
from tests.utils.concurrency import in_thread
from tests.utils.orders import registered_admin, shipment_change_form
from tests.utils.voucher_states import order_with_voucher

#: Seconds a probing thread has to finish.
WAIT = 10

#: PostgreSQL's ``lock_not_available``: what ``NOWAIT`` answers.
LOCK_NOT_AVAILABLE = "55P03"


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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("save", SAVES)
def test_the_locks_are_taken_before_the_object_is_read(save, staff_client):
    """The order's row and its shipment's are held when the object is read,
    ahead of validation: a probe made as the admin reads the object is
    refused both."""
    admin_class, carrier, page = SAVES[save]
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    shipment_model = AcsShipment if carrier == "acs" else BoxNowShipment
    schema = connection.schema_name
    refused: dict[str, list[BaseException]] = {"order": [], "shipment": []}

    def take_the_order() -> None:
        with schema_context(schema), transaction.atomic():
            Order.objects.select_for_update(nowait=True).get(pk=order.pk)

    def take_the_shipment() -> None:
        with schema_context(schema), transaction.atomic():
            shipment_model.objects.select_for_update(nowait=True).get(
                order=order
            )

    original = admin_class.get_object

    def get_object_with_a_probe(self, request, object_id, from_field=None):
        in_thread(take_the_order, refused["order"]).finish(WAIT)
        in_thread(take_the_shipment, refused["shipment"]).finish(WAIT)
        return original(self, request, object_id, from_field)

    with patch.object(admin_class, "get_object", get_object_with_a_probe):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    for row, errors in refused.items():
        assert [type(error) for error in errors] == [OperationalError], row
        assert errors[0].__cause__.sqlstate == LOCK_NOT_AVAILABLE, row


def _stamp(model, order):
    """What a carrier path writes on the shipment while a form is open."""
    model.objects.filter(order=order).update(
        metadata={"staff_check_at": "2026-12-18T10:00:00+00:00"}
    )


@pytest.mark.django_db
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_page_saves_only_the_columns_it_changed(
    carrier, staff_client
):
    """The metadata is not on the form: a carrier path's write between the
    read and the save survives it."""
    _admin_class, _carrier, page = SAVES[carrier]
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    admin_class = AcsShipmentAdmin if carrier == "acs" else BoxNowShipmentAdmin
    order = order_with_voucher(carrier, None)
    url, changes = page(order)
    original = admin_class.save_model

    def save_model_after_a_carrier_write(self, request, obj, form, change):
        _stamp(model, order)
        original(self, request, obj, form, change)

    with patch.object(
        admin_class, "save_model", save_model_after_a_carrier_write
    ):
        response = submit_change_page(staff_client, url, **changes)

    assert response.status_code == 302, response.status_code
    shipment = model.objects.get(order=order)
    assert shipment.weight_grams == 700
    assert shipment.metadata == {"staff_check_at": "2026-12-18T10:00:00+00:00"}


@pytest.mark.django_db
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_inline_saves_only_the_columns_it_changed(
    carrier, staff_client
):
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    order = order_with_voucher(carrier, None)
    original = OrderAdmin.save_model

    def save_model_after_a_carrier_write(self, request, obj, form, change):
        original(self, request, obj, form, change)
        _stamp(model, order)

    with patch.object(
        OrderAdmin, "save_model", save_model_after_a_carrier_write
    ):
        response = submit_change_page(
            staff_client,
            reverse("admin:order_order_change", args=[order.pk]),
            inline_changes={"weight_grams": 700},
        )

    assert response.status_code == 302, response.status_code
    shipment = model.objects.get(order=order)
    assert shipment.weight_grams == 700
    assert shipment.metadata == {"staff_check_at": "2026-12-18T10:00:00+00:00"}


#: The money field each carrier's shipment forms show.
MONEY = {"acs": "cod_amount", "boxnow": "amount_to_be_collected"}
#: What a form can change about 10 EUR: both, or only the currency.
MONEY_CHANGES = [("20", "USD"), ("10", "USD")]


def _ten_euros(carrier):
    model = AcsShipment if carrier == "acs" else BoxNowShipment
    order = order_with_voucher(carrier, None)
    model.objects.filter(order=order).update(
        **{MONEY[carrier]: Money(10, "EUR")}
    )
    return model, order


@pytest.mark.django_db
@pytest.mark.parametrize(("amount", "currency"), MONEY_CHANGES)
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_page_saves_a_money_field_with_its_currency(
    carrier, amount, currency, staff_client
):
    field = MONEY[carrier]
    model, order = _ten_euros(carrier)
    _admin, _carrier, page = SAVES[carrier]
    url, _changes = page(order)

    response = submit_change_page(
        staff_client,
        url,
        **{f"{field}_0": amount, f"{field}_1": currency},
    )

    assert response.status_code == 302, response.status_code
    saved = getattr(model.objects.get(order=order), field)
    assert saved == Money(amount, currency)


@pytest.mark.django_db
@pytest.mark.parametrize(("amount", "currency"), MONEY_CHANGES)
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_shipment_inline_saves_a_money_field_with_its_currency(
    carrier, amount, currency, staff_client
):
    field = MONEY[carrier]
    model, order = _ten_euros(carrier)

    response = submit_change_page(
        staff_client,
        reverse("admin:order_order_change", args=[order.pk]),
        inline_changes={field: (amount, currency)},
    )

    assert response.status_code == 302, response.status_code
    saved = getattr(model.objects.get(order=order), field)
    assert saved == Money(amount, currency)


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
