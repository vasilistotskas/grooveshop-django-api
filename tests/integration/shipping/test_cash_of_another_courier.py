"""Cash on delivery that a courier company we do not talk to collected (#1489).

Staff sent the parcel by a number they wrote by hand, pressed "Delivered", and
got the money from that company: "Confirm payment received" records it, and
only where no courier of ours reports the same cash. The cases are the table in
``docs/order/other-couriers-cash.md``; each test names its rows.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from html import unescape
from unittest.mock import MagicMock

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from djmoney.money import Money

from admin.dashboard.store import queries
from agent.models import AgentOrderEvent
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from notification.models.notification import Notification
from order.enum.attribution import OrderSourceType
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.attribution import OrderAttribution
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.cash_not_received import orders_without_their_cash
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.payment_ledger import PaymentLedger
from order.refunds.service import RefundService
from order.signals import order_completed
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from shipping.interfaces import registered_providers
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_boxnow.models import BoxNowShipment
from tests.integration.shipping.support import (
    AMOUNT,
    CARRIERS,
    COMPLETED,
    DELIVERED,
    PAID,
    PENDING,
    PROCESSING,
    RETURNED,
    SHIPPED,
    UNPAID,
    B,
    customer_heard_nothing,
)
from tests.utils.concurrency import race
from tests.utils.orders import carrier_terminal_pay_way, courier_cash_pay_way
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

COURIER_REPORTS = "The courier of this order's parcel reports the cash itself"
NOT_DELIVERED = "confirmed once the order is delivered"
NOT_WAITING = "not waiting for a payment"
RECORDED = "already recorded. If a second courier company collected cash"
GIVEN_BACK = "went back to the customer, so nothing is due for it"
ON_DELIVERY = [courier_cash_pay_way, carrier_terminal_pay_way]


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def _order(
    status=DELIVERED,
    payment=PENDING,
    *,
    follows=B,
    pay_way=courier_cash_pay_way,
    **fields,
) -> Order:
    """An order of 20 euros that no courier of ours has a parcel of."""
    number, courier = follows
    order = OrderFactory(
        **{
            "status": status,
            "payment_status": payment,
            "pay_way": pay_way(),
            "num_order_items": 0,
            "shipping_provider": None,
            "shipping_price": AMOUNT,
            "payment_method_fee": Money(0, "EUR"),
            "amount_due": AMOUNT,
            "payment_method": "",
            "payment_id": "",
            "tracking_number": number,
            "shipping_carrier": courier,
            "metadata": {},
            **fields,
        }
    )
    mail.outbox.clear()
    Notification.objects.all().delete()
    return order


def _of(parcel) -> Order:
    Order.objects.filter(pk=parcel.order.pk).update(amount_due=AMOUNT)
    return Order.objects.get(pk=parcel.order.pk)


def _confirm(order: Order, **said) -> None:
    OfflineSettlementService.confirm_offline_payment(
        order,
        **{
            "amount": AMOUNT,
            "reference": "PAYOUT-7",
            "courier": "ELTA",
            "confirmed_by": "staff@example.com",
            "note": "By IBAN",
            **said,
        },
    )


def _standing(order: Order) -> tuple[str, str]:
    return Order.objects.values_list("status", "payment_status").get(
        pk=order.pk
    )


def _rows(order: Order) -> list[tuple[str, str, str, Money]]:
    return [
        (row.kind, row.provider, row.provider_reference, row.amount)
        for row in PaymentTransaction.objects.filter(order=order).order_by("pk")
    ]


def _collected(order: Order, number: str = B[0]) -> tuple[str, str, str, Money]:
    """The ledger row of cash staff recorded on *order*, whose parcel had
    *number*."""
    return (
        PaymentTransactionKind.COD_COLLECTION,
        "other_courier",
        f"order-{order.pk}/{number}" if number else f"order-{order.pk}",
        AMOUNT,
    )


def _points_of(order: Order) -> list[tuple[str, int]]:
    return list(
        PointsTransaction.objects.filter(user=order.user)
        .order_by("pk")
        .values_list("transaction_type", "points")
    )


@pytest.fixture
def completed_orders():
    """The orders announced as completed."""
    announced = MagicMock()
    order_completed.connect(announced, weak=False)
    yield lambda: [call.kwargs["order"] for call in announced.call_args_list]
    order_completed.disconnect(announced)


def _dialog_url(order: Order) -> str:
    return reverse("admin:order_order_confirm_offline_payment", args=[order.pk])


def _is_offered(client, order: Order) -> bool:
    page = client.get(reverse("admin:order_order_change", args=[order.pk]))
    paths = [each.get("path") for each in page.context["actions_detail"]]
    return _dialog_url(order) in paths


class TestItIsRecorded:
    @pytest.mark.parametrize("status", [DELIVERED, COMPLETED])
    def test_row_1b_an_order_whose_card_was_declined(
        self, paid_orders, staff_client, status
    ):
        order = _order(status, PaymentStatus.FAILED)
        Order.objects.filter(pk=order.pk).update(
            status_updated_at=timezone.now() - timedelta(days=60)
        )
        assert list(orders_without_their_cash()) == [order]

        assert _is_offered(staff_client, order)
        _confirm(order)

        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order)]
        assert paid_orders() == [order]
        assert list(orders_without_their_cash()) == []

    @pytest.mark.parametrize("pay_way", ON_DELIVERY)
    @pytest.mark.parametrize("follows", [B, ("", "")])
    def test_rows_1_and_2(self, paid_orders, pay_way, follows):
        """Under the order, and its parcel's number when it has one."""
        order = _order(pay_way=pay_way, follows=follows)

        _confirm(order)

        assert (order.status, order.payment_status, order.payment_method) == (
            COMPLETED,
            PAID,
            "other_courier",
        )
        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order, follows[0])]
        assert paid_orders() == [order]
        assert customer_heard_nothing()

    def test_row_1a_an_order_completed_before_the_cash_came(
        self, paid_orders, completed_orders, staff_client
    ):
        """What completing it did is not done again; what waits for the
        payment happens once."""
        with override_settings(AGENT_GATEWAY_INTERNAL_URL="http://gateway"):
            switch_store_settings(LOYALTY_ENABLED=True)
            buyer = UserAccountFactory()
            order = _order(user=buyer)
            OrderItemFactory(
                order=order,
                product=ProductFactory(price=Money(50, "EUR")),
                quantity=1,
                price=Money(0, "EUR"),
                is_refunded=False,
            )
            OrderAttribution.objects.create(
                order=order, source_type=OrderSourceType.AGENT, source="ucp"
            )
            OrderLifecycleService.update_order_status(
                Order.objects.get(pk=order.pk), COMPLETED
            )
            order = Order.objects.get(pk=order.pk)
            earned = _points_of(order)
            [(kind, points)] = earned
            assert kind == TransactionType.EARN
            assert points > 0
            assert (completed_orders(), paid_orders()) == ([order], [])
            updates = AgentOrderEvent.objects.filter(order=order).count()
            mail.outbox.clear()
            Notification.objects.all().delete()

            assert _is_offered(staff_client, order)
            _confirm(order)

        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order)]
        assert _points_of(order) == earned
        assert (completed_orders(), paid_orders()) == ([order], [order])
        assert (
            AgentOrderEvent.objects.filter(order=order).count() == updates + 1
        )
        assert customer_heard_nothing()

    @pytest.mark.parametrize(
        ("status", "completes"), [(DELIVERED, True), (COMPLETED, False)]
    )
    def test_the_dialog_says_what_it_does(
        self, staff_client, status, completes
    ):
        page = staff_client.get(_dialog_url(_order(status)))

        [effect] = page.context["effects"]
        assert ("completes it" in effect) is completes
        assert effect.endswith("gets no message about the payment.")

    def test_who_said_so_is_kept(self):
        order = _order()

        _confirm(order)

        [row] = order.payment_transactions.all()
        assert row.description == (
            "Confirmed by staff@example.com: ELTA, payout PAYOUT-7. By IBAN"
        )
        entry = OrderHistory.objects.get(order=order, change_type="PAYMENT")
        assert (entry.previous_value, entry.new_value) == (
            {"payment_status": "PENDING"},
            {
                "payment_status": "COMPLETED",
                "provider": "other_courier",
                "reference": "PAYOUT-7",
                "amount": "20",
                "confirmed_by": "staff@example.com",
                "note": "By IBAN",
                "courier": "ELTA",
                "parcel": "EL-B",
            },
        )

    def test_it_can_be_refunded_like_any_cash(self):
        order = _order()
        _confirm(order)

        result = RefundService.refund_order(
            order, amount=Money(5, "EUR"), repayment_reference="IBAN-1"
        )

        assert (result.complete, result.refunded) == (True, Money(5, "EUR"))
        assert PaymentLedger.refundable(order) == Decimal(15)

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_3_the_number_of_a_canceled_voucher(self, parcel_of, carrier):
        parcel = parcel_of(carrier, DELIVERED, follows=None)
        model, state = {
            "acs": (AcsShipment, "shipment_state"),
            "boxnow": (BoxNowShipment, "parcel_state"),
        }[carrier]
        model.objects.filter(pk=parcel.row.pk).update(**{state: "canceled"})
        order = _of(parcel)

        _confirm(order)

        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order, "")]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_7_our_parcel_that_collects_nothing(self, parcel_of, carrier):
        parcel = parcel_of(carrier, DELIVERED, follows=None)
        if carrier == "acs":
            AcsShipment.objects.update(cod_amount=Money(0, "EUR"))
        else:
            BoxNowShipment.objects.update(payment_mode="prepaid")
        order = _of(parcel)

        _confirm(order)

        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order, parcel.number)]

    def test_row_14_one_payout_covers_many_orders(self):
        first, second = _order(), _order(follows=("EL-C", "ELTA"))

        _confirm(first)
        _confirm(second)

        assert _rows(first) == [_collected(first)]
        assert _rows(second) == [_collected(second, "EL-C")]


