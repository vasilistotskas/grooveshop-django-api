"""A carrier shipment's destination (an ACS station, a BOX NOW locker) is
locked with the order's delivery address while the order has a live voucher
or a request for one in flight (``order.edit_rules``).

The shipment's own admin page and its inline on the order's page can write
those fields without touching the order, and ``ShippingService.delivery_address``
reads them: the lock answers there with the order's own reason and code.
"""

from __future__ import annotations

import pytest

from order.edit_rules import ORDER_FIELD_LOCKED, VOUCHER_DELIVERY_LOCKED
from shipping.enum import ShippingKind
from shipping_acs.factories import AcsStationFactory
from shipping_acs.models import AcsShipment
from shipping_boxnow.factories import BoxNowLockerFactory
from shipping_boxnow.models import BoxNowShipment
from tests.utils.orders import shipment_change_form, shipment_inline_form
from tests.utils.voucher_states import order_with_voucher

pytestmark = pytest.mark.django_db

#: The two forms that write a shipment.
FORMS = {"page": shipment_change_form, "inline": shipment_inline_form}

SHIPMENT_MODELS = {"acs": AcsShipment, "boxnow": BoxNowShipment}

#: Each destination field of each carrier, with a value that differs from
#: what the factory writes. A related row is made when it is asked for.
DESTINATION_FIELDS = [
    ("acs", "delivery_kind"),
    ("acs", "station_destination"),
    ("acs", "station_destination_external_id"),
    ("acs", "station_branch_destination"),
    ("boxnow", "locker"),
    ("boxnow", "locker_external_id"),
]


def _cases(states):
    """Every (carrier, state, field) of *states* and the carrier's own
    destination fields."""
    return [
        (carrier, state, field)
        for carrier, state in states
        for owner, field in DESTINATION_FIELDS
        if owner == carrier
    ]


#: What a voucher, a request for one in flight and a lost outcome leave.
LOCKING = [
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
#: Canceled, never requested, or requested and not sent.
FREE = [
    ("acs", None),
    ("acs", "canceled"),
    ("acs", "held"),
    ("boxnow", None),
    ("boxnow", "canceled"),
    ("boxnow", "cleared"),
    ("boxnow", "canceled_resolved"),
]


def _new_value(field: str):
    match field:
        case "delivery_kind":
            return ShippingKind.PICKUP_POINT.value
        case "station_destination":
            return AcsStationFactory().pk
        case "station_destination_external_id":
            return "ACS-9999"
        case "station_branch_destination":
            return "77"
        case "locker":
            return BoxNowLockerFactory().pk
        case "locker_external_id":
            return "apm-9999"
    raise AssertionError(field)


def _stored(shipment) -> dict[str, object]:
    shipment.refresh_from_db()
    return {
        field: getattr(shipment, field)
        for field in type(shipment).DESTINATION_FIELDS
    }


@pytest.mark.parametrize("form_for", FORMS)
@pytest.mark.parametrize(("carrier", "state", "field"), _cases(LOCKING))
def test_a_destination_change_is_refused_under_a_voucher(
    form_for, carrier, state, field
):
    order = order_with_voucher(carrier, state)
    shipment = SHIPMENT_MODELS[carrier].objects.get(order=order)
    before = _stored(shipment)

    form = FORMS[form_for](shipment, **{field: _new_value(field)})

    assert not form.is_valid()
    assert [(e.message, e.code) for e in form.errors.as_data()[field]] == [
        (VOUCHER_DELIVERY_LOCKED, ORDER_FIELD_LOCKED)
    ]
    assert _stored(shipment) == before


@pytest.mark.parametrize("form_for", FORMS)
@pytest.mark.parametrize(("carrier", "state", "field"), _cases(FREE))
def test_without_a_live_voucher_the_destination_can_change(
    form_for, carrier, state, field
):
    order = order_with_voucher(carrier, state)
    shipment = SHIPMENT_MODELS[carrier].objects.get(order=order)
    value = _new_value(field)

    form = FORMS[form_for](shipment, **{field: value})

    assert form.is_valid(), form.errors
    form.save()
    shipment.refresh_from_db()
    assert shipment.serializable_value(field) == value


@pytest.mark.parametrize("form_for", FORMS)
@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_save_that_leaves_the_destination_alone_passes_under_a_voucher(
    form_for, carrier
):
    order = order_with_voucher(carrier, "live")
    shipment = SHIPMENT_MODELS[carrier].objects.get(order=order)

    form = FORMS[form_for](shipment, weight_grams=900)

    assert form.is_valid(), form.errors
    form.save()
    shipment.refresh_from_db()
    assert shipment.weight_grams == 900
