"""An order moves on, and ships, from its own page: the buttons, their
dialogs and what an answer does, through the real pages of the store admin."""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation

from order.admin.next_step_forms import ShipOrderForm
from order.admin.order import OrderAdmin
from order.couriers import linked_couriers, tracking_url
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    CanceledVoucherNumberError,
    OrderNotCancelableError,
)
from order.factories.order import OrderFactory
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from order.tasks.email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
    has_tracking_to_send,
    shipped_email_waits,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping.services import ShippingService
from shipping_acs.factories import AcsShipmentFactory
from shipping_boxnow.factories import BoxNowShipmentFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.mydata import mydata_enabled
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

EMAILED_IF_GIVEN = (
    "With a courier and a tracking number, the customer is emailed both, "
    "unless your store turned that email off."
)
EMAILED = (
    "The customer is emailed the tracking number, unless your store turned "
    "that email off."
)
CASH = "It is paid on delivery, and not collected yet."
RECEIPT = "The order's receipt can be issued and sent to myDATA when it ships."


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    return client


def _order(status, payment_status=PaymentStatus.PENDING, **kwargs):
    return OrderFactory(
        **{
            "status": status,
            "payment_status": payment_status,
            "pay_way": PayWayFactory(settlement=PaySettlement.COURIER_CASH),
            "num_order_items": 0,
            "user": None,
            "email": "buyer@example.com",
            "tracking_number": "",
            "shipping_carrier": "",
            "shipping_provider": None,
            "metadata": {},
            **kwargs,
        }
    )


def _paid_back(status):
    return _order(
        status,
        PaymentStatus.REFUNDED,
        pay_way=PayWayFactory.create_online_payment("viva_wallet"),
    )


def _url(order, step):
    return reverse(f"admin:order_order_{step}", args=[order.pk])


def _page(client, order):
    return client.get(reverse("admin:order_order_change", args=[order.pk]))


def _dialog(client, order, step):
    """The dialog of *step* and what its form would post back."""
    page = client.get(_url(order, step))
    form = page.context["form"]
    return page, {name: form[name].value() or "" for name in form.fields} | {
        "_form_submitted": "on"
    }


def _left_open(order):
    """What a "Ship" dialog opened on *order* as it is now posts back."""
    return {"_form_submitted": "on", "shown": ShipOrderForm.state_of(order)}


def _read(page):
    return " ".join(unescape(page.content.decode()).split())


def _answer(client, order, step, data):
    """The messages staff read after answering a dialog."""
    answer = client.post(_url(order, step), data)
    assert answer.headers.get("HX-Redirect") == reverse(
        "admin:order_order_change", args=[order.pk]
    ), answer.context["form"].errors
    said = [str(m) for m in get_messages(answer.wsgi_request)]
    # Read: the next answer's messages are its own.
    client.cookies.pop("messages", None)
    return said


def _stored(order):
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)


def _emails_with(text):
    return [m for m in mail.outbox if text in m.body]


def _left_alone(order, status, payment):
    return [
        (
            f"Nothing was changed: order {order.pk} is not as it was when you "
            f"opened it. It is now “{status}” and its payment “{payment}”."
        )
    ]


STEPS = {"start_processing", "ship_order", "record_delivered", "complete_order"}


def _steps_shown(client, order):
    """The step buttons of the page and of its "···" menu, with the variant
    of each."""
    context = _page(client, order).context
    found = []
    for buttons in (context["actions_detail"], context["next_steps"]):
        found.append(
            [
                (name, button["variant"].value)
                for button in buttons
                if (name := button.get("path", "").rstrip("/").split("/")[-1])
                in STEPS
            ]
        )
    assert found[0] == found[1]
    return found[0]


@pytest.mark.parametrize(
    ("status", "steps"),
    [
        (
            OrderStatus.PENDING,
            [("start_processing", "primary"), ("ship_order", "default")],
        ),
        (OrderStatus.PROCESSING, [("ship_order", "primary")]),
        (OrderStatus.SHIPPED, [("record_delivered", "primary")]),
        (OrderStatus.DELIVERED, [("complete_order", "primary")]),
        (OrderStatus.COMPLETED, []),
        (OrderStatus.CANCELED, []),
        (OrderStatus.RETURNED, []),
        (OrderStatus.REFUNDED, []),
    ],
)
def test_the_page_offers_the_next_step_alone(client, status, steps):
    assert _steps_shown(client, _order(status)) == steps