class TestAParcelOfOurs:
    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("numbered", [True, False])
    def test_row_4_its_courier_reports_the_cash(
        self, parcel_of, staff_client, carrier, numbered
    ):
        parcel = parcel_of(
            carrier, DELIVERED, follows=None if numbered else ("", "")
        )
        order = _of(parcel)

        assert not _is_offered(staff_client, order)
        with pytest.raises(PaymentError, match=COURIER_REPORTS):
            _confirm(order)

        assert _standing(order) == (DELIVERED, PENDING)
        assert _rows(order) == []

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_rows_5_and_17_a_replaced_one_may_still_report(
        self, parcel_of, staff_client, carrier
    ):
        parcel = parcel_of(carrier, DELIVERED)
        order = _of(parcel)

        dialog = staff_client.get(_dialog_url(order))
        name = {"acs": "ACS", "boxnow": "BOX NOW"}[carrier]
        [warning] = dialog.context["warnings"]
        assert name.lower() in warning.lower()
        assert f"also has parcel {parcel.number} of this order" in warning
        _confirm(order)
        assert _standing(order) == (COMPLETED, PAID)

        parcel.pays_out()

        assert _rows(order) == [
            _collected(order),
            (
                PaymentTransactionKind.COD_COLLECTION,
                f"{carrier}_cod",
                parcel.number,
                AMOUNT,
            ),
        ]
        assert list(Order.objects.overcharged()) == [order]

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("what", ["coming_back", "back"])
    def test_row_6_one_that_came_back_is_not_named(
        self, parcel_of, staff_client, carrier, what
    ):
        parcel = parcel_of(carrier, DELIVERED)
        parcel.reports(what)
        order = _of(parcel)

        dialog = staff_client.get(_dialog_url(order))

        assert dialog.context["warnings"] == []


