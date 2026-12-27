"""An order whose parcel was replaced goes by the number it follows (#1479).

Voucher A came back to the store after staff had sent parcel B in its place,
and the order became RETURNED and its cash on delivery payment CANCELED while B
was still on its way. Each test names the rows it holds of the table in
``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO
from itertools import count
from unittest.mock import MagicMock

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext
from djmoney.money import Money

from core.utils.i18n import store_language
from notification.models.notification import Notification
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.refunds.service import RefundService
from order.signals import order_paid, order_parcel_returned
from shipping.enum import ParcelOutcome
from shipping.models import ShippingProvider
from shipping.parcel_reports import (
    CASH_AFTER_CLOSE,
    CASH_OF_REPLACED_PARCEL,
    NOTE_KEY,
    REPLACED_PARCEL_NOTES,
)
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.factories import AcsPickupListFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.cod import AcsCod
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_acs.services.tracking import AcsTracking
from shipping_boxnow.models import BoxNowShipment
from shipping_boxnow.services.tracking import BoxNowTracking
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.orders import carrier_terminal_pay_way, courier_cash_pay_way
from tests.utils.voucher_states import add_shipment, order_with_voucher
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

PROCESSING, SHIPPED, DELIVERED, COMPLETED, RETURNED = (
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
    OrderStatus.COMPLETED,
    OrderStatus.RETURNED,
)
PENDING, PAID, UNPAID = (
    PaymentStatus.PENDING,
    PaymentStatus.COMPLETED,
    PaymentStatus.CANCELED,
)
CARRIERS = ["acs", "boxnow"]
AMOUNT = Money(20, "EUR")
B = ("EL-B", "ELTA")


class Parcel:
    """The parcel of an order's shipment, and what its courier says of it."""

    def __init__(self, code: str, order: Order, monkeypatch) -> None:
        self.code, self.order, self.monkeypatch = code, order, monkeypatch
        self.clock = count(1)
        self.number = {
            "acs": lambda: self.row.voucher_no,
            "boxnow": lambda: self.row.parcel_id,
        }[code]()

    @property
    def row(self):
        model = {"acs": AcsShipment, "boxnow": BoxNowShipment}[self.code]
        return model.objects.get(order=self.order)

    def reports(self, what: str) -> None:
        {"acs": self._polled, "boxnow": self._webhook}[self.code](what)

    def _polled(self, what: str) -> None:
        client = MagicMock()
        client.return_value.tracking_summary.return_value = {
            "on_its_way": {"shipment_status": 2},
            "arriving": {"shipment_status": 4},
            "delivered": {"shipment_status": 5, "delivery_flag": 1},
            "coming_back": {"returned_flag": 1, "delivery_flag": 0},
            "back": {"returned_flag": 1, "delivery_flag": 1},
        }[what]
        client.return_value.tracking_details.return_value = []
        self.monkeypatch.setattr("shipping_acs.client.AcsClient", client)
        AcsTracking.poll_shipment_tracking(self.row)

    def _webhook(self, what: str) -> None:
        event = {
            "on_its_way": "accepted-to-locker",
            "arriving": "final-destination",
            "coming_back": "expired",
            "back": "returned",
        }.get(what, what)
        moment = timezone.now() + timedelta(seconds=next(self.clock))
        BoxNowTracking.apply_webhook_event(
            {
                "id": str(uuid.uuid4()),
                "data": {
                    "parcelId": self.number,
                    "parcelState": event,
                    "event": event,
                    "time": moment.isoformat(),
                },
            }
        )

    def pays_out(self) -> None:
        """The courier's proof of the cash: ACS's payout statement, the
        delivery itself at a BOX NOW locker."""
        if self.code == "boxnow":
            self.reports("delivered")
            return
        client = MagicMock()
        client.return_value.cod_beneficiary_info.return_value = [
            {
                "POD": self.number,
                "Parcel_COD_Amount": str(AMOUNT.amount),
                "COD_Payment_Date": "2026-12-27T00:00:00",
            }
        ]
        self.monkeypatch.setattr("shipping_acs.client.AcsClient", client)
        AcsCod.reconcile_cod_payouts(silent_for_customer=True)


