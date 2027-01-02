"""An order moves on, and ships, from its own page: the buttons, their
dialogs and what an answer does, through the real pages of the store admin."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse
from django.utils import translation

from order.admin.order import OrderAdmin
from order.couriers import linked_couriers, tracking_url
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import (
    OrderNotCancelableError,
)
from order.lifecycle.cancel import OrderCancellation
from order.models.order import Order
from order.tasks.shipping_email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from tests.integration.order.next_step.support import (
    CASH,
    EMAILED_IF_GIVEN,
    RECEIPT,
    acs,
    an_order,
    answer,
    dialog,
    emails_with,
    left_alone,
    left_open,
    page_of,
    paid_back,
    step_url,
    stored,
    text_of,
)
from tests.utils.mydata import mydata_enabled

pytestmark = pytest.mark.django_db

WENT_BACK = (
    "This order is not to be sent: its payment went back to the customer in "
    "full."
)
CANCEL_THE_VOUCHER = (
    "The order has a courier voucher, or one was just asked for. Cancel it on "
    "the order's courier shipment, so that no parcel leaves and no courier "
    "asks the customer for cash."
)
STEPS = {
    "start_processing",
    "ship_order",
    "record_delivered",
    "complete_order",
    "confirm_offline_payment",
}


def _steps_shown(client, order):
    """The step buttons of the page and of its "···" menu, with the variant
    of each."""
    context = page_of(client, order).context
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
        (
            OrderStatus.DELIVERED,
            [
                ("confirm_offline_payment", "primary"),
                ("complete_order", "default"),
            ],
        ),
        (OrderStatus.COMPLETED, [("confirm_offline_payment", "primary")]),
        (OrderStatus.CANCELED, []),
        (OrderStatus.RETURNED, []),
        (OrderStatus.REFUNDED, []),
    ],
)
def test_the_page_offers_the_next_step_alone(client, status, steps):
    assert _steps_shown(client, an_order(status)) == steps


def test_a_delivered_order_that_is_paid_is_completed_next(client):
    order = an_order(OrderStatus.DELIVERED, PaymentStatus.COMPLETED)

    assert _steps_shown(client, order) == [("complete_order", "primary")]


@pytest.mark.parametrize(
    ("status", "steps"),
    [
        (OrderStatus.PENDING, ["start_processing", "ship_order"]),
        (OrderStatus.DELIVERED, ["confirm_offline_payment", "complete_order"]),
    ],
)
def test_the_next_step_is_the_first_button_of_the_page(client, status, steps):
    order = an_order(status)

    buttons = page_of(client, order).context["actions_detail"][:2]

    assert [each["path"] for each in buttons] == [
        step_url(order, step) for step in steps
    ]


@pytest.mark.parametrize(
    ("status", "steps"),
    [
        (OrderStatus.PENDING, []),
        (OrderStatus.PROCESSING, []),
        (OrderStatus.SHIPPED, [("record_delivered", "primary")]),
    ],
)
@pytest.mark.parametrize(
    "settlement", [PaySettlement.ONLINE, PaySettlement.COURIER_CASH]
)
def test_an_order_paid_back_in_full_is_not_shipped(
    client, settlement, status, steps
):
    order = paid_back(status, settlement)

    assert _steps_shown(client, order) == steps

    if not steps:
        data = left_open(order)
        labels = {
            OrderStatus.PENDING: "Pending",
            OrderStatus.PROCESSING: "Processing",
        }
        assert answer(client, order, "ship_order", data) == left_alone(
            order, labels[status], "Refunded"
        )
        assert stored(order) == (status, "", "")


def test_who_may_not_change_orders_gets_no_button(client):
    order = an_order(OrderStatus.PENDING)

    with patch.object(OrderAdmin, "has_change_permission", return_value=False):
        assert _steps_shown(client, order) == []
        refused = client.post(
            step_url(order, "ship_order"), {"_form_submitted": "on"}
        )

    assert refused.status_code == 403
    assert stored(order) == (OrderStatus.PENDING, "", "")


def test_the_voucher_download_waits_for_the_voucher(client):
    without = an_order(OrderStatus.PROCESSING)
    provider = AcsShipmentFactory(
        order=an_order(OrderStatus.PROCESSING), voucher_no="9000000001"
    ).order
    provider.shipping_provider = acs()
    provider.save(update_fields=["shipping_provider"])

    def offers(order):
        return step_url(order, "download_shipping_voucher") in [
            each.get("path")
            for each in page_of(client, order).context["actions_detail"]
        ]

    assert (offers(without), offers(provider)) == (False, True)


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
    order = an_order(before)

    _, data = dialog(client, order, step)
    assert stored(order)[0] == before

    assert answer(client, order, step, data) == [
        f"Order {order.pk} marked as {said}"
    ]
    assert stored(order)[0] == after
    entry = LogEntry.objects.get(object_id=str(order.pk))
    assert entry.get_change_message() == "Changed Status."


@pytest.mark.parametrize(
    "status", [OrderStatus.PENDING, OrderStatus.PROCESSING]
)
def test_ship_is_one_act_and_tells_the_customer_the_number(client, status):
    order = an_order(status)
    _, data = dialog(client, order, "ship_order")

    said = answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "EL123456789GR"},
    )

    assert said == [f"Order {order.pk} marked as shipped"]
    assert stored(order) == (OrderStatus.SHIPPED, "EL123456789GR", "ELTA")
    assert [m.to for m in emails_with("EL123456789GR")] == [
        ["buyer@example.com"]
    ]
    assert not page_of(client, order).context["customer_not_told"]


def test_a_store_that_delivers_itself_ships_with_no_number(client):
    order = an_order(OrderStatus.PENDING)
    _, data = dialog(client, order, "ship_order")
    mail.outbox.clear()

    assert answer(client, order, "ship_order", data) == [
        f"Order {order.pk} marked as shipped"
    ]

    assert stored(order) == (OrderStatus.SHIPPED, "", "")
    assert mail.outbox == []
    assert page_of(client, order).context["customer_not_told"] is True


def test_a_number_taken_out_of_the_dialog_is_taken_off_the_order(client):
    order = an_order(
        OrderStatus.PROCESSING, tracking_number="OLD-1", shipping_carrier="elta"
    )
    _, data = dialog(client, order, "ship_order")
    assert (data["courier"], data["tracking_number"]) == ("ELTA", "OLD-1")

    answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "", "tracking_number": ""},
    )

    assert stored(order) == (OrderStatus.SHIPPED, "", "")
    assert emails_with("OLD-1") == []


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
    order = an_order(OrderStatus.PROCESSING)
    _, data = dialog(client, order, "ship_order")

    answer = client.post(step_url(order, "ship_order"), {**data, **given})

    assert answer.context["form"].errors == {field: [error]}
    assert stored(order) == (OrderStatus.PROCESSING, "", "")


def test_a_courier_that_is_not_listed_is_written(client):
    order = an_order(OrderStatus.PROCESSING)
    _, data = dialog(client, order, "ship_order")

    answer(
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

    assert stored(order) == (OrderStatus.SHIPPED, "GT1", "Γενική Ταχυδρομική")


def test_every_courier_offered_has_a_tracking_link():
    acs()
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


def test_a_second_answer_changes_nothing_and_writes_to_nobody(client):
    order = an_order(OrderStatus.PENDING)
    _, data = dialog(client, order, "ship_order")
    first = {**data, "courier": "ELTA", "tracking_number": "FIRST-1"}
    answer(client, order, "ship_order", first)
    mail.outbox.clear()

    again = answer(client, order, "ship_order", first)
    other = answer(
        client, order, "ship_order", {**first, "tracking_number": "SECOND-2"}
    )

    left = left_alone(order, "Shipped", "Pending")
    assert (again, other) == (left, left)
    assert stored(order) == (OrderStatus.SHIPPED, "FIRST-1", "ELTA")
    assert mail.outbox == []


def test_a_page_left_open_says_that_the_order_moved(client):
    order = an_order(OrderStatus.SHIPPED)

    page = client.get(step_url(order, "ship_order"))

    assert "This does not fit the order as it is now: “Shipped”." in text_of(
        page
    )
    assert "<form" not in page.content.decode()
    assert "submit" not in page.content.decode()
    assert answer(client, order, "ship_order", left_open(order)) == left_alone(
        order, "Shipped", "Pending"
    )
    assert stored(order)[0] == OrderStatus.SHIPPED


@pytest.mark.parametrize(
    ("settlement", "payment", "why"),
    [
        (
            PaySettlement.ONLINE,
            PaymentStatus.REFUNDED,
            WENT_BACK,
        ),
        (PaySettlement.COURIER_CASH, PaymentStatus.REFUNDED, WENT_BACK),
        (PaySettlement.OFFLINE_TRANSFER, PaymentStatus.REFUNDED, WENT_BACK),
        (
            PaySettlement.ONLINE,
            PaymentStatus.CANCELED,
            (
                "This order is not to be sent: its online payment was canceled "
                "and nothing was collected."
            ),
        ),
    ],
)
def test_the_page_says_why_an_order_is_not_sent(
    client, settlement, payment, why
):
    order = an_order(
        OrderStatus.PROCESSING,
        payment,
        pay_way=PayWayFactory(settlement=settlement),
    )

    assert page_of(client, order).context["order_warnings"] == [why]
    dialog = client.get(step_url(order, "ship_order"))
    assert why in text_of(dialog)
    assert "Someone may have changed it" not in text_of(dialog)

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
    assert stored(order)[0] == OrderStatus.PROCESSING


@pytest.mark.parametrize("status", [OrderStatus.PENDING, OrderStatus.SHIPPED])
@pytest.mark.parametrize(
    ("payment", "voucher", "asked"),
    [
        (PaymentStatus.REFUNDED, {"with_voucher": True}, True),
        (
            PaymentStatus.REFUNDED,
            {"voucher_request_unknown_at": "2027-01-02T10:00:00Z"},
            True,
        ),
        (PaymentStatus.REFUNDED, {}, False),
        (
            PaymentStatus.REFUNDED,
            {
                "with_voucher": True,
                "shipment_state": AcsShipmentState.CANCELED,
            },
            False,
        ),
        (PaymentStatus.PENDING, {"with_voucher": True}, False),
    ],
    ids=["voucher", "request", "none", "canceled", "still to be paid"],
)
def test_the_page_asks_for_the_voucher_of_one_not_sent_to_be_canceled(
    client, status, payment, voucher, asked
):
    """Nothing cancels it by itself. One that left is its courier's."""
    order = an_order(status, payment, shipping_provider=acs())
    AcsShipmentFactory(order=order, **voucher)

    refunded = payment == PaymentStatus.REFUNDED
    waits = status == OrderStatus.PENDING
    assert page_of(client, order).context["order_warnings"] == [
        *([WENT_BACK] if refunded and waits else []),
        *([CANCEL_THE_VOUCHER] if asked and waits else []),
    ]


