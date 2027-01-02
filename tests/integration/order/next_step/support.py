"""What the tests of an order's next step share: the pages, their dialogs
and what staff read after an answer."""

from __future__ import annotations

from html import unescape

from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse

from order.admin.next_step_forms import ShipOrderForm
from order.enum.status import PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider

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


def an_order(status, payment_status=PaymentStatus.PENDING, **kwargs):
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


def paid_back(status, settlement=PaySettlement.ONLINE):
    return an_order(
        status,
        PaymentStatus.REFUNDED,
        pay_way=PayWayFactory(settlement=settlement),
    )


def step_url(order, step):
    return reverse(f"admin:order_order_{step}", args=[order.pk])


def page_of(client, order):
    return client.get(reverse("admin:order_order_change", args=[order.pk]))


def dialog(client, order, step):
    """The dialog of *step* and what its form would post back."""
    page = client.get(step_url(order, step))
    form = page.context["form"]
    return page, {name: form[name].value() or "" for name in form.fields} | {
        "_form_submitted": "on"
    }


def left_open(order):
    """What a "Ship" dialog opened on *order* as it is now posts back."""
    return {"_form_submitted": "on", "shown": ShipOrderForm.state_of(order)}


def text_of(page):
    return " ".join(unescape(page.content.decode()).split())


def answer(client, order, step, data):
    """The messages staff read after answering a dialog."""
    answer = client.post(step_url(order, step), data)
    assert answer.headers.get("HX-Redirect") == reverse(
        "admin:order_order_change", args=[order.pk]
    ), answer.context["form"].errors
    said = [str(m) for m in get_messages(answer.wsgi_request)]
    # Read: the next answer's messages are its own.
    client.cookies.pop("messages", None)
    return said


def stored(order):
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)


def emails_with(text):
    return [m for m in mail.outbox if text in m.body]


def left_alone(order, status, payment):
    return [
        (
            f"Nothing was changed: order {order.pk} is not as it was when you "
            f"opened it. It is now “{status}” and its payment “{payment}”."
        )
    ]


def acs():
    return ShippingProvider.objects.get_or_create(
        code="acs", defaults={"name": "ACS Courier"}
    )[0]


def boxnow():
    return ShippingProvider.objects.get_or_create(
        code="boxnow", defaults={"name": "BOX NOW"}
    )[0]