@pytest.fixture
def parcel_of(monkeypatch):
    """An order with a live voucher of a courier, past canceling, that follows
    *follows* (its number and courier; ``None``: its own)."""

    def make(
        code: str,
        status: str,
        *,
        cash: bool = True,
        follows: tuple[str, str] | None = B,
        payment: str | None = None,
    ) -> Parcel:
        order = order_with_voucher(
            code,
            "live",
            status=status,
            payment_status=payment or (PENDING if cash else PAID),
            shipping_price=AMOUNT,
        )
        if cash:
            order.pay_way = {
                "acs": courier_cash_pay_way,
                "boxnow": carrier_terminal_pay_way,
            }[code]()
            order.save(update_fields=["pay_way"])
        shipment = getattr(order, f"{code}_shipment")
        if code == "acs":
            shipment.pickup_list = AcsPickupListFactory()
            shipment.cod_amount = AMOUNT if cash else Money(0, "EUR")
        else:
            shipment.payment_mode = "cod" if cash else "prepaid"
            shipment.amount_to_be_collected = (
                AMOUNT if cash else Money(0, "EUR")
            )
        shipment.save()
        parcel = Parcel(code, order, monkeypatch)
        number, courier = follows or (parcel.number, code)
        Order.objects.filter(pk=order.pk).update(
            tracking_number=number, shipping_carrier=courier
        )
        mail.outbox.clear()
        Notification.objects.all().delete()
        return parcel

    return make


def _stands(parcel: Parcel) -> tuple[str, str]:
    return Order.objects.values_list("status", "payment_status").get(
        pk=parcel.order.pk
    )


def _notes(parcel: Parcel) -> list[str]:
    return list(
        OrderHistory.objects.filter(
            order=parcel.order, new_value__has_key=NOTE_KEY
        )
        .order_by("pk")
        .values_list("new_value__note", flat=True)
    )


def _said(parcel: Parcel, *notes) -> list[str]:
    with translation.override(store_language()):
        return [
            gettext(str(note)).format(
                carrier=ShippingProvider.objects.get(code=parcel.code).name,
                number=parcel.number,
                followed=B[0],
                amount=AMOUNT,
            )
            for note in notes
        ]


def _collections(parcel: Parcel) -> list[tuple[str, Money]]:
    rows = PaymentTransaction.objects.filter(
        order=parcel.order, kind=PaymentTransactionKind.COD_COLLECTION
    ).order_by("pk")
    return [(row.provider_reference, row.amount) for row in rows]


def _customer_heard_nothing() -> bool:
    return not mail.outbox and not Notification.objects.exists()


GONE = [
    (carrier, what, outcome)
    for carrier, what, outcome in (
        ("acs", "coming_back", ParcelOutcome.NOT_BACK),
        ("acs", "back", ParcelOutcome.RETURNED),
        ("boxnow", "coming_back", ParcelOutcome.NOT_BACK),
        ("boxnow", "accepted-for-return", ParcelOutcome.NOT_BACK),
        ("boxnow", "missing", ParcelOutcome.NOT_BACK),
        ("boxnow", "lost", ParcelOutcome.NOT_BACK),
        ("boxnow", "back", ParcelOutcome.RETURNED),
    )
]


