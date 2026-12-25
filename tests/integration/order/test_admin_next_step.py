"""An order moves on, and ships, from its own page: the buttons, their
dialogs and what an answer does, through the real pages of the store admin."""

from __future__ import annotations

import re
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import translation

from order.admin.order import OrderAdmin
from order.couriers import linked_couriers, tracking_url
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.tasks.email import SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsShipmentFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.mydata import mydata_enabled
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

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
        _, data = _dialog(client, order, "ship_order")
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


def test_a_vouchers_number_is_the_carriers(client):
    _acs()
    order = _order(
        OrderStatus.PROCESSING,
        tracking_number="9000000001",
        shipping_carrier="acs",
    )
    AcsShipmentFactory(order=order, voucher_no="9000000001")

    page, data = _dialog(client, order, "ship_order")

    assert set(data) == {"_form_submitted", "shown"}
    assert (
        "The parcel already has its voucher: ACS Courier, 9000000001."
        in " ".join(unescape(page.content.decode()).split())
    )

    _answer(
        client,
        order,
        "ship_order",
        {**data, "courier": "ELTA", "tracking_number": "TYPED"},
    )

    assert _stored(order) == (OrderStatus.SHIPPED, "9000000001", "acs")
    assert len(_emails_with("9000000001")) == 1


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

    page, data = _dialog(client, order, "ship_order")

    assert set(data) == {"_form_submitted", "shown"}
    assert (
        "This does not fit the order as it is now: “Shipped”, its payment "
        "“Pending”."
    ) in " ".join(unescape(page.content.decode()).split())
    assert _answer(client, order, "ship_order", data) == _left_alone(
        order, "Shipped", "Pending"
    )
    assert _stored(order)[0] == OrderStatus.SHIPPED


def test_an_order_that_is_not_there_is_not_found(client):
    order = _order(OrderStatus.PENDING)
    url = _url(order, "ship_order")
    Order.objects.filter(pk=order.pk).delete()

    assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    ("payment", "said"),
    [(PaymentStatus.PENDING, CASH), (PaymentStatus.COMPLETED, None)],
)
def test_ship_says_what_follows(client, payment, said):
    order = _order(OrderStatus.PROCESSING, payment, document_type="RECEIPT")

    with mydata_enabled():
        form = client.get(_url(order, "ship_order")).context["form"]
        context = form.get_before_template_context(None)

    assert context["payment"] == said
    assert context["effects"] == [EMAILED, RECEIPT]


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
