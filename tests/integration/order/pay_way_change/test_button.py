"""The order page's "Change payment method": the one way staff have to change
how a placed order is paid."""

from __future__ import annotations

from datetime import timedelta
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from admin.displays import format_dt
from order.lifecycle import pay_way_change
from order.models.order import Order
from order.serializers.order_write import OrderWriteSerializer
from tests.integration.order.pay_way_change.support import (
    LINK,
    PENDING,
    an_order,
    cash,
    row,
    transfer,
    viva,
    with_link,
)
from tests.utils.admin_forms import submit_change_page
from tests.utils.viva import FakeVivaApi

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("vouchers")]

TOTAL_STAYS = (
    "What the order costs stays as it is: no fee of a payment method is added "
    "or taken off."
)


def _page(order: Order) -> str:
    return reverse("admin:order_order_change", args=[order.pk])


def _button(order: Order) -> str:
    return reverse("admin:order_order_change_pay_way", args=[order.pk])


def _press(client, order: Order, pay_way) -> list[str]:
    """What staff read after the dialog is answered with *pay_way*."""
    answer = client.post(
        _button(order), {"_form_submitted": "on", "pay_way": str(pay_way.pk)}
    )
    assert answer.headers["HX-Redirect"] == _page(order)
    return [str(m) for m in get_messages(answer.wsgi_request)]


class TestTheOrdersPage:
    def test_the_form_cannot_change_it(self, client):
        order = an_order(viva())
        new = cash()

        answer = submit_change_page(
            client, _page(order), pay_way=str(new.pk), customer_notes="x"
        )

        assert answer.status_code == 302
        stored = row(order)
        assert stored["customer_notes"] == "x"
        assert stored["pay_way_id"] == order.pay_way_id

    @pytest.mark.parametrize(
        ("fields", "shown"),
        [({}, True), ({"payment_status": "COMPLETED"}, False)],
        ids=["unpaid", "paid"],
    )
    def test_the_button(self, client, fields, shown):
        cash()
        order = an_order(viva(), **fields)

        page = client.get(_page(order)).content.decode()

        assert (_button(order) in page) is shown

    def test_no_api_takes_one(self):
        assert OrderWriteSerializer().fields["pay_way"].read_only


class TestTheDialog:
    def _dialog(self, client, order: Order) -> tuple[list[str], list[str]]:
        """The choices, and what the dialog says of them."""
        page = client.get(_button(order))
        form = page.context["form"]
        return (
            [str(label) for _value, label in form.fields["pay_way"].choices],
            [
                str(each)
                for each in form.get_before_template_context(None)["effects"]
            ],
        )

    def test_for_an_order_nobody_was_told_of(self, client):
        cash()
        transfer(active=False)
        order = with_link(an_order(viva(), courier="acs"))

        labels, effects = self._dialog(client, order)

        assert "Pay On Delivery" in labels
        assert "Bank Transfer (switched off at checkout)" in labels
        assert effects == [
            (
                "The online payment the customer may have opened is ended "
                "first, so that they cannot pay twice. If they have paid, or "
                "are paying now, nothing changes and you read why."
            ),
            (
                "With a payment on delivery or a bank transfer, the order is "
                "confirmed at once: the customer gets the email that you "
                "received it, and your team the email of a new order. If it "
                "goes with a courier, its voucher is asked for."
            ),
            TOTAL_STAYS,
        ]

    def test_for_an_announced_order(self, client):
        order = an_order(cash())
        viva()

        now = timezone.now()

        with FakeVivaApi(), patch.object(timezone, "now", return_value=now):
            _labels, effects = self._dialog(client, order)

        until = format_dt(now + timedelta(minutes=30))
        assert effects == [
            "The customer is not told of the change: tell them yourself.",
            (
                "With an online payment, the customer pays from the order's "
                f"page until {until}. After that, an unpaid order is "
                "canceled. No email tells them: tell them yourself."
            ),
            TOTAL_STAYS,
        ]

    def test_an_order_it_does_not_fit_says_why(self, client):
        order = an_order(viva(), payment_status="COMPLETED")

        page = client.get(_button(order))

        assert str(pay_way_change.PAID) in unescape(page.content.decode())

    def test_an_order_nothing_fits(self, client):
        """A locker order of a store with no other pay way for one."""
        order = an_order(viva(), courier="boxnow")
        type(order.pay_way).objects.exclude(
            settlement__in=["courier_cash", "online"]
        ).delete()

        assert pay_way_change.why_not_changed(order) == (
            pay_way_change.NOTHING_FITS
        )


class TestTheAnswer:
    def test_to_cash(self, client, staff):
        order = with_link(an_order(viva()))

        with FakeVivaApi(payment_orders={LINK: PENDING}):
            said = _press(client, order, cash())

        assert said == [
            (
                f"Order {order.pk} is now paid with “Pay On Delivery” and "
                "confirmed. The customer and your team get its emails."
            )
        ]
        assert row(order)["pay_way_key"] == "PAY_ON_DELIVERY"
        assert LogEntry.objects.filter(
            user=staff, object_id=str(order.pk)
        ).exists()

    def test_from_cash_to_a_transfer(self, client):
        order = an_order(cash())

        assert _press(client, order, transfer()) == [
            (
                f"Order {order.pk} is now paid with “Bank Transfer”. Tell the "
                "customer: no email is sent about it."
            )
        ]

    def test_to_an_online_payment(self, client):
        order = an_order(cash())

        with FakeVivaApi():
            said = _press(client, order, viva())

        order.refresh_from_db()
        assert said == [
            (
                f"Order {order.pk} is now paid with “Viva Wallet”. Tell the "
                "customer to pay it from the order's page until "
                f"{format_dt(order.payment_hold_expires_at)}."
            )
        ]

    def test_a_refusal_changes_nothing_and_says_why(self, client):
        order = with_link(an_order(viva()))
        before = row(order)

        with FakeVivaApi(
            payment_orders={LINK: PENDING}, by_order_code={LINK: (503, "down")}
        ):
            said = _press(client, order, cash())

        assert said == [str(pay_way_change.NO_ANSWER)]
        assert row(order) == before

    def test_an_order_paid_since_the_dialog_was_opened(self, client):
        order = an_order(viva(), payment_status="COMPLETED")

        assert _press(client, order, cash()) == [str(pay_way_change.PAID)]

    def test_a_choice_that_does_not_fit_any_more(self, client):
        order = an_order(viva(), courier="acs")
        locker = pay_way_change.PayWay.objects.filter(
            settlement="carrier_terminal"
        ).first()

        answer = client.post(
            _button(order),
            {"_form_submitted": "on", "pay_way": str(locker and locker.pk)},
        )

        assert answer.context["form"].errors["pay_way"] == [
            str(pay_way_change.NOT_OFFERED)
        ]


@pytest.mark.django_db(transaction=True)
def test_the_provider_is_asked_with_nothing_locked(client):
    """A call can take seconds: it never holds a row or a transaction."""
    order = with_link(an_order(viva()))
    new = cash()
    inside: list[bool] = []

    class Viva(FakeVivaApi):
        def _send(self, *args, **kwargs):
            inside.append(connection.in_atomic_block)
            return super()._send(*args, **kwargs)

    with Viva(payment_orders={LINK: PENDING}):
        _press(client, order, new)

    assert inside
    assert set(inside) == {False}
    assert row(order)["pay_way_id"] == new.pk