def test_an_order_that_is_not_there_is_not_found(client):
    order = an_order(OrderStatus.PENDING)
    url = step_url(order, "ship_order")
    Order._base_manager.filter(pk=order.pk).delete()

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
    order = an_order(
        OrderStatus.PROCESSING,
        payment,
        document_type="RECEIPT",
        payment_method="" if payment == PaymentStatus.PENDING else "acs_cod",
    )

    with mydata_enabled():
        form = client.get(step_url(order, "ship_order")).context["form"]
        context = form.get_before_template_context(None)

    assert context["warnings"] == said
    assert context["effects"] == [EMAILED_IF_GIVEN, RECEIPT]


def test_a_partly_refunded_charge_that_never_paid_is_no_payment(client):
    """It did not match the order, and was booked for review."""
    order = an_order(
        OrderStatus.DELIVERED,
        PaymentStatus.PARTIALLY_REFUNDED,
        payment_method="",
    )

    form = client.get(step_url(order, "complete_order")).context["form"]

    assert form.get_before_template_context(None)["warnings"] == [
        "Its payment is not recorded as received: Partially Refunded."
    ]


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
    order = an_order(
        OrderStatus.PROCESSING, PaymentStatus.COMPLETED, metadata=disputed
    )

    assert page_of(client, order).context["order_warnings"] == [DISPUTE]
    assert _steps_shown(client, order) == [("ship_order", "primary")]
    page, data = dialog(client, order, "ship_order")
    assert DISPUTE in text_of(page)

    answer(client, order, "ship_order", data)
    assert stored(order)[0] == OrderStatus.SHIPPED