def test_the_next_step_is_the_first_button_of_the_page(client):
    order = _order(OrderStatus.PENDING)

    first, second = _page(client, order).context["actions_detail"][:2]

    assert [first["path"], second["path"]] == [
        _url(order, "start_processing"),
        _url(order, "ship_order"),
    ]


@pytest.mark.parametrize(
    ("status", "steps"),
    [
        (OrderStatus.PENDING, []),
        (OrderStatus.PROCESSING, []),
        (OrderStatus.SHIPPED, [("record_delivered", "primary")]),
    ],
)
def test_an_order_paid_back_in_full_is_not_shipped(client, status, steps):
    order = _paid_back(status)

    assert _steps_shown(client, order) == steps

    if not steps:
        data = _left_open(order)
        labels = {
            OrderStatus.PENDING: "Pending",
            OrderStatus.PROCESSING: "Processing",
        }
        assert _answer(client, order, "ship_order", data) == _left_alone(
            order, labels[status], "Refunded"
        )
        assert _stored(order) == (status, "", "")


def test_who_may_not_change_orders_gets_no_button(client):
    order = _order(OrderStatus.PENDING)

    with patch.object(OrderAdmin, "has_change_permission", return_value=False):
        assert _steps_shown(client, order) == []
        refused = client.post(
            _url(order, "ship_order"), {"_form_submitted": "on"}
        )

    assert refused.status_code == 403
    assert _stored(order) == (OrderStatus.PENDING, "", "")


def test_the_voucher_download_waits_for_the_voucher(client):
    without = _order(OrderStatus.PROCESSING)
    provider = AcsShipmentFactory(
        order=_order(OrderStatus.PROCESSING), voucher_no="9000000001"
    ).order
    provider.shipping_provider = _acs()
    provider.save(update_fields=["shipping_provider"])

    def offers(order):
        return _url(order, "download_shipping_voucher") in [
            each.get("path")
            for each in _page(client, order).context["actions_detail"]
        ]

    assert (offers(without), offers(provider)) == (False, True)


def _acs():
    return ShippingProvider.objects.get_or_create(
        code="acs", defaults={"name": "ACS Courier"}
    )[0]


@pytest.mark.parametrize(
    ("step", "before", "after", "said"),
    [
        (
            "start_processing",
            OrderStatus.PENDING,
            OrderStatus.PROCESSING,
            "processing",
        ),
        (
            "record_delivered",
            OrderStatus.SHIPPED,
            OrderStatus.DELIVERED,
            "delivered",
        ),
        (
            "complete_order",
            OrderStatus.DELIVERED,
            OrderStatus.COMPLETED,
            "completed",
        ),
    ],
)
def test_a_step_is_taken_once_answered(client, step, before, after, said):
    order = _order(before)

    _, data = _dialog(client, order, step)
    assert _stored(order)[0] == before

    assert _answer(client, order, step, data) == [
        f"Order {order.pk} marked as {said}"
    ]
    assert _stored(order)[0] == after
    entry = LogEntry.objects.get(object_id=str(order.pk))
    assert entry.get_change_message() == "Changed Status."


@pytest.mark.parametrize(
    "status", [OrderStatus.PENDING, OrderStatus.PROCESSING]
)
def test_ship_is_one_act_and_tells_the_customer_the_number(client, status):
    order = _order(status)
    _, data = _dialog(client, order, "ship_order")

    said = _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "EL123456789GR"},
    )

    assert said == [f"Order {order.pk} marked as shipped"]
    assert _stored(order) == (OrderStatus.SHIPPED, "EL123456789GR", "ELTA")
    assert [m.to for m in _emails_with("EL123456789GR")] == [
        ["buyer@example.com"]
    ]
    assert not _page(client, order).context["customer_not_told"]


