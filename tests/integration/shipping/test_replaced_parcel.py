"""An order whose parcel was replaced goes by the number it follows (#1479).

Voucher A came back to the store after staff had sent parcel B in its place,
and the order became RETURNED and its cash on delivery payment CANCELED while B
was still on its way. Each test names the rows it holds of the table in
``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command
from django.db.models import F
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.refunds.service import RefundService
from order.signals import order_paid, order_parcel_returned
from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome
from shipping.followed_parcel import (
    followed_parcel_outcome,
    followed_parcel_outcome_q,
    follows_another_parcel_q,
    order_follows,
    own_parcel_replaced_q,
)
from shipping.parcel_reports import (
    CASH_AFTER_CLOSE,
    CASH_OF_REPLACED_PARCEL,
    REPLACED_PARCEL_NOTES,
)
from shipping_acs.carrier import AcsCarrier
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_boxnow.models import BoxNowShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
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
    Parcel,
    cash_collections,
    customer_heard_nothing,
    note_texts,
    notes_of,
    standing_of,
    to_refund,
)
from tests.utils.voucher_states import add_shipment
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

GONE = [
    (carrier, what, outcome)
    for carrier, what, outcome in (
        ("acs", "coming_back", ParcelOutcome.COMING_BACK),
        ("acs", "back", ParcelOutcome.RETURNED),
        ("boxnow", "coming_back", ParcelOutcome.COMING_BACK),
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

        assert standing_of(parcel) == (status, PENDING)
        assert notes_of(parcel) == []
        assert customer_heard_nothing()

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [SHIPPED, DELIVERED, COMPLETED])
    def test_row_2_delivered_and_paid_online(self, parcel_of, carrier, status):
        parcel = parcel_of(carrier, status, cash=False)

        parcel.reports("delivered")

        assert standing_of(parcel) == (status, PAID)
        assert notes_of(parcel) == note_texts(
            parcel, REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED]
        )
        assert cash_collections(parcel) == []
        assert customer_heard_nothing()

    @pytest.mark.parametrize(
        ("status", "paid"), [(SHIPPED, SHIPPED), (DELIVERED, COMPLETED)]
    )
    def test_rows_3_6_and_7_acs_delivered_then_paid_out(
        self, parcel_of, status, paid
    ):
        parcel = parcel_of("acs", status)

        parcel.reports("delivered")

        delivered = REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED]
        assert standing_of(parcel) == (status, PENDING)
        assert notes_of(parcel) == note_texts(parcel, delivered)

        parcel.pays_out()

        assert standing_of(parcel) == (paid, PAID)
        assert notes_of(parcel) == note_texts(
            parcel, delivered, CASH_OF_REPLACED_PARCEL
        )
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert customer_heard_nothing()

    @pytest.mark.parametrize(
        ("status", "paid"), [(SHIPPED, SHIPPED), (DELIVERED, COMPLETED)]
    )
    def test_rows_4_and_5_boxnow_delivered_for_cash(
        self, parcel_of, status, paid
    ):
        parcel = parcel_of("boxnow", status)

        parcel.reports("delivered")

        assert standing_of(parcel) == (paid, PAID)
        assert notes_of(parcel) == note_texts(
            parcel,
            REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED],
            CASH_OF_REPLACED_PARCEL,
        )
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert customer_heard_nothing()

    @pytest.mark.parametrize(("carrier", "what", "outcome"), GONE)
    @pytest.mark.parametrize("cash", [True, False])
    @pytest.mark.parametrize("status", [SHIPPED, DELIVERED, COMPLETED])
    def test_rows_8_and_9_not_delivered(
        self, parcel_of, carrier, what, outcome, cash, status
    ):
        parcel = parcel_of(carrier, status, cash=cash)
        before = standing_of(parcel)

        parcel.reports(what)

        assert standing_of(parcel) == before
        assert notes_of(parcel) == note_texts(
            parcel, REPLACED_PARCEL_NOTES[outcome]
        )
        assert customer_heard_nothing()

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_rows_8_then_9_each_thing_is_said_once(self, parcel_of, carrier):
        parcel = parcel_of(carrier, SHIPPED)

        for what in ("coming_back", "coming_back", "back", "back"):
            parcel.reports(what)

        assert notes_of(parcel) == note_texts(
            parcel,
            REPLACED_PARCEL_NOTES[ParcelOutcome.COMING_BACK],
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

        assert standing_of(parcel) == (status, PENDING)
        assert notes_of(parcel) == []


OVER = [DELIVERED, COMPLETED, RETURNED]


class TestItsCourierIsAskedUntilItEnds:
    """Through the batches themselves: a report nobody asks for never comes."""

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [SHIPPED, *OVER])
    @pytest.mark.parametrize("end", ["delivered", "back"])
    def test_whatever_became_of_the_order(
        self, parcel_of, carrier, status, end
    ):
        parcel = parcel_of(carrier, status, cash=False)

        for what in ("on_its_way", "arriving"):
            assert parcel.is_asked_about()
            parcel.reports(what)
        assert parcel.is_asked_about()
        parcel.reports(end)

        assert not parcel.is_asked_about()
        assert standing_of(parcel) == (status, PAID)
        [note] = notes_of(parcel)
        assert parcel.number in note

    @pytest.mark.parametrize("status", OVER)
    @pytest.mark.parametrize("what", [None, "coming_back"])
    def test_not_for_ever(self, parcel_of, settings, status, what):
        parcel = parcel_of("acs", status, cash=False)
        if what:
            parcel.reports(what)
        days = settings.RETURNED_PARCEL_WATCH_DAYS
        for said, asked in ((days - 1, True), (days + 1, False)):
            when = timezone.now() - timedelta(days=said)
            AcsShipment.objects.update(
                last_event_at=when if what else None,
                summary_changed_at=when if what else None,
                created_at=when,
            )
            assert parcel.is_asked_about() is asked

    def test_what_its_summary_says_is_news_without_an_event(
        self, parcel_of, settings
    ):
        """It turned around on day 59, and ACS listed no new event for it."""
        parcel = parcel_of("acs", DELIVERED, cash=False)
        parcel.reports("on_its_way")
        event = timezone.now() - timedelta(
            days=settings.RETURNED_PARCEL_WATCH_DAYS - 1
        )

        def a_day_later():
            AcsShipment.objects.update(
                created_at=F("created_at") - timedelta(days=2),
                summary_changed_at=F("summary_changed_at") - timedelta(days=2),
            )

        AcsShipment.objects.update(
            created_at=event, last_event_at=event, summary_changed_at=event
        )
        parcel.reports("coming_back")
        assert parcel.row.last_event_at == event
        a_day_later()
        AcsShipment.objects.update(last_event_at=event - timedelta(days=2))
        assert parcel.is_asked_about()

        said = parcel.row.summary_changed_at
        parcel.reports("coming_back")

        assert parcel.row.summary_changed_at == said

    @pytest.mark.parametrize("status", OVER)
    def test_not_one_its_finished_order_follows(self, parcel_of, status):
        parcel = parcel_of("acs", status, cash=False, follows=None)

        assert not parcel.is_asked_about()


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

        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert notes_of(parcel) == []
        assert paid == [parcel.order.pk]

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("status", [RETURNED, OrderStatus.CANCELED])
    @pytest.mark.parametrize("follows", [B, None])
    def test_row_12_after_the_order_closed(
        self, parcel_of, staff_alerts, carrier, status, follows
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

        assert standing_of(parcel) == (status, UNPAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert note_texts(parcel, CASH_AFTER_CLOSE)[0] in notes_of(parcel)
        assert paid == []
        # Staff are told, once, and find it among the orders to refund.
        assert staff_alerts() == [
            {
                "order_id": parcel.order.pk,
                "payment_id": parcel.number,
                "payment_method": f"{carrier}_cod",
            }
        ]
        assert to_refund() == [parcel.order]
        assert not Order.objects.overcharged().exists()

        RefundService.refund_order(
            Order.objects.get(pk=parcel.order.pk),
            amount=Money(5, "EUR"),
            repayment_reference="TRX-1",
        )
        assert to_refund() == [parcel.order]
        RefundService.refund_order(
            Order.objects.get(pk=parcel.order.pk), repayment_reference="TRX-2"
        )

        assert standing_of(parcel) == (status, PaymentStatus.REFUNDED)
        assert to_refund() == []
        assert len(staff_alerts()) == 1

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize(
        ("status", "payment"), [(RETURNED, UNPAID), (DELIVERED, PENDING)]
    )
    def test_the_cash_and_what_follows_it_are_one_step(
        self, parcel_of, staff_alerts, monkeypatch, carrier, status, payment
    ):
        """A note that fails leaves nothing booked, so the next proof books
        and says all of it."""
        parcel = parcel_of(carrier, status, payment=payment)
        with monkeypatch.context() as broken:
            broken.setattr(
                "shipping.parcel_reports.OrderHistory.log_note",
                MagicMock(side_effect=RuntimeError("the worker stopped")),
            )
            with pytest.raises(RuntimeError):
                parcel.pays_out()
        assert standing_of(parcel) == (status, payment)
        assert cash_collections(parcel) == []
        assert staff_alerts() == []

        parcel.pays_out()

        said = (
            CASH_AFTER_CLOSE if payment == UNPAID else CASH_OF_REPLACED_PARCEL
        )
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert notes_of(parcel).count(note_texts(parcel, said)[0]) == 1

    def test_no_cash_is_nothing_to_say(self, parcel_of, staff_alerts):
        parcel = parcel_of("boxnow", RETURNED, payment=UNPAID)
        BoxNowShipment.objects.update(amount_to_be_collected=Money(0, "EUR"))

        parcel.pays_out()

        assert cash_collections(parcel) == []
        assert notes_of(parcel) == note_texts(
            parcel, REPLACED_PARCEL_NOTES[ParcelOutcome.DELIVERED]
        )
        assert staff_alerts() == []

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

        assert cash_collections(parcel) == [
            ("OTHER", AMOUNT),
            (parcel.number, AMOUNT),
        ]
        order = Order.objects.get(pk=parcel.order.pk)
        assert order.overcharged_at is not None
        assert standing_of(parcel) == (DELIVERED, PAID)

    def test_row_14_the_same_payout_again(self, parcel_of):
        parcel = parcel_of("acs", SHIPPED)
        parcel.pays_out()
        before = (
            standing_of(parcel),
            notes_of(parcel),
            cash_collections(parcel),
        )

        parcel.pays_out()

        assert (
            standing_of(parcel),
            notes_of(parcel),
            cash_collections(parcel),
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
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_row_14_an_order_paid_with_no_collection(self, parcel_of, carrier):
        """No cash is on its ledger: this may be the money that paid it."""
        parcel = parcel_of(carrier, COMPLETED, follows=None, payment=PAID)

        parcel.pays_out()

        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == []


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

        assert standing_of(parcel) == (COMPLETED, PAID)
        assert notes_of(parcel) == []

    @pytest.mark.parametrize(("carrier", "number"), NUMBERS)
    @pytest.mark.parametrize("what", ["coming_back", "back"])
    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    def test_row_16_not_delivered(
        self, parcel_of, carrier, number, what, status
    ):
        parcel = parcel_of(carrier, status)
        self._follow(parcel, number)

        parcel.reports(what)

        assert standing_of(parcel) == (RETURNED, UNPAID)
        assert notes_of(parcel) == []

    @pytest.mark.parametrize(("carrier", "number"), NUMBERS)
    def test_row_17_on_its_way(self, parcel_of, carrier, number):
        parcel = parcel_of(carrier, PROCESSING)
        self._follow(parcel, number)

        parcel.reports("on_its_way")

        assert standing_of(parcel) == (SHIPPED, PENDING)

    @pytest.mark.parametrize(
        ("carrier", "number"),
        [*NUMBERS, *((carrier, "another") for carrier in CARRIERS)],
    )
    def test_the_rule_and_its_query_agree(self, parcel_of, carrier, number):
        parcel = parcel_of(carrier, SHIPPED)
        if number != "another":
            self._follow(parcel, number)
        another = number == "another"

        assert order_follows(parcel.row) is not another
        for rule in (follows_another_parcel_q(), own_parcel_replaced_q()):
            assert Order.objects.filter(rule).exists() is another

    def test_a_canceled_voucher_is_no_parcel_of_the_order(self, parcel_of):
        parcel_of("acs", SHIPPED)
        AcsShipment.objects.update(shipment_state=AcsShipmentState.CANCELED)

        for rule in (follows_another_parcel_q(), own_parcel_replaced_q()):
            assert not Order.objects.filter(rule).exists()

    @pytest.mark.parametrize(
        ("carrier", "outcome"),
        [
            ("acs", ParcelOutcome.UNCLEAR),
            ("boxnow", ParcelOutcome.NEVER_LEFT),
        ],
    )
    def test_a_canceled_voucher_with_another_number_is_not_followed(
        self, parcel_of, carrier, outcome
    ):
        parcel = parcel_of(carrier, SHIPPED)
        if carrier == "acs":
            AcsShipment.objects.update(shipment_state=AcsShipmentState.CANCELED)
        else:
            parcel.reports("canceled")

        assert not order_follows(parcel.row)
        assert not Order.objects.filter(
            followed_parcel_outcome_q(outcome), pk=parcel.order.pk
        ).exists()
        assert followed_parcel_outcome(parcel.order) is None

    def test_a_child_voucher_left_without_its_main_one_is_still_followed(
        self, parcel_of
    ):
        parcel = parcel_of("acs", SHIPPED)
        self._follow(parcel, "child")
        AcsShipment.objects.update(
            voucher_no=None, shipment_state=AcsShipmentState.CANCELED
        )

        assert order_follows(parcel.row)
        assert followed_parcel_outcome(parcel.order) is ParcelOutcome.UNCLEAR

    def test_an_empty_number_is_no_shipments(self, parcel_of):
        parcel = parcel_of("acs", SHIPPED)
        self._follow(parcel, "none")
        AcsShipment.objects.update(voucher_no=None)

        assert not Order.objects.filter(
            AcsCarrier().under_orders_number_q(), pk=parcel.order.pk
        ).exists()

    def test_followed_parcel_outcome_matches_acs_child_voucher(self, parcel_of):
        parcel = parcel_of("acs", SHIPPED)
        self._follow(parcel, "child")
        parcel.reports("delivered")

        assert Order.objects.filter(
            followed_parcel_outcome_q(ParcelOutcome.DELIVERED),
            pk=parcel.order.pk,
        ).exists()
        assert followed_parcel_outcome(parcel.order) is ParcelOutcome.DELIVERED


class TestItsNumberIsWrittenAgain:
    """Row 20: the order follows it once more, and its courier has nothing
    more to say."""

    @staticmethod
    def _write(parcel: Parcel, number: str, courier: str) -> None:
        order = Order.objects.get(pk=parcel.order.pk)
        order.tracking_number, order.shipping_carrier = number, courier
        order.save(update_fields=["tracking_number", "shipping_carrier"])

    @pytest.mark.parametrize("carrier", CARRIERS)
    @pytest.mark.parametrize("number", ["own", "none"])
    @pytest.mark.parametrize(
        ("what", "cash", "stands"),
        [
            ("on_its_way", True, (SHIPPED, PENDING)),
            ("delivered", False, (COMPLETED, PAID)),
            ("coming_back", True, (RETURNED, UNPAID)),
            ("back", True, (RETURNED, UNPAID)),
        ],
    )
    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    def test_row_20_its_last_report_counts_now(
        self, parcel_of, carrier, number, what, cash, stands, status
    ):
        parcel = parcel_of(carrier, status, cash=cash)
        parcel.reports(what)
        assert standing_of(parcel)[0] == status

        own = (parcel.number, carrier) if number == "own" else ("", "")
        self._write(parcel, *own)

        assert standing_of(parcel) == stands

    def test_row_20_boxnow_scanned_on_its_way_back(self, parcel_of):
        parcel = parcel_of("boxnow", SHIPPED)
        parcel.reports("coming_back")
        parcel.reports("in-depot")

        self._write(parcel, parcel.number, "boxnow")

        assert standing_of(parcel) == (RETURNED, UNPAID)

    def test_row_20_with_the_cash_it_brought(self, parcel_of):
        parcel = parcel_of("boxnow", SHIPPED)
        parcel.reports("delivered")

        self._write(parcel, parcel.number, "boxnow")

        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]

    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_not_while_another_number_is_written(self, parcel_of, carrier):
        parcel = parcel_of(carrier, SHIPPED)
        parcel.reports("back")

        self._write(parcel, "EL-C", "ELTA")

        assert standing_of(parcel) == (SHIPPED, PENDING)

    @pytest.mark.parametrize("status", [PROCESSING, SHIPPED])
    @pytest.mark.parametrize("carrier", CARRIERS)
    def test_not_of_a_canceled_voucher(self, parcel_of, carrier, status):
        parcel = parcel_of(carrier, status)
        parcel.reports("canceled") if carrier == "boxnow" else (
            AcsShipment.objects.update(shipment_state=AcsShipmentState.CANCELED)
        )

        self._write(parcel, parcel.number, carrier)

        assert standing_of(parcel) == (status, PENDING)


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
        assert standing_of(a) == (SHIPPED, PENDING)

        b.reports(what)

        assert standing_of(b)[0] == status

    def test_row_19_nothing_moves_a_number_written_by_hand(self, parcel_of):
        """Only staff do, and nothing A reports afterwards undoes it."""
        parcel = parcel_of("acs", DELIVERED)

        parcel.reports("back")

        assert standing_of(parcel) == (DELIVERED, PENDING)


def test_the_replay_leaves_the_order_to_the_parcel_it_follows(parcel_of):
    parcel = parcel_of("acs", SHIPPED)
    followed = parcel_of("acs", SHIPPED, follows=None)
    AcsShipment.objects.update(shipment_state=AcsShipmentState.RETURNED)
    said = StringIO()

    call_command(
        "reconcile_acs_order_status", "--apply", "--all-tenants", stdout=said
    )

    assert standing_of(parcel) == (SHIPPED, PENDING)
    assert standing_of(followed) == (RETURNED, UNPAID)
    assert (
        f"order {parcel.order.pk}: SHIPPED, left alone: it follows {B[0]}, "
        f"not shipment {parcel.number} (returned)."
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
    """Said on the order, not over yet, or staff's own doing (row 10)."""
    assert set(ParcelOutcome) == {
        *REPLACED_PARCEL_NOTES,
        *MAY_STILL_ARRIVE,
        ParcelOutcome.NEVER_LEFT,
        ParcelOutcome.UNCLEAR,
    }
