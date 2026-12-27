"""Which tracking number may be written on an order that has a voucher, or a
request for one that may have reached the courier.

The late voucher is real, and its number took the place of the one staff wrote
meanwhile. Every path that writes a number asks the one rule
(``order.edit_rules.tracking_refusal``).
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from order.edit_rules import (
    CANCELED_NUMBER,
    CANCELED_VOUCHER_NUMBER,
    HAS_VOUCHER,
    ORDER_HAS_VOUCHER,
    tracking_refusal,
)
from order.enum.status import OrderStatus
from order.exceptions import TrackingRefusedError
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from shipping.enum import VoucherState
from tests.utils.orders import admin_change_form
from tests.utils.voucher_states import order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

ISSUED, REQUESTED, UNKNOWN = (
    VoucherState.ISSUED,
    VoucherState.REQUESTED,
    VoucherState.UNKNOWN,
)
OPEN = [
    ("acs", "live", ISSUED),
    ("acs", "claim", REQUESTED),
    ("acs", "unknown", UNKNOWN),
    ("acs", "canceled_claim", REQUESTED),
    ("boxnow", "live", ISSUED),
    ("boxnow", "claim", REQUESTED),
    ("boxnow", "uncertain", REQUESTED),
    ("boxnow", "handed_to_staff", UNKNOWN),
]
NOT_OPEN = [
    (None, None),
    ("acs", None),
    ("acs", "held"),
    ("acs", "canceled"),
    ("boxnow", None),
    ("boxnow", "canceled"),
    ("boxnow", "cleared"),
]


def _own_number(order: Order, carrier: str) -> str:
    return getattr(order, f"{carrier}_shipment").standing_number


def _stored(order: Order) -> tuple[str, str, str]:
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)


@pytest.mark.parametrize(("carrier", "voucher", "state"), OPEN)
def test_another_number_waits_for_the_voucher(carrier, voucher, state):
    order = order_with_voucher(carrier, voucher)

    with pytest.raises(TrackingRefusedError) as refused:
        add_tracking_info(order, "EL1", "ELTA")

    assert refused.value.refusal.code == ORDER_HAS_VOUCHER
    assert refused.value.refusal.message == HAS_VOUCHER[state]
    assert _stored(order) == (OrderStatus.PROCESSING, "", "")


@pytest.mark.parametrize(("carrier", "voucher"), NOT_OPEN)
def test_any_number_goes_where_none_is_open(carrier, voucher):
    order = order_with_voucher(carrier, voucher)

    add_tracking_info(order, "EL1", "ELTA")

    assert _stored(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_the_vouchers_own_number_ships_the_order(carrier):
    order = order_with_voucher(carrier, "live")
    number = _own_number(order, carrier)

    refusal = tracking_refusal(order, number, "ELTA")
    assert refusal is not None and refusal.code == ORDER_HAS_VOUCHER

    add_tracking_info(order, number, carrier)
    assert _stored(order) == (OrderStatus.SHIPPED, number, carrier)


@pytest.mark.parametrize(
    ("voucher", "cleared"), [("live", False), ("claim", True)]
)
def test_a_number_is_cleared_only_where_the_voucher_has_none_yet(
    voucher, cleared
):
    order = order_with_voucher("acs", voucher)

    assert (tracking_refusal(order, "", "") is None) is cleared


@pytest.mark.parametrize(("carrier", "voucher", "state"), OPEN)
def test_the_api_answers_why(carrier, voucher, state):
    order = order_with_voucher(carrier, voucher)
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))

    response = client.post(
        reverse("order-add-tracking", args=[order.pk]),
        {"trackingNumber": "EL1", "shippingCarrier": "ELTA"},
        format="json",
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == ORDER_HAS_VOUCHER
    assert body["trackingNumber"] == [str(HAS_VOUCHER[state])]
    assert _stored(order) == (OrderStatus.PROCESSING, "", "")


class TestTheOrdersForm:
    @staticmethod
    def _errors(order: Order, **typed: str) -> dict[str, list[tuple]]:
        for field, value in typed.items():
            setattr(order, field, value)
        try:
            order.clean()
        except ValidationError as refused:
            return {
                field: [(error.code, error.message) for error in errors]
                for field, errors in refused.error_dict.items()
            }
        return {}

    @pytest.mark.parametrize(("carrier", "voucher", "state"), OPEN)
    def test_refuses_another_number(self, carrier, voucher, state):
        order = order_with_voucher(carrier, voucher)

        assert self._errors(
            order, tracking_number="EL1", shipping_carrier="ELTA"
        ) == {"tracking_number": [(ORDER_HAS_VOUCHER, HAS_VOUCHER[state])]}

    def test_refuses_another_courier_of_the_vouchers_number(self):
        order = order_with_voucher("acs", "live")
        number = _own_number(order, "acs")
        Order.objects.filter(pk=order.pk).update(
            tracking_number=number, shipping_carrier="acs"
        )
        order.refresh_from_db()

        assert self._errors(order, shipping_carrier="ELTA") == {
            "shipping_carrier": [(ORDER_HAS_VOUCHER, HAS_VOUCHER[ISSUED])]
        }

    def test_refuses_the_number_of_a_canceled_voucher(self):
        order = order_with_voucher("acs", "canceled")
        number = order.acs_shipment.voucher_no

        assert self._errors(
            order, tracking_number=number, shipping_carrier="acs"
        ) == {"tracking_number": [(CANCELED_VOUCHER_NUMBER, CANCELED_NUMBER)]}

    def test_saves_an_order_whose_number_is_left_as_it_is(self):
        order = order_with_voucher("acs", "claim", tracking_number="EL1")

        assert self._errors(order, customer_notes="ring twice") == {}

    def test_its_page_shows_the_reason_at_the_number(self):
        order = order_with_voucher("acs", "claim")

        form = admin_change_form(
            order, tracking_number="EL1", shipping_carrier="ELTA"
        )

        assert form.errors["tracking_number"] == [str(HAS_VOUCHER[REQUESTED])]
