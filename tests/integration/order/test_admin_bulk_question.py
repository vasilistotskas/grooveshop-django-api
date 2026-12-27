"""The question before several orders are canceled, returned or refunded,
through the real pages of the store admin."""

from __future__ import annotations

from decimal import Decimal
from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from djmoney.money import Money

from order.admin import bulk_question
from order.admin.bulk_question import CONFIRMED, NAMED, as_shown
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.signals import order_canceled
from pay_way.factories import PayWayFactory
from shipping.models import ShippingProvider
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.viva import FakeVivaApi
from tests.utils.voucher_states import order_with_voucher
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

LIST = "admin:order_order_changelist"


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


def _order(
    status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING, **kwargs
):
    return OrderFactory(
        **{
            "status": status,
            "payment_status": payment_status,
            "pay_way": PayWayFactory(),
            "payment_id": "",
            "num_order_items": 0,
            "tracking_number": "",
            "shipping_carrier": "",
            "confirmed_at": timezone.now(),
            **kwargs,
        }
    )


def _received(order, amount, kind=PaymentTransactionKind.CHARGE):
    return PaymentTransaction.objects.create(
        order=order,
        provider=order.pay_way.provider_code or "bank_transfer",
        provider_reference=f"ref-{order.pk}",
        kind=kind,
        amount=Money(Decimal(amount), "EUR"),
    )


def _paid_by_card():
    order = _order(
        OrderStatus.PROCESSING,
        PaymentStatus.COMPLETED,
        payment_id="b1a3067c-321b-4ec6-bc9d-1778aef2a19d",
        amount_due=Money(Decimal("21.10"), "EUR"),
        pay_way=PayWayFactory.create_online_payment("viva_wallet"),
    )
    _received(order, "21.10")
    return order


def _run(client, action, *orders, confirmed=False, query="", told=()):
    data = {"action": action, "_selected_action": [o.pk for o in orders]}
    if confirmed:
        data[CONFIRMED] = [as_shown(o) for o in orders]
        data[NAMED] = list(told)
    else:
        data["index"] = "0"
    return client.post(reverse(LIST) + query, data)


def _statuses(*orders):
    found = dict(
        Order.objects.filter(pk__in=[o.pk for o in orders]).values_list(
            "pk", "status"
        )
    )
    return [found[o.pk] for o in orders]


@pytest.mark.parametrize(
    ("action", "before", "after"),
    [
        ("mark_as_canceled", OrderStatus.PENDING, OrderStatus.CANCELED),
        ("mark_as_returned", OrderStatus.SHIPPED, OrderStatus.RETURNED),
        ("mark_as_refunded", OrderStatus.RETURNED, OrderStatus.REFUNDED),
    ],
)
def test_nothing_changes_before_the_answer(client, action, before, after):
    order = _order(before)

    page = _run(client, action, order)

    assert page.status_code == 200
    assert [o for o, _shown, _gets in page.context["changes"]] == [order]
    assert _statuses(order) == [before]

    assert _run(client, action, order, confirmed=True).status_code == 302
    assert _statuses(order) == [after]


def test_the_page_names_the_orders_and_posts_only_what_changes(client):
    changes, stays = _order(), _order(OrderStatus.COMPLETED)

    page = _run(client, "mark_as_canceled", changes, stays)

    html = unescape(page.content.decode())
    for order in (changes, stays):
        assert f"#{order.pk} {order.customer_full_name}" in html
    posted = 'name="_selected_action" value="{}"'
    assert posted.format(changes.pk) in html
    assert posted.format(stays.pk) not in html
    assert page.context["stays"] == [(stays, "It is “Completed”.")]
    assert page.context["button"] == "Yes, cancel 1 order"


def test_the_way_back_and_the_answer_keep_the_filter(client):
    order = _order()
    query = "?status__exact=PENDING"

    page = _run(client, "mark_as_canceled", order, query=query)

    assert page.context["back"] == reverse(LIST) + query
    answered = _run(
        client, "mark_as_canceled", order, query=query, confirmed=True
    )
    assert answered["Location"] == reverse(LIST) + query
    assert _statuses(order) == [OrderStatus.CANCELED]


@pytest.mark.parametrize("query", ["", "?status__exact=PENDING"])
def test_an_order_that_moved_on_meanwhile_is_named_and_left(client, query):
    """Also one the change could still apply to: the page was about an
    order nobody had paid."""
    moved, still = _order(), _order()
    data = {
        "action": "mark_as_canceled",
        "_selected_action": [moved.pk, still.pk],
        CONFIRMED: [as_shown(moved), as_shown(still)],
    }
    Order.objects.filter(pk=moved.pk).update(status=OrderStatus.PROCESSING)

    response = client.post(reverse(LIST) + query, data)

    assert _statuses(moved, still) == [
        OrderStatus.PROCESSING,
        OrderStatus.CANCELED,
    ]
    assert str(next(iter(get_messages(response.wsgi_request)))) == (
        f"Order #{moved.pk} changed while you were being asked and was left "
        "as it is. Look at it again."
    )