class TestWhileTheOrderFollowsAnother:
    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    @pytest.mark.parametrize("what", ["on_its_way", "arriving"])
    def test_row_1_on_its_way(self, parcel_of, carrier, status, what):
        parcel = parcel_of(carrier, status)

        parcel.reports(what)

        assert _stands(parcel) == (status, PENDING)
        assert _notes(parcel) == []
        assert _customer_heard_nothing()

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [SHIPPED, DELIVERED, COMPLETED])
    def test_row_2_delivered_and_paid_online(self, parcel_of, carrier, status):
        parcel = parcel_of(carrier, status, cash=False)

        parcel.reports("delivered")

        assert _stands(parcel) == (status, PAID)
        assert _notes(parcel) == _said(
            parcel, REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED]
        )
        assert _collections(parcel) == []
        assert _customer_heard_nothing()

    @pytest.mark.parametrize(
        ("status", "paid"), [(SHIPPED, SHIPPED), (DELIVERED, COMPLETED)]
    )
    def test_rows_3_6_and_7_acs_delivered_then_paid_out(
        self, parcel_of, status, paid
    ):
        parcel = parcel_of("acs", status)

        parcel.reports("delivered")

        delivered = REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED]
        assert _stands(parcel) == (status, PENDING)
        assert _notes(parcel) == _said(parcel, delivered)

        parcel.pays_out()

        assert _stands(parcel) == (paid, PAID)
        assert _notes(parcel) == _said(
            parcel, delivered, CASH_OF_REPLACED_PARCEL
        )
        assert _collections(parcel) == [(parcel.number, AMOUNT)]
        assert _customer_heard_nothing()

    @pytest.mark.parametrize(
        ("status", "paid"), [(SHIPPED, SHIPPED), (DELIVERED, COMPLETED)]
    )
    def test_rows_4_and_5_boxnow_delivered_for_cash(
        self, parcel_of, status, paid
    ):
        parcel = parcel_of("boxnow", status)

        parcel.reports("delivered")

        assert _stands(parcel) == (paid, PAID)
        assert _notes(parcel) == _said(
            parcel,
            REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED],
            CASH_OF_REPLACED_PARCEL,
        )
        assert _collections(parcel) == [(parcel.number, AMOUNT)]
        assert _customer_heard_nothing()

    @pytest.mark.parametrize(("carrier", "what", "outcome"), GONE)
    @pytest.mark.parametrize("cash", [True, False])
    @pytest.mark.parametrize("status", [SHIPPED, DELIVERED, COMPLETED])
    def test_rows_8_and_9_not_delivered(
        self, parcel_of, carrier, what, outcome, cash, status
    ):
        parcel = parcel_of(carrier, status, cash=cash)
        before = _stands(parcel)

        parcel.reports(what)

        assert _stands(parcel) == before
        assert _notes(parcel) == _said(parcel, REPLACED_PARCEL_NOTES[outcome])
        assert _customer_heard_nothing()

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_rows_8_then_9_each_thing_is_said_once(self, parcel_of, carrier):
        parcel = parcel_of(carrier, SHIPPED)

        for what in ("coming_back", "back", "back"):
            parcel.reports(what)
        if carrier == "boxnow":
            parcel.reports("accepted-for-return")

        assert _notes(parcel) == _said(
            parcel,
            REPLACED_PARCEL_NOTES[ParcelOutcome.NOT_BACK],
            REPLACED_PARCEL_NOTES[ParcelOutcome.RETURNED],
        )

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_9_its_return_receipt_is_still_asked_for(
        self, parcel_of, carrier
    ):
        parcel = parcel_of(carrier, SHIPPED)
        asked: list[int] = []

        def listener(sender, order, **kwargs):
            asked.append(order.pk)

        order_parcel_returned.connect(listener)
        try:
            parcel.reports("back")
        finally:
            order_parcel_returned.disconnect(listener)

        assert asked == [parcel.order.pk]

    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_10_canceled(self, parcel_of, carrier, status):
        parcel = parcel_of(carrier, status)

        if carrier == "acs":
            # Retired by staff: only the replay applies it.
            AcsShipment.objects.filter(order=parcel.order).update(
                shipment_state=AcsShipmentState.CANCELED
            )
            AcsOrderStatus._apply_order_status_transition(parcel.row)
        else:
            parcel.reports("canceled")

        assert _stands(parcel) == (status, PENDING)
        assert _notes(parcel) == []