class TestItIsRefused:
    @pytest.mark.parametrize(
        ("status", "payment", "why"),
        [
            (OrderStatus.PENDING, PENDING, NOT_DELIVERED),
            (PROCESSING, PENDING, NOT_DELIVERED),
            (SHIPPED, PENDING, NOT_DELIVERED),
            (DELIVERED, PAID, RECORDED),
            (COMPLETED, PAID, RECORDED),
            (DELIVERED, PaymentStatus.REFUNDED, GIVEN_BACK),
            (COMPLETED, PaymentStatus.REFUNDED, GIVEN_BACK),
            (RETURNED, UNPAID, NOT_WAITING),
            (OrderStatus.CANCELED, UNPAID, NOT_WAITING),
        ],
    )
    def test_rows_8_to_10(self, staff_client, status, payment, why):
        order = _order(status, payment)

        assert not _is_offered(staff_client, order)
        with pytest.raises(PaymentError, match=why):
            _confirm(order)

        assert _standing(order) == (status, payment)
        assert _rows(order) == []

    @pytest.mark.parametrize(
        ("said", "why"),
        [
            ({"amount": Money("19.99", "EUR")}, "confirm exactly that amount"),
            ({"amount": Money("20.01", "EUR")}, "confirm exactly that amount"),
            ({"reference": "  "}, "reference of the courier company's payout"),
            ({"courier": "  "}, "Give the courier company"),
        ],
    )
    def test_rows_11_and_12(self, said, why):
        order = _order()

        with pytest.raises(PaymentError, match=why):
            _confirm(order, **said)

        assert _standing(order) == (DELIVERED, PENDING)
        assert _rows(order) == []

    def test_twice(self):
        order = _order()
        _confirm(order)

        with pytest.raises(PaymentError, match=RECORDED):
            _confirm(order, reference="PAYOUT-8")

        assert _rows(order) == [_collected(order)]

    @pytest.mark.django_db(transaction=True)
    def test_two_at_once(self):
        order = _order()

        done, failures = race(
            lambda: _confirm(Order.objects.get(pk=order.pk), reference="P-9")
        )

        assert done == [None]
        assert [type(each) for each in failures] == [PaymentError]
        assert _standing(order) == (COMPLETED, PAID)
        assert _rows(order) == [_collected(order)]

    def test_the_provider_is_no_carriers_code(self):
        assert "other_courier" not in {
            code
            for carrier in registered_providers()
            for code in (carrier.code, f"{carrier.code}_cod")
        }