def test_a_store_that_delivers_itself_ships_with_no_number(client):
    order = _order(OrderStatus.PENDING)
    _, data = _dialog(client, order, "ship_order")
    mail.outbox.clear()

    assert _answer(client, order, "ship_order", data) == [
        f"Order {order.pk} marked as shipped"
    ]

    assert _stored(order) == (OrderStatus.SHIPPED, "", "")
    assert mail.outbox == []
    assert _page(client, order).context["customer_not_told"] is True


def test_a_number_taken_out_of_the_dialog_is_taken_off_the_order(client):
    order = _order(
        OrderStatus.PROCESSING, tracking_number="OLD-1", shipping_carrier="elta"
    )
    _, data = _dialog(client, order, "ship_order")
    assert (data["courier"], data["tracking_number"]) == ("ELTA", "OLD-1")

    _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "", "tracking_number": ""},
    )

    assert _stored(order) == (OrderStatus.SHIPPED, "", "")
    assert _emails_with("OLD-1") == []


@pytest.mark.parametrize(
    ("given", "field", "error"),
    [
        (
            {"tracking_number": "EL1"},
            "courier",
            "Choose the courier of this tracking number.",
        ),
        (
            {"courier": "ELTA"},
            "tracking_number",
            "Write the courier's tracking number, or choose no courier.",
        ),
        (
            {"courier": "another", "tracking_number": "EL1"},
            "courier_name",
            "Write the courier's name.",
        ),
    ],
)
def test_half_a_tracking_is_asked_for(client, given, field, error):
    order = _order(OrderStatus.PROCESSING)
    _, data = _dialog(client, order, "ship_order")

    answer = client.post(_url(order, "ship_order"), {**data, **given})

    assert answer.context["form"].errors == {field: [error]}
    assert _stored(order) == (OrderStatus.PROCESSING, "", "")


def test_a_courier_that_is_not_listed_is_written(client):
    order = _order(OrderStatus.PROCESSING)
    _, data = _dialog(client, order, "ship_order")

    _answer(
        client,
        order,
        "ship_order",
        {
            **data,
            "courier": "another",
            "courier_name": "Γενική Ταχυδρομική",
            "tracking_number": "GT1",
        },
    )

    assert _stored(order) == (OrderStatus.SHIPPED, "GT1", "Γενική Ταχυδρομική")


def test_every_courier_offered_has_a_tracking_link():
    _acs()
    couriers = linked_couriers()

    assert ("acs", "ACS Courier") in couriers
    assert [name for name, _label in couriers[-4:]] == [
        "ELTA",
        "Speedex",
        "DHL",
        "FedEx",
    ]
    for name, _label in couriers:
        link = tracking_url(name, "N-1")
        assert link is not None and "N-1" in link, name


def _boxnow():
    return ShippingProvider.objects.get_or_create(
        code="boxnow", defaults={"name": "BOX NOW"}
    )[0]


@pytest.mark.parametrize(
    ("carrier", "said"),
    [
        ("acs", "The parcel already has its voucher: ACS Courier, 9000000001."),
        ("boxnow", "The parcel already has its voucher: BOX NOW, 9000000001."),
    ],
)
def test_a_vouchers_number_is_the_shipments_own(client, carrier, said):
    """Also over a number staff typed on the order before the voucher."""
    _acs(), _boxnow()
    ShippingProvider.objects.filter(code="boxnow").update(name="BOX NOW")
    ShippingProvider.objects.filter(code="acs").update(name="ACS Courier")
    order = _order(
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

    page, data = _dialog(client, order, "ship_order")

    assert set(data) == {"_form_submitted", "shown"}
    assert said in _read(page)
    assert page.context["form"].effects() == [EMAILED]
    assert "ELTA, TYPED-1" not in _read(page)

    _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "POSTED"},
    )

    assert _stored(order) == (OrderStatus.SHIPPED, "9000000001", carrier)
    assert len(_emails_with("9000000001")) == 1


def _acs_request(order, **shipment):
    _acs()
    ShippingProvider.objects.filter(code="acs").update(name="ACS Courier")
    return AcsShipmentFactory(order=order, voucher_no=None, **shipment)