def test_an_order_paid_meanwhile_is_left(client):
    order = _order()
    shown = as_shown(order)
    Order.objects.filter(pk=order.pk).update(
        payment_status=PaymentStatus.COMPLETED
    )

    client.post(
        reverse(LIST),
        {
            "action": "mark_as_canceled",
            "_selected_action": [order.pk],
            CONFIRMED: [shown],
        },
    )

    assert _statuses(order) == [OrderStatus.PENDING]


def test_an_order_paid_while_the_batch_runs_is_left(client):
    """The first order's cancel waits on a provider; the second is paid
    meanwhile, after the page's answer was checked."""
    orders = [_order(), _order()]

    def pay_the_others(sender, order, **kwargs):
        Order.objects.filter(
            pk__in=[o.pk for o in orders if o.pk != order.pk]
        ).update(payment_status=PaymentStatus.COMPLETED)

    order_canceled.connect(pay_the_others)
    try:
        response = _run(client, "mark_as_canceled", *orders, confirmed=True)
    finally:
        order_canceled.disconnect(pay_the_others)

    assert sorted(_statuses(*orders)) == [
        OrderStatus.CANCELED,
        OrderStatus.PENDING,
    ]
    said = [str(m) for m in get_messages(response.wsgi_request)]
    assert any("It changed while you were being asked." in m for m in said)


def test_too_many_orders_are_not_asked_about(client, monkeypatch):
    monkeypatch.setattr(bulk_question, "MOST_ORDERS", 1)
    orders = [_order(), _order()]

    response = _run(client, "mark_as_canceled", *orders)

    assert _statuses(*orders) == [OrderStatus.PENDING] * 2
    assert [str(m) for m in get_messages(response.wsgi_request)] == [
        "Choose at most 1 orders at a time."
    ]


def test_with_nothing_to_change_the_action_says_why_at_once(client):
    order = _order(OrderStatus.COMPLETED)

    response = _run(client, "mark_as_canceled", order)

    assert response.status_code == 302
    assert [str(m) for m in get_messages(response.wsgi_request)] == [
        f"Order {order.pk} skipped: It is “Completed”."
    ]


class TestWhatACancelGives:
    def _gets(self, client, order):
        page = _run(client, "mark_as_canceled", order)
        [(asked, _shown, gets)] = page.context["changes"]
        assert asked == order
        return gets

    def test_unpaid(self, client):
        assert self._gets(client, _order()) == [
            "Nothing has been paid, so no money goes back."
        ]

    def test_a_customer_never_told_gets_no_email(self, client):
        order = _order()
        Order.objects.filter(pk=order.pk).update(confirmed_at=None)

        assert self._gets(client, order)[0] == (
            "No email: the order was never confirmed, so its customer was "
            "not told about it."
        )

    def test_paid_by_card_and_the_cancel_keeps_its_word(self, client):
        order = _paid_by_card()

        assert self._gets(client, order) == [
            "€21.10 goes back the way it was paid."
        ]

        with FakeVivaApi():
            _run(client, "mark_as_canceled", order, confirmed=True)
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED

    def test_a_dispute_holds_the_money(self, client):
        order = _paid_by_card()
        order.metadata = {
            "disputed": True,
            "dispute_id": "dp_1",
            "dispute_status": "needs_response",
        }
        order.save(update_fields=["metadata"])

        [gets] = self._gets(client, order)
        assert gets == (
            "No money for now: a dispute is open on the payment. Refund it "
            "once the dispute closes."
        )

    @pytest.mark.parametrize("payment_id", ["", "bank-ref-1"])
    def test_paid_by_bank_transfer(self, client, payment_id):
        order = _order(
            OrderStatus.PROCESSING,
            PaymentStatus.COMPLETED,
            payment_id=payment_id,
            amount_due=Money(Decimal("50.00"), "EUR"),
        )
        _received(order, "50.00", PaymentTransactionKind.OFFLINE_COLLECTION)

        [gets] = self._gets(client, order)
        assert gets == (
            "€50.00 was paid to you directly: you have to give it back "
            "yourself."
        )