class TestAnotherOrdersCashUnderTheSameNumber:
    """Row 13: nothing is refused for it, and staff read of it first."""

    @staticmethod
    def _warnings(client, order: Order) -> list[str]:
        return [
            str(each)
            for each in client.get(_dialog_url(order)).context["warnings"]
        ]

    @staticmethod
    def _named(*others: tuple[Order, str]) -> list[str]:
        return [
            (
                f"Cash for parcel EL-B of {company} is already recorded on "
                f"order {each.pk}. If that was another parcel, or both orders "
                "went in one, go on. If not, one of the tracking numbers is "
                "wrong: check that this order's cash came too."
            )
            for each, company in others
        ]

    @pytest.mark.parametrize("payout", ["PAYOUT-7", "PAYOUT-8"])
    def test_orders_that_went_in_one_parcel(self, staff_client, payout):
        first, second, third = (_order() for _ in range(3))
        assert self._warnings(staff_client, first) == []
        _confirm(first)

        assert self._warnings(staff_client, second) == self._named(
            (first, "ELTA")
        )
        _confirm(second, reference=payout, courier="Elta")
        assert self._warnings(staff_client, third) == self._named(
            (first, "ELTA"), (second, "Elta")
        )

        for order in (first, second):
            assert _standing(order) == (COMPLETED, PAID)
            assert _rows(order) == [_collected(order)]

    def test_two_companies_with_one_number(self, staff_client):
        first, second = _order(), _order(follows=(B[0], "Speedex"))
        _confirm(first)

        # Whatever company staff write in the field, they have read of it.
        assert self._warnings(staff_client, second) == self._named(
            (first, "ELTA")
        )
        _confirm(second, courier="Speedex")

        assert _standing(second) == (COMPLETED, PAID)
        assert _rows(second) == [_collected(second)]

    def test_a_number_corrected_afterwards(self, staff_client):
        """The first order had the second one's number when its cash was
        recorded, and has its own since."""
        wrong, right = _order(), _order()
        _confirm(wrong)
        Order.objects.filter(pk=wrong.pk).update(tracking_number="EL-A")

        assert self._warnings(staff_client, right) == self._named(
            (wrong, "ELTA")
        )
        _confirm(right)

        assert _rows(wrong) == [_collected(wrong)]
        assert _standing(right) == (COMPLETED, PAID)
        assert _rows(right) == [_collected(right)]

    def test_orders_with_no_number_have_no_parcel_in_common(self, staff_client):
        first, second = (_order(follows=("", "")) for _ in range(2))
        _confirm(first)

        assert self._warnings(staff_client, second) == []

    def test_the_longest_number_has_room(self):
        order = _order(follows=("9" * 255, "ELTA"))

        _confirm(order)

        assert _standing(order) == (COMPLETED, PAID)


class TestTheOrderChangedMeanwhile:
    """Our courier reported the first parcel's cash while staff had the page
    open, and the second company collected too."""

    def test_the_dialog_says_why_and_has_nothing_to_press(self, staff_client):
        order = _order(DELIVERED, PAID)

        page = staff_client.get(_dialog_url(order))

        assert page.status_code == 200
        assert RECORDED in str(page.context["why"])
        assert "give that amount back to them" in str(page.context["why"])
        assert "form" not in page.context

    def test_an_answer_changes_nothing_and_says_why(self, staff_client):
        order = _order(DELIVERED, PAID)

        answer = staff_client.post(
            _dialog_url(order),
            {
                "_form_submitted": "true",
                "amount": "20.00",
                "courier": "ELTA",
                "reference": "PAYOUT-7",
            },
        )

        assert answer.headers["HX-Redirect"] == reverse(
            "admin:order_order_change", args=[order.pk]
        )
        [said] = [str(m) for m in get_messages(answer.wsgi_request)]
        assert RECORDED in said
        assert _rows(order) == []