def test_a_dispute_opened_meanwhile_asks_again(client):
    """It moves neither the order's status nor its payment's."""
    order = an_order(OrderStatus.PROCESSING, PaymentStatus.COMPLETED)
    _, data = dialog(client, order, "ship_order")
    Order.objects.filter(pk=order.pk).update(
        metadata={
            "disputed": True,
            "dispute_id": "dp_1",
            "dispute_status": "needs_response",
        }
    )

    assert answer(client, order, "ship_order", data) == left_alone(
        order, "Processing", "Completed"
    )
    assert stored(order)[0] == OrderStatus.PROCESSING


def test_a_cancel_overtaken_by_the_parcel_is_refused_in_plain_words():
    order = an_order(OrderStatus.SHIPPED)

    with pytest.raises(OrderNotCancelableError) as refused:
        OrderCancellation.cancel_order(order)

    assert refused.value.reason == (
        "An order that is “Shipped” cannot be canceled, only one that has not "
        "been sent."
    )


def test_ship_does_not_promise_an_email_that_already_left(client):
    order = an_order(
        OrderStatus.PROCESSING,
        metadata={SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: True},
    )

    form = client.get(step_url(order, "ship_order")).context["form"]

    assert form.effects() == [
        (
            "The shipping email of this order was sent already, or your store "
            "had it turned off then, so the customer gets no other."
        )
    ]


def test_ship_does_not_call_an_email_sent_that_a_task_still_has(client):
    """The task may yet give it back."""
    order = an_order(
        OrderStatus.PROCESSING,
        metadata={SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: "a-task-id"},
    )

    form = client.get(step_url(order, "ship_order")).context["form"]

    assert form.effects() == [EMAILED_IF_GIVEN]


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
    order = an_order(status)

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
    assert stored(order)[0] == status


def test_the_list_opens_an_order_by_its_number_and_its_customer(client):
    order = an_order(OrderStatus.PENDING, first_name="Maria", last_name="Pappa")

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