def test_a_return_says_that_the_money_stays(client):
    order = _paid_by_card()
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.DELIVERED)

    page = _run(client, "mark_as_returned", order)

    assert [gets for _order, _shown, gets in page.context["changes"]] == [
        ["€21.10 of theirs stays with you until you refund it."]
    ]


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_return_names_the_parcel_its_courier_delivered(client, carrier):
    """The order follows another one, which its customer refused: they have
    the goods all the same."""
    order = order_with_voucher(carrier, "live", status=OrderStatus.DELIVERED)
    shipment = getattr(order, f"{carrier}_shipment")
    field = {"acs": "shipment_state", "boxnow": "parcel_state"}[carrier]
    number = {"acs": "voucher_no", "boxnow": "parcel_id"}[carrier]
    Order.objects.filter(pk=order.pk).update(
        tracking_number="EL-B", shipping_carrier="ELTA"
    )

    page = _run(client, "mark_as_returned", order)
    assert [gets for _order, _shown, gets in page.context["changes"]] == [[]]

    type(shipment).objects.filter(pk=shipment.pk).update(**{field: "delivered"})
    page = _run(client, "mark_as_returned", order)

    name = ShippingProvider.objects.get(code=carrier).name
    assert [gets for _order, _shown, gets in page.context["changes"]] == [
        [
            (
                f"{name} delivered parcel {getattr(shipment, number)}. If the "
                "customer kept it, do not mark the order as returned: that takes "
                "the sale back."
            )
        ]
    ]


@pytest.mark.parametrize("carrier", ["acs", "boxnow"])
def test_a_parcel_delivered_after_the_page_stops_the_return(client, carrier):
    """Its delivery moves neither the order nor its payment, and it would have
    changed the answer. Asked again, with the parcel named, the answer
    counts."""
    order = order_with_voucher(carrier, "live", status=OrderStatus.DELIVERED)
    shipment = getattr(order, f"{carrier}_shipment")
    Order.objects.filter(pk=order.pk).update(
        tracking_number="EL-B", shipping_carrier="ELTA"
    )
    order.refresh_from_db()
    assert _run(client, "mark_as_returned", order).context["told"] == []
    field = {"acs": "shipment_state", "boxnow": "parcel_state"}[carrier]
    type(shipment).objects.filter(pk=shipment.pk).update(**{field: "delivered"})

    answer = _run(client, "mark_as_returned", order, confirmed=True)

    [said] = [str(m) for m in get_messages(answer.wsgi_request)]
    assert said.startswith(f"Order {order.pk} skipped: ")
    assert "If the customer kept it, do not mark the order as returned" in said
    assert _statuses(order) == [OrderStatus.DELIVERED]

    page = _run(client, "mark_as_returned", order)
    html = unescape(page.content.decode())
    [told] = page.context["told"]
    assert f'name="{NAMED}" value="{told}"' in html

    _run(client, "mark_as_returned", order, confirmed=True, told=[told])

    assert _statuses(order) == [OrderStatus.RETURNED]


def test_an_order_whose_money_is_still_held_is_not_closed_as_refunded(client):
    held, returned = _paid_by_card(), _order(OrderStatus.RETURNED)
    Order.objects.filter(pk=held.pk).update(status=OrderStatus.RETURNED)

    page = _run(client, "mark_as_refunded", held, returned)

    assert [order for order, _shown, _gets in page.context["changes"]] == [
        returned
    ]
    assert page.context["stays"] == [
        (held, "Its payment has not gone back yet: refund it first.")
    ]


class TestShippedWithoutTracking:
    NOT_TOLD = "has not been told yet"

    def _ship(self, client, order):
        response = _run(client, "mark_as_shipped", order)
        return [str(m) for m in get_messages(response.wsgi_request)]

    def _page(self, client, order):
        url = reverse("admin:order_order_change", args=[order.pk])
        return client.get(url)

    @pytest.mark.parametrize("carrier", ["", "ACS"])
    def test_staff_are_told_that_the_customer_is_not(self, client, carrier):
        order = _order(OrderStatus.PROCESSING, shipping_carrier=carrier)

        marked, waits = self._ship(client, order)

        assert marked == f"Order {order.pk} marked as shipped"
        assert self.NOT_TOLD in waits
        assert self._page(client, order).context["customer_not_told"]

    def test_with_tracking_there_is_nothing_to_say(self, client):
        order = _order(
            OrderStatus.PROCESSING, tracking_number="1", shipping_carrier="ACS"
        )

        assert len(self._ship(client, order)) == 1
        assert not self._page(client, order).context["customer_not_told"]

    def test_an_order_not_shipped_yet_shows_no_notice(self, client):
        page = self._page(client, _order(OrderStatus.PROCESSING))
        assert not page.context["customer_not_told"]


def test_an_order_offers_no_delete(client):
    order = _order()
    page = client.get(reverse("admin:order_order_change", args=[order.pk]))

    delete = reverse("admin:order_order_delete", args=[order.pk])
    assert delete not in page.content.decode()
    assert client.get(delete).status_code == 403
    listing = client.get(reverse(LIST))
    assert "delete_selected" not in listing.content.decode()