class TestTheDialog:
    def test_it_asks_for_the_company_and_its_payout(self, staff_client):
        order = _order()

        form = staff_client.get(_dialog_url(order)).context["form"]

        assert [
            (name, str(form[name].label), form[name].value())
            for name in form.fields
            if name != "_form_submitted"
        ] == [
            ("amount", "Amount received", Decimal(20)),
            ("courier", "Courier company", "ELTA"),
            ("reference", "Payout reference", None),
            ("note", "Note", None),
        ]

    def test_the_answer_records_it(self, staff_client):
        order = _order()

        answer = staff_client.post(
            _dialog_url(order),
            {
                "_form_submitted": "true",
                "amount": "20.00",
                "courier": "Speedex",
                "reference": "PAYOUT-7",
                "note": "",
            },
        )

        assert [str(m) for m in get_messages(answer.wsgi_request)] == [
            f"Order {order.pk} is marked paid."
        ]
        assert _standing(order) == (COMPLETED, PAID)
        entry = OrderHistory.objects.get(order=order, change_type="PAYMENT")
        assert entry.new_value["courier"] == "Speedex"

    @pytest.mark.parametrize("missing", ["courier", "reference"])
    def test_it_is_not_answered_without_them(self, staff_client, missing):
        order = _order()
        said = {"amount": "20.00", "courier": "ELTA", "reference": "P-1"}

        answer = staff_client.post(
            _dialog_url(order),
            {"_form_submitted": "true", **said, missing: ""},
        )

        assert list(answer.context["form"].errors) == [missing]
        assert _standing(order) == (DELIVERED, PENDING)


class TestTheListOfCashNotReceived:
    @staticmethod
    def _delivered(order: Order, days_ago: float) -> Order:
        Order.objects.filter(pk=order.pk).update(
            status_updated_at=timezone.now() - timedelta(days=days_ago)
        )
        return order

    @staticmethod
    def _listed(client) -> list[int]:
        page = client.get(
            reverse("admin:order_order_changelist"),
            {"cash_on_delivery": "not_received"},
        )
        return sorted(row.pk for row in page.context["cl"].result_list)

    def test_every_couriers_orders_are_on_it_once(
        self, settings, parcel_of, staff_client
    ):
        settings.ACS_COD_REMITTANCE_ALERT_DAYS = 6
        another = self._delivered(_order(), 7)
        lockers = self._delivered(_order(pay_way=carrier_terminal_pay_way), 7)
        # ACS's, whichever parcel the order follows, by ACS's own rule too.
        own, replaced = (
            _of(parcel_of("acs", status, follows=follows))
            for status, follows in ((DELIVERED, None), (SHIPPED, B))
        )
        AcsShipment.objects.update(
            shipment_state=AcsShipmentState.DELIVERED,
            delivery_date=timezone.now() - timedelta(days=7),
        )
        self._delivered(own, 7)
        # Not these: within the days, paid, not delivered yet, a transfer.
        self._delivered(_order(), 5)
        self._delivered(_order(DELIVERED, PAID), 7)
        self._delivered(_order(SHIPPED), 7)
        self._delivered(_order(pay_way=PayWayFactory.create_online_payment), 7)

        expected = sorted(each.pk for each in (another, lockers, own, replaced))

        assert (
            sorted(orders_without_their_cash().values_list("pk", flat=True))
            == expected
        )
        assert self._listed(staff_client) == expected
        assert queries.attention_counts.compute()["cash_not_received"] == 4

    @pytest.mark.parametrize("listed", [True, False])
    def test_the_list_says_what_to_do_for_each_courier(
        self, staff_client, listed
    ):
        page = staff_client.get(
            reverse("admin:order_order_changelist"),
            {"cash_on_delivery": "not_received"} if listed else {},
        )

        text = " ".join(unescape(page.content.decode()).split())
        for note in (
            "ACS: ask for the payout.",
            "BOX NOW: it has not reported the parcel as delivered",
            "Another company or your own driver: once you have the money",
        ):
            assert (note in text) is listed

    def test_completing_an_order_does_not_take_it_off(self):
        """The days count from the delivery, not from the last status."""
        order = _order(SHIPPED)
        for status in (DELIVERED, COMPLETED):
            OrderLifecycleService.update_order_status(order, status)
        assert list(orders_without_their_cash()) == []

        OrderHistory.objects.deliveries().filter(order=order).update(
            created_at=timezone.now() - timedelta(days=30)
        )

        assert list(orders_without_their_cash()) == [order]

    @pytest.mark.parametrize("status", [DELIVERED, COMPLETED])
    def test_it_leaves_once_the_cash_is_recorded(self, status):
        order = self._delivered(_order(status), 30)
        assert list(orders_without_their_cash()) == [order]

        _confirm(order)

        assert list(orders_without_their_cash()) == []