def _boxnow_request(order, **metadata):
    _boxnow()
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
    order = _order(OrderStatus.PROCESSING)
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

    page, data = _dialog(client, order, "ship_order")

    assert (waits in _read(page), lost in _read(page)) == (known, not known)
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

    _answer(client, order, "ship_order", data)

    assert _stored(order) == (OrderStatus.SHIPPED, "", "")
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
    order = _order(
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

    page = _read(client.get(_url(order, "ship_order")))

    assert said in page
    assert "was canceled. Write the number" not in page


def test_a_typed_number_is_named_beside_a_lost_voucher(client):
    order = _order(
        OrderStatus.PROCESSING,
        tracking_number="TYPED-1",
        shipping_carrier="ELTA",
    )
    _acs_request(order, voucher_request_unknown_at=timezone.now())

    page = client.get(_url(order, "ship_order"))

    assert "The order has this number meanwhile: ELTA, TYPED-1." in _read(page)
    assert "already has its voucher" not in _read(page)
    assert page.context["form"].effects() == [EMAILED]


def _with_canceled_voucher(carrier, status=OrderStatus.PROCESSING):
    """An order still holding the number of its canceled voucher."""
    order = _order(
        status, tracking_number="9000000001", shipping_carrier=carrier
    )
    if carrier == "acs":
        _acs()
        AcsShipmentFactory(
            order=order, voucher_no="9000000001", shipment_state="canceled"
        )
    else:
        _boxnow()
        BoxNowShipmentFactory(
            order=order, parcel_id="9000000001", parcel_state="canceled"
        )
    return order


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_canceled_vouchers_number_is_neither_offered_nor_sent(
    client, carrier
):
    order = _with_canceled_voucher(carrier)

    page, data = _dialog(client, order, "ship_order")

    assert (data["courier"], data["tracking_number"]) == ("", "")
    assert (
        "The voucher 9000000001 on this order was canceled. Write the number "
        "of the parcel you send now."
    ) in _read(page)
    mail.outbox.clear()

    refused = client.post(
        _url(order, "ship_order"),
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

    _answer(client, order, "ship_order", data)
    assert _stored(order) == (OrderStatus.SHIPPED, "", "")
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

    assert _stored(order)[0] == OrderStatus.SHIPPED
    assert mail.outbox == []
    order = Order.objects.get(pk=order.pk)
    assert shipped_email_waits(order)
    assert _page(client, order).context["customer_not_told"] is True

    order.add_tracking_info("NEW-2", "ELTA")
    assert len(_emails_with("NEW-2")) == 1


def test_a_number_the_shipment_no_longer_holds_stays_canceled():
    """Reset for a new voucher, the shipment keeps the old number only in its
    metadata; a voucher that is live again is not a canceled one."""
    order = _order(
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

    with pytest.raises(CanceledVoucherNumberError):
        add_tracking_info(order, "9000000001", "acs")

    assert _stored(order)[0] == OrderStatus.PROCESSING


def test_a_voucher_issued_meanwhile_keeps_its_number(client):
    order = _order(OrderStatus.PROCESSING)
    _, data = _dialog(client, order, "ship_order")
    AcsShipmentFactory(order=order, voucher_no="9000000001")

    said = _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "TYPED"},
    )

    assert said == _left_alone(order, "Processing", "Pending")
    assert _stored(order) == (OrderStatus.PROCESSING, "", "")


def test_a_second_answer_changes_nothing_and_writes_to_nobody(client):
    order = _order(OrderStatus.PENDING)
    _, data = _dialog(client, order, "ship_order")
    first = {**data, "courier": "ELTA", "tracking_number": "FIRST-1"}
    _answer(client, order, "ship_order", first)
    mail.outbox.clear()

    again = _answer(client, order, "ship_order", first)
    other = _answer(
        client, order, "ship_order", {**first, "tracking_number": "SECOND-2"}
    )

    left = _left_alone(order, "Shipped", "Pending")
    assert (again, other) == (left, left)
    assert _stored(order) == (OrderStatus.SHIPPED, "FIRST-1", "ELTA")
    assert mail.outbox == []


def test_a_page_left_open_says_that_the_order_moved(client):
    order = _order(OrderStatus.SHIPPED)

    page = client.get(_url(order, "ship_order"))

    assert "This does not fit the order as it is now: “Shipped”." in _read(page)
    assert "<form" not in page.content.decode()
    assert "submit" not in page.content.decode()
    assert _answer(
        client, order, "ship_order", _left_open(order)
    ) == _left_alone(order, "Shipped", "Pending")
    assert _stored(order)[0] == OrderStatus.SHIPPED


@pytest.mark.parametrize(
    ("payment", "why"),
    [
        (
            PaymentStatus.REFUNDED,
            (
                "This order is not to be sent: its online payment went back to "
                "the customer in full."
            ),
        ),
        (
            PaymentStatus.CANCELED,
            (
                "This order is not to be sent: its online payment was canceled "
                "and nothing was collected."
            ),
        ),
    ],
)
def test_the_page_says_why_an_order_is_not_sent(client, payment, why):
    order = _order(
        OrderStatus.PROCESSING,
        payment,
        pay_way=PayWayFactory.create_online_payment("viva_wallet"),
    )

    assert _page(client, order).context["order_warnings"] == [why]
    dialog = client.get(_url(order, "ship_order"))
    assert why in _read(dialog)
    assert "Someone may have changed it" not in _read(dialog)

    listed = client.post(
        reverse("admin:order_order_changelist"),
        {
            "action": "mark_as_shipped",
            "_selected_action": [order.pk],
            "index": "0",
        },
    )
    assert [str(m) for m in get_messages(listed.wsgi_request)] == [
        f"Order {order.pk} skipped: {why}"
    ]
    assert _stored(order)[0] == OrderStatus.PROCESSING


def test_an_order_that_is_not_there_is_not_found(client):
    order = _order(OrderStatus.PENDING)
    url = _url(order, "ship_order")
    Order.objects.filter(pk=order.pk).delete()

    assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    ("payment", "said"),
    [
        (PaymentStatus.PENDING, [CASH]),
        (PaymentStatus.COMPLETED, []),
        (
            PaymentStatus.PARTIALLY_REFUNDED,
            [
                (
                    "Its payment was received, and part of it went back to the "
                    "customer."
                )
            ],
        ),
    ],
)
def test_ship_says_what_follows(client, payment, said):
    order = _order(OrderStatus.PROCESSING, payment, document_type="RECEIPT")

    with mydata_enabled():
        form = client.get(_url(order, "ship_order")).context["form"]
        context = form.get_before_template_context(None)

    assert context["warnings"] == said
    assert context["effects"] == [EMAILED_IF_GIVEN, RECEIPT]