class TestTheCashOfTheFirstParcel:
    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_11_pays_the_order_it_waited_for(self, parcel_of, carrier):
        parcel = parcel_of(carrier, DELIVERED, follows=None)
        paid: list[int] = []

        def listener(sender, order, **kwargs):
            paid.append(order.pk)

        order_paid.connect(listener)
        try:
            parcel.pays_out()
        finally:
            order_paid.disconnect(listener)

        assert _stands(parcel) == (COMPLETED, PAID)
        assert _collections(parcel) == [(parcel.number, AMOUNT)]
        assert _notes(parcel) == []
        assert paid == [parcel.order.pk]

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [RETURNED, OrderStatus.CANCELED])
    @pytest.mark.parametrize("follows", [B, None])
    def test_row_12_after_the_order_closed(
        self, parcel_of, carrier, status, follows
    ):
        parcel = parcel_of(carrier, status, follows=follows, payment=UNPAID)
        paid: list[int] = []

        def listener(sender, order, **kwargs):
            paid.append(order.pk)

        order_paid.connect(listener)
        try:
            parcel.pays_out()
        finally:
            order_paid.disconnect(listener)

        assert _stands(parcel) == (status, UNPAID)
        assert _collections(parcel) == [(parcel.number, AMOUNT)]
        assert _said(parcel, CASH_AFTER_CLOSE)[0] in _notes(parcel)
        assert paid == []

        RefundService.refund_order(
            Order.objects.get(pk=parcel.order.pk), repayment_reference="TRX-1"
        )

        assert _stands(parcel) == (status, PaymentStatus.REFUNDED)

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_13_after_another_parcels_cash(self, parcel_of, carrier):
        parcel = parcel_of(carrier, DELIVERED)
        PaymentTransaction.objects.create(
            order=parcel.order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            amount=AMOUNT,
            provider="other_cod",
            provider_reference="OTHER",
        )
        Order.objects.filter(pk=parcel.order.pk).update(payment_status=PAID)

        parcel.pays_out()

        assert _collections(parcel) == [
            ("OTHER", AMOUNT),
            (parcel.number, AMOUNT),
        ]
        order = Order.objects.get(pk=parcel.order.pk)
        assert order.overcharged_at is not None
        assert _stands(parcel) == (DELIVERED, PAID)

    def test_row_14_the_same_payout_again(self, parcel_of):
        parcel = parcel_of("acs", SHIPPED)
        parcel.pays_out()
        before = (_stands(parcel), _notes(parcel), _collections(parcel))

        parcel.pays_out()

        assert (
            _stands(parcel),
            _notes(parcel),
            _collections(parcel),
        ) == before

    @pytest.mark.parametrize(
        ("status", "payment", "first"),
        [
            (SHIPPED, PENDING, CashSettlement.PAID),
            (RETURNED, UNPAID, CashSettlement.AFTER_CLOSE),
        ],
    )
    def test_row_14_a_booked_collection_is_known(
        self, parcel_of, status, payment, first
    ):
        parcel = parcel_of("acs", status, payment=payment)

        answers = [
            OfflineSettlementService.settle_cod_payment(
                parcel.order,
                amount=AMOUNT,
                provider="acs_cod",
                reference=parcel.number,
            )
            for _ in range(2)
        ]

        assert answers == [first, CashSettlement.KNOWN]
        assert _collections(parcel) == [(parcel.number, AMOUNT)]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_14_an_order_paid_before_the_ledger(self, parcel_of, carrier):
        """Its payment is on no ledger: this may be the money that paid it."""
        parcel = parcel_of(carrier, COMPLETED, follows=None, payment=PAID)

        parcel.pays_out()

        assert _stands(parcel) == (COMPLETED, PAID)
        assert _collections(parcel) == []


