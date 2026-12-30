"""What the "Ship" dialog says of a voucher, and a canceled one's number,
which is neither offered nor sent."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy

from order.edit_rules import NUMBER_MISSING
from order.enum.status import OrderStatus
from order.exceptions import (
    TrackingRefusedError,
)
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from order.tasks.shipping_email import (
    has_tracking_to_send,
    shipped_email_waits,
)
from shipping.models import ShippingProvider
from shipping.services import ShippingService
from shipping_acs.factories import AcsPickupListFactory, AcsShipmentFactory
from shipping_boxnow.factories import BoxNowShipmentFactory
from tests.integration.order.next_step.support import (
    EMAILED,
    acs,
    an_order,
    answer,
    boxnow,
    dialog,
    emails_with,
    left_alone,
    page_of,
    step_url,
    stored,
    text_of,
)

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("carrier", "said"),
    [
        ("acs", "The parcel already has its voucher: ACS Courier, 9000000001."),
        ("boxnow", "The parcel already has its voucher: BOX NOW, 9000000001."),
    ],
)
def test_a_vouchers_number_is_the_shipments_own(client, carrier, said):
    """Also over a number staff typed on the order before the voucher."""
    acs(), boxnow()
    ShippingProvider.objects.filter(code="boxnow").update(name="BOX NOW")
    ShippingProvider.objects.filter(code="acs").update(name="ACS Courier")
    order = an_order(
        OrderStatus.PROCESSING,
        tracking_number="TYPED-1",
        shipping_carrier="ELTA",
    )
    if carrier == "acs":
        AcsShipmentFactory(
            order=order, voucher_no="9000000001", shipment_state="new"
        )
    else:
        BoxNowShipmentFactory(
            order=order, parcel_id="9000000001", parcel_state="new"
        )

    page, data = dialog(client, order, "ship_order")

    assert set(data) == {"_form_submitted", "shown"}
    assert said in text_of(page)
    assert page.context["form"].effects() == [EMAILED]
    assert "ELTA, TYPED-1" not in text_of(page)

    answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "POSTED"},
    )

    assert stored(order) == (OrderStatus.SHIPPED, "9000000001", carrier)
    assert len(emails_with("9000000001")) == 1


def _acs_request(order, **shipment):
    acs()
    ShippingProvider.objects.filter(code="acs").update(name="ACS Courier")
    return AcsShipmentFactory(order=order, voucher_no=None, **shipment)


def _boxnow_request(order, **metadata):
    boxnow()
    ShippingProvider.objects.filter(code="boxnow").update(name="BOX NOW")
    return BoxNowShipmentFactory(
        order=order,
        parcel_id=None,
        delivery_request_id=None,
        parcel_state="pending_creation",
        metadata=metadata,
    )


NOT_ANSWERED = (
    "{} was asked for the voucher and has not answered yet. Its number is "
    "added to the order when it does."
)
NOT_KNOWN = (
    "It is not known whether {} issued a voucher for this order, so no number "
    "can be written here. Settle it first on the shipment's page."
)


@pytest.mark.parametrize("request_is", ["out", "lost", "abandoned"])
@pytest.mark.parametrize("carrier", ["ACS Courier", "BOX NOW"])
def test_a_lost_voucher_is_not_said_to_be_on_its_way(
    client, carrier, request_is
):
    """Out: the courier has not answered yet. Lost: staff have to settle it.
    Abandoned: the worker that asked stopped, long past its time."""
    order = an_order(OrderStatus.PROCESSING)
    known = request_is == "out"
    now = timezone.now()
    asked_at = now - timedelta(hours=0 if known else 1)
    claim = {"mint_started_at": asked_at.isoformat()}
    if carrier == "ACS Courier":
        shipment = _acs_request(
            order,
            **(
                {"voucher_request_unknown_at": now}
                if request_is == "lost"
                else {"metadata": claim}
            ),
        )
    else:
        shipment = _boxnow_request(
            order,
            **(
                {"staff_check_at": now.isoformat()}
                if request_is == "lost"
                else claim
            ),
        )
    waits, lost = NOT_ANSWERED.format(carrier), NOT_KNOWN.format(carrier)

    page, data = dialog(client, order, "ship_order")

    assert (waits in text_of(page), lost in text_of(page)) == (known, not known)
    opts = shipment._meta
    link = reverse(
        f"admin:{opts.app_label}_{opts.model_name}_change", args=[shipment.pk]
    )
    assert (f'href="{link}"' in page.content.decode()) is not known
    assert page.context["form"].effects() == [
        (
            "The customer is not emailed that it shipped until a tracking number "
            "is added."
        )
    ]
    assert set(data) == {"_form_submitted", "shown"}
    mail.outbox.clear()

    answer(client, order, "ship_order", data)

    assert stored(order) == (OrderStatus.SHIPPED, "", "")
    assert mail.outbox == []


@pytest.mark.parametrize(
    ("asked_again", "said"),
    [
        ({}, NOT_ANSWERED.format("ACS Courier")),
        (
            {"voucher_request_unknown_at": timezone.now()},
            NOT_KNOWN.format("ACS Courier"),
        ),
    ],
)
def test_a_voucher_asked_for_again_asks_for_no_number(
    client, asked_again, said
):
    """The order holds the canceled number until the new voucher comes."""
    order = an_order(
        OrderStatus.PROCESSING,
        tracking_number="9000000001",
        shipping_carrier="acs",
    )
    _acs_request(
        order,
        metadata={
            "previous_vouchers": ["9000000001"],
            "mint_started_at": timezone.now().isoformat(),
        },
        **asked_again,
    )

    page = text_of(client.get(step_url(order, "ship_order")))

    assert said in page
    assert "was canceled. Write the number" not in page


def test_a_typed_number_is_named_beside_a_lost_voucher(client):
    order = an_order(
        OrderStatus.PROCESSING,
        tracking_number="TYPED-1",
        shipping_carrier="ELTA",
    )
    _acs_request(order, voucher_request_unknown_at=timezone.now())

    page = client.get(step_url(order, "ship_order"))

    assert "The order has this number meanwhile: ELTA, TYPED-1." in text_of(
        page
    )
    assert "already has its voucher" not in text_of(page)
    assert page.context["form"].effects() == [EMAILED]


def _with_canceled_voucher(carrier, status=OrderStatus.PROCESSING):
    """An order still holding the number of its canceled voucher."""
    order = an_order(
        status, tracking_number="9000000001", shipping_carrier=carrier
    )
    if carrier == "acs":
        acs()
        AcsShipmentFactory(
            order=order, voucher_no="9000000001", shipment_state="canceled"
        )
    else:
        boxnow()
        BoxNowShipmentFactory(
            order=order, parcel_id="9000000001", parcel_state="canceled"
        )
    return order


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_canceled_vouchers_number_is_neither_offered_nor_sent(
    client, carrier
):
    order = _with_canceled_voucher(carrier)

    page, data = dialog(client, order, "ship_order")

    assert (data["courier"], data["tracking_number"]) == ("", "")
    assert (
        "The voucher 9000000001 on this order was canceled. Write the number "
        "of the parcel you send now."
    ) in text_of(page)
    mail.outbox.clear()

    refused = client.post(
        step_url(order, "ship_order"),
        {**data, "courier": carrier, "tracking_number": "9000000001"},
    )
    assert refused.context["form"].errors == {
        "tracking_number": [
            (
                "This is the number of a voucher that was canceled. Give the "
                "number of the parcel that is sent."
            )
        ]
    }

    answer(client, order, "ship_order", data)
    assert stored(order) == (OrderStatus.SHIPPED, "", "")
    assert mail.outbox == []


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_the_lists_menu_does_not_send_a_canceled_vouchers_number(
    client, carrier
):
    order = _with_canceled_voucher(carrier)
    mail.outbox.clear()

    client.post(
        reverse("admin:order_order_changelist"),
        {
            "action": "mark_as_shipped",
            "_selected_action": [order.pk],
            "index": "0",
        },
    )

    assert stored(order)[0] == OrderStatus.SHIPPED
    assert mail.outbox == []
    order = Order.objects.get(pk=order.pk)
    assert shipped_email_waits(order)
    assert page_of(client, order).context["customer_not_told"] is True

    order.add_tracking_info("NEW-2", "ELTA")
    assert len(emails_with("NEW-2")) == 1


def test_a_number_the_shipment_no_longer_holds_stays_canceled():
    """Reset for a new voucher, the shipment keeps the old number only in its
    metadata; a voucher that is live again is not a canceled one."""
    order = an_order(
        OrderStatus.PROCESSING,
        tracking_number="9000000001",
        shipping_carrier="acs",
    )
    shipment = _acs_request(
        order, metadata={"previous_vouchers": ["9000000001"]}
    )
    assert not has_tracking_to_send(order)

    shipment.voucher_no = "9000000001"
    shipment.shipment_state = "new"
    shipment.save()
    assert has_tracking_to_send(Order.objects.get(pk=order.pk))


def test_tracking_refuses_the_number_of_a_canceled_voucher():
    order = _with_canceled_voucher("acs")

    with pytest.raises(TrackingRefusedError):
        add_tracking_info(order, "9000000001", "acs")

    assert stored(order)[0] == OrderStatus.PROCESSING


def test_a_voucher_issued_meanwhile_keeps_its_number(client):
    order = an_order(OrderStatus.PROCESSING)
    _, data = dialog(client, order, "ship_order")
    AcsShipmentFactory(order=order, voucher_no="9000000001")

    said = answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "TYPED"},
    )

    assert said == left_alone(order, "Processing", "Pending")
    assert stored(order) == (OrderStatus.PROCESSING, "", "")


def test_another_couriers_same_number_is_not_the_canceled_one(client):
    order = _with_canceled_voucher("acs")
    _, data = dialog(client, order, "ship_order")

    answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "9000000001"},
    )

    assert stored(order) == (OrderStatus.SHIPPED, "9000000001", "ELTA")
    assert len(emails_with("9000000001")) == 1


@pytest.mark.parametrize("name", ["ACS", "acs courier"])
def test_a_canceled_voucher_is_known_by_its_couriers_names(name):
    ShippingProvider.objects.filter(pk=acs().pk).update(name="ACS Courier")
    order = _with_canceled_voucher("acs")

    with pytest.raises(TrackingRefusedError):
        add_tracking_info(order, "9000000001", name)


def test_a_live_number_of_another_courier_does_not_clear_a_canceled_one():
    order = _with_canceled_voucher("acs")
    boxnow()
    BoxNowShipmentFactory(
        order=order, parcel_id="9000000001", parcel_state="new"
    )

    assert not has_tracking_to_send(Order.objects.get(pk=order.pk))


def test_a_late_parcel_canceled_at_boxnow_is_a_canceled_number():
    order = an_order(OrderStatus.PROCESSING)
    _boxnow_request(
        order,
        minted_after_cancel=[
            {"parcel_id": "LATE-1", "canceled_at_boxnow": "2026-12-26T00:00"},
            {"parcel_id": "LATE-2", "cancel_error": "refused"},
        ],
    )

    assert [
        ShippingService.is_canceled_number(order, number, "boxnow")
        for number in ("LATE-1", "LATE-2")
    ] == [True, False]


class TestAVoucherPastCanceling:
    """On a pickup list, or lost: the window offers its number, and takes the
    one of a parcel that goes in its place."""

    SAID = (
        "It cannot be canceled any more. If you send another parcel in its "
        "place, write that parcel's courier and number."
    )

    @pytest.fixture(params=["acs", "boxnow"])
    def order(self, request):
        carrier = acs() if request.param == "acs" else boxnow()
        order = an_order(
            OrderStatus.PROCESSING,
            tracking_number="9000000001",
            shipping_carrier=carrier.code,
        )
        if carrier.code == "acs":
            AcsShipmentFactory(
                order=order,
                voucher_no="9000000001",
                shipment_state="new",
                pickup_list=AcsPickupListFactory(),
            )
        else:
            BoxNowShipmentFactory(
                order=order, parcel_id="9000000001", parcel_state="lost"
            )
        return order

    def test_ships_under_its_own_number_as_it_is(self, client, order):
        page, data = dialog(client, order, "ship_order")
        assert self.SAID in text_of(page)
        assert data["tracking_number"] == "9000000001"
        assert data["courier"] == order.shipping_carrier

        answer(client, order, "ship_order", data)

        assert stored(order) == (
            OrderStatus.SHIPPED,
            "9000000001",
            order.shipping_carrier,
        )

    def test_ships_under_the_number_of_another_parcel(self, client, order):
        _, data = dialog(client, order, "ship_order")

        answer(
            client,
            order,
            "ship_order",
            {**data, "courier": "ELTA", "tracking_number": "EL1"},
        )

        assert stored(order) == (OrderStatus.SHIPPED, "EL1", "ELTA")

    @pytest.mark.parametrize("courier", ["", "ELTA"])
    def test_is_not_shipped_with_no_number(self, client, order, courier):
        """Its courier has a parcel of the order."""
        page, data = dialog(client, order, "ship_order")
        assert "Leave both empty" not in text_of(page)

        page = client.post(
            step_url(order, "ship_order"),
            {**data, "courier": courier, "tracking_number": ""},
        )

        assert page.context["form"].errors["tracking_number"] == [
            format_lazy(NUMBER_MISSING, number="9000000001")
        ]
        assert stored(order)[0] == OrderStatus.PROCESSING

    def test_offers_the_vouchers_number_where_the_order_has_none(
        self, client, order
    ):
        carrier = order.shipping_carrier
        Order.objects.filter(pk=order.pk).update(
            tracking_number="", shipping_carrier=""
        )

        _, data = dialog(client, order, "ship_order")

        assert (data["courier"], data["tracking_number"]) == (
            carrier,
            "9000000001",
        )

    def test_put_on_a_pickup_list_while_the_window_was_open(self, client):
        """The window asked for no number, so none is taken as written."""
        order = an_order(
            OrderStatus.PROCESSING,
            tracking_number="9000000001",
            shipping_carrier=acs().code,
        )
        shipment = AcsShipmentFactory(
            order=order, voucher_no="9000000001", shipment_state="new"
        )
        page, data = dialog(client, order, "ship_order")
        assert self.SAID not in text_of(page)
        assert "tracking_number" not in data
        shipment.pickup_list = AcsPickupListFactory()
        shipment.save()

        said = answer(client, order, "ship_order", data)

        assert said == left_alone(order, "Processing", "Pending")
        assert stored(order) == (OrderStatus.PROCESSING, "9000000001", "acs")