DISPUTE = (
    "A dispute is open on its payment: the customer's bank may take the money "
    "back."
)


def test_an_open_dispute_warns_and_refuses_nothing(client):
    disputed = {
        "disputed": True,
        "dispute_id": "dp_1",
        "dispute_status": "needs_response",
    }
    order = _order(
        OrderStatus.PROCESSING, PaymentStatus.COMPLETED, metadata=disputed
    )

    assert _page(client, order).context["order_warnings"] == [DISPUTE]
    assert _steps_shown(client, order) == [("ship_order", "primary")]
    page, data = _dialog(client, order, "ship_order")
    assert DISPUTE in _read(page)

    _answer(client, order, "ship_order", data)
    assert _stored(order)[0] == OrderStatus.SHIPPED


def test_a_dispute_opened_meanwhile_asks_again(client):
    """It moves neither the order's status nor its payment's."""
    order = _order(OrderStatus.PROCESSING, PaymentStatus.COMPLETED)
    _, data = _dialog(client, order, "ship_order")
    Order.objects.filter(pk=order.pk).update(
        metadata={
            "disputed": True,
            "dispute_id": "dp_1",
            "dispute_status": "needs_response",
        }
    )

    assert _answer(client, order, "ship_order", data) == _left_alone(
        order, "Processing", "Completed"
    )
    assert _stored(order)[0] == OrderStatus.PROCESSING