class TestWhileTheOrderFollowsIt:
    @staticmethod
    def _follow(parcel: Parcel, number: str) -> None:
        """*number*: its own, a child of its voucher, none, or a canceled
        one's."""
        shown = parcel.number if number == "own" else ""
        if number == "child":
            shown = "9900000002"
            AcsShipment.objects.filter(order=parcel.order).update(
                metadata={"multipart_vouchers": ["9900000001", shown]}
            )
        if number == "canceled":
            shown = "9900000003"
            key, value = {
                "acs": ("previous_vouchers", [shown]),
                "boxnow": ("previous_parcels", [{"parcel_id": shown}]),
            }[parcel.code]
            type(parcel.row).objects.filter(order=parcel.order).update(
                metadata={key: value}
            )
        Order.objects.filter(pk=parcel.order.pk).update(
            tracking_number=shown, shipping_carrier=parcel.code
        )

    NUMBERS = [
        *((carrier, "own") for carrier in CARRIERS),
        *((carrier, "none") for carrier in CARRIERS),
        *((carrier, "canceled") for carrier in CARRIERS),
        ("acs", "child"),
    ]

    @pytest.mark.parametrize(("carrier", "number"), NUMBERS)
    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    def test_row_15_delivered(self, parcel_of, carrier, number, status):
        parcel = parcel_of(carrier, status, cash=False)
        self._follow(parcel, number)

        parcel.reports("delivered")

        assert _stands(parcel) == (COMPLETED, PAID)
        assert _notes(parcel) == []

    @pytest.mark.parametrize(("carrier", "number"), NUMBERS)
    @pytest.mark.parametrize("what", ["coming_back", "back"])
    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    def test_row_16_not_delivered(
        self, parcel_of, carrier, number, what, status
    ):
        parcel = parcel_of(carrier, status)
        self._follow(parcel, number)

        parcel.reports(what)

        assert _stands(parcel) == (RETURNED, UNPAID)
        assert _notes(parcel) == []

    @pytest.mark.parametrize(("carrier", "number"), NUMBERS)
    def test_row_17_on_its_way(self, parcel_of, carrier, number):
        parcel = parcel_of(carrier, PROCESSING)
        self._follow(parcel, number)

        parcel.reports("on_its_way")

        assert _stands(parcel) == (SHIPPED, PENDING)


class TestTheNewParcelsOwnReports:
    @pytest.mark.parametrize(
        ("first", "second"), [("acs", "boxnow"), ("boxnow", "acs")]
    )
    @pytest.mark.parametrize(
        ("what", "status"),
        [("delivered", DELIVERED), ("coming_back", RETURNED)],
    )
    def test_row_18_move_the_order_whatever_the_first_did(
        self, parcel_of, monkeypatch, first, second, what, status
    ):
        a = parcel_of(first, SHIPPED)
        add_shipment(a.order, second, "live")
        b = Parcel(second, a.order, monkeypatch)
        Order.objects.filter(pk=a.order.pk).update(
            tracking_number=b.number, shipping_carrier=second
        )
        a.reports("back")
        assert _stands(a) == (SHIPPED, PENDING)

        b.reports(what)

        assert _stands(b)[0] == status

    def test_row_19_nothing_moves_a_number_written_by_hand(self, parcel_of):
        """Only staff do, and nothing A reports afterwards undoes it."""
        parcel = parcel_of("acs", DELIVERED)

        parcel.reports("back")

        assert _stands(parcel) == (DELIVERED, PENDING)


def test_the_replay_leaves_the_order_to_the_parcel_it_follows(parcel_of):
    parcel = parcel_of("acs", SHIPPED)
    followed = parcel_of("acs", SHIPPED, follows=None)
    AcsShipment.objects.update(shipment_state=AcsShipmentState.LOST)
    said = StringIO()

    call_command(
        "reconcile_acs_order_status", "--apply", "--all-tenants", stdout=said
    )

    assert _stands(parcel) == (SHIPPED, PENDING)
    assert _stands(followed) == (RETURNED, UNPAID)
    assert (
        f"order {parcel.order.pk}: SHIPPED, left alone: it follows {B[0]}, "
        f"not shipment {parcel.number} (lost)."
    ) in said.getvalue()


@pytest.mark.parametrize("carrier", CARRIERS)
def test_staff_find_the_order_by_its_replaced_voucher(parcel_of, carrier):
    parcel = parcel_of(carrier, SHIPPED)
    parcel_of(carrier, SHIPPED)
    staff = Client()
    staff.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )

    page = staff.get(
        reverse("admin:order_order_changelist"), {"q": parcel.number}
    )

    assert list(page.context["cl"].queryset) == [parcel.order]


def test_every_way_a_parcel_ends_is_in_the_table():
    """Said on the order, or staff's own doing (row 10)."""
    assert set(ParcelOutcome) == {
        *REPLACED_PARCEL_NOTES,
        ParcelOutcome.NEVER_LEFT,
        ParcelOutcome.UNCLEAR,
    }