def test_another_couriers_same_number_is_not_the_canceled_one(client):
    order = _with_canceled_voucher("acs")
    _, data = _dialog(client, order, "ship_order")

    _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "9000000001"},
    )

    assert _stored(order) == (OrderStatus.SHIPPED, "9000000001", "ELTA")
    assert len(_emails_with("9000000001")) == 1


@pytest.mark.parametrize("name", ["ACS", "acs courier"])
def test_a_canceled_voucher_is_known_by_its_couriers_names(name):
    ShippingProvider.objects.filter(pk=_acs().pk).update(name="ACS Courier")
    order = _with_canceled_voucher("acs")

    with pytest.raises(CanceledVoucherNumberError):
        add_tracking_info(order, "9000000001", name)


def test_a_live_number_of_another_courier_does_not_clear_a_canceled_one():
    order = _with_canceled_voucher("acs")
    _boxnow()
    BoxNowShipmentFactory(
        order=order, parcel_id="9000000001", parcel_state="new"
    )

    assert not has_tracking_to_send(Order.objects.get(pk=order.pk))


def test_a_late_parcel_canceled_at_boxnow_is_a_canceled_number():
    order = _order(OrderStatus.PROCESSING)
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


def test_a_cancel_overtaken_by_the_parcel_is_refused_in_plain_words():
    order = _order(OrderStatus.SHIPPED)

    with pytest.raises(OrderNotCancelableError) as refused:
        OrderCancellation.cancel_order(order)

    assert refused.value.reason == (
        "An order that is “Shipped” cannot be canceled, only one that has not "
        "been sent."
    )


def test_ship_does_not_promise_an_email_that_already_left(client):
    order = _order(
        OrderStatus.PROCESSING,
        metadata={SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: True},
    )

    form = client.get(_url(order, "ship_order")).context["form"]

    assert form.effects() == [
        (
            "The shipping email of this order was sent already, or your store "
            "had it turned off then, so the customer gets no other."
        )
    ]


@pytest.mark.parametrize(
    ("language", "status", "reason"),
    [
        (
            "en",
            OrderStatus.PENDING,
            "It is “Pending” and can only become: Processing.",
        ),
        (
            "el",
            OrderStatus.PENDING,
            (
                "Είναι σε κατάσταση «Εκκρεμεί» και μπορεί να περάσει μόνο σε: "
                "Σε επεξεργασία."
            ),
        ),
        (
            "en",
            OrderStatus.COMPLETED,
            "It is “Completed”, which does not change any more.",
        ),
        (
            "el",
            OrderStatus.COMPLETED,
            "Είναι σε κατάσταση «Ολοκληρώθηκε», που δεν αλλάζει πια.",
        ),
    ],
)
def test_the_lists_menu_says_in_plain_words_why_not(
    client, language, status, reason
):
    order = _order(status)

    with translation.override(language):
        url = reverse("admin:order_order_changelist")
        answer = client.post(
            url,
            {
                "action": "mark_as_shipped",
                "_selected_action": [order.pk],
                "index": "0",
            },
        )

    [said] = [str(m) for m in get_messages(answer.wsgi_request)]
    assert said.endswith(f": {reason}")
    assert _stored(order)[0] == status


def test_the_list_opens_an_order_by_its_number_and_its_customer(client):
    order = _order(OrderStatus.PENDING, first_name="Maria", last_name="Pappa")

    page = client.get(reverse("admin:order_order_changelist"))

    columns = [
        name
        for name in page.context["cl"].list_display
        if name != "action_checkbox"
    ]
    assert columns == [
        "number",
        "customer",
        "created",
        "status_label",
        "follow_up_flag",
        "total",
        "payment_status_label",
        "payment_method_label",
        "shipment_state",
        "shipping_info",
        "order_source",
        "order_cart_source",
    ]
    links = re.findall(
        rf'<a href="[^"]*/order/order/{order.pk}/change/[^"]*"[^>]*>(.*?)</a>',
        page.content.decode(),
        re.DOTALL,
    )
    assert links[0].strip() == f"#{order.pk}"
    assert "Maria Pappa" in links[1]
