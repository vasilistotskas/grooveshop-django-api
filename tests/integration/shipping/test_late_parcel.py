"""A parcel that may still be delivered returns no order (#1482).

BOX NOW's ``expired`` made an order RETURNED and closed its cash on delivery
payment while the customer could still collect the parcel, and one did. The
rows are those of "Which reports end a parcel's way" in
``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from itertools import count

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from notification.models.notification import Notification
from order.communications.review_request import awaiting_review_request
from order.enum.payment_transaction import PaymentTransactionKind
from order.factories.item import OrderItemFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.signals import order_completed
from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome
from shipping.parcel_reports import (
    MAY_STILL_ARRIVE_NOTES,
    ORDER_STATUS_OF_OUTCOME,
)
from shipping.services import ShippingService
from shipping_boxnow.models import BoxNowParcelEvent, BoxNowShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.email_again.support import a_credit, a_receipt
from tests.integration.shipping.support import (
    AMOUNT,
    COMPLETED,
    DELIVERED,
    PAID,
    PENDING,
    PROCESSING,
    RETURNED,
    SHIPPED,
    UNPAID,
    Parcel,
    cash_collections,
    note_texts,
    notes_of,
    standing_of,
    to_refund,
)
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

UNCOLLECTED, LOOKED_FOR, COMING_BACK = (
    ParcelOutcome.UNCOLLECTED,
    ParcelOutcome.LOOKED_FOR,
    ParcelOutcome.COMING_BACK,
)

#: What a courier reports of an order that is SHIPPED and paid on delivery, one
#: after the other; what that says of the parcel; the order and its payment.
SEQUENCES = [
    ("boxnow", ["expired"], UNCOLLECTED, (SHIPPED, PENDING)),
    ("boxnow", ["missing"], LOOKED_FOR, (SHIPPED, PENDING)),
    ("boxnow", ["lost"], LOOKED_FOR, (SHIPPED, PENDING)),
    # Extended, or put back in a locker: the customer collects it there.
    (
        "boxnow",
        ["expired", "final-destination"],
        UNCOLLECTED,
        (SHIPPED, PENDING),
    ),
    # Found.
    ("boxnow", ["missing", "in-depot"], None, (SHIPPED, PENDING)),
    ("boxnow", ["lost", "final-destination"], None, (SHIPPED, PENDING)),
    # Delivered after all.
    *(
        (
            "boxnow",
            [late, "delivered"],
            ParcelOutcome.DELIVERED,
            (COMPLETED, PAID),
        )
        for late in ("expired", "missing", "lost")
    ),
    # On its way back.
    ("boxnow", ["expired", "in-depot"], COMING_BACK, (RETURNED, UNPAID)),
    (
        "boxnow",
        ["expired", "in-depot", "final-destination"],
        COMING_BACK,
        (RETURNED, UNPAID),
    ),
    ("boxnow", ["accepted-for-return"], COMING_BACK, (RETURNED, UNPAID)),
    (
        "boxnow",
        ["accepted-for-return", "in-depot"],
        COMING_BACK,
        (RETURNED, UNPAID),
    ),
    ("acs", ["coming_back"], COMING_BACK, (RETURNED, UNPAID)),
    # Back.
    (
        "boxnow",
        ["expired", "returned"],
        ParcelOutcome.RETURNED,
        (RETURNED, UNPAID),
    ),
    ("acs", ["back"], ParcelOutcome.RETURNED, (RETURNED, UNPAID)),
]


@pytest.fixture
def commit(django_capture_on_commit_callbacks, open_email_gates):
    """What a committed report sets off runs too."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


def _heard() -> list[str]:
    """What the customer was sent: emails by their subject, and messages."""
    return [str(message.subject) for message in mail.outbox] + [
        note.notification_type for note in Notification.objects.all()
    ]


class TestWhichReportsEndIt:
    @pytest.mark.parametrize(
        ("code", "reports", "outcome", "stands"), SEQUENCES
    )
    def test_the_order_follows_the_table(
        self, parcel_of, code, reports, outcome, stands
    ):
        parcel = parcel_of(code, SHIPPED, follows=None)

        for what in reports:
            parcel.reports(what)

        assert ShippingService.shipment_outcome(parcel.row) is outcome
        assert standing_of(parcel) == stands

    @pytest.mark.parametrize(
        ("code", "reports", "outcome", "stands"), SEQUENCES
    )
    def test_the_list_agrees_with_the_one(
        self, parcel_of, code, reports, outcome, stands
    ):
        parcel = parcel_of(code, SHIPPED, follows=None)
        for what in reports:
            parcel.reports(what)

        assert [
            each
            for each in ParcelOutcome
            if Order.objects.filter(
                ShippingService.parcel_outcome_q(each), pk=parcel.order.pk
            ).exists()
        ] == ([outcome] if outcome else [])

    @pytest.mark.parametrize(
        ("what", "status"),
        [
            # It was at the locker, so it had left.
            ("expired", SHIPPED),
            # The courier did not find it at the pickup.
            ("missing", PROCESSING),
            ("lost", PROCESSING),
        ],
    )
    def test_an_order_that_had_not_shipped(self, parcel_of, what, status):
        parcel = parcel_of("boxnow", PROCESSING, follows=None)

        parcel.reports(what)

        assert standing_of(parcel) == (status, PENDING)
        assert len(notes_of(parcel)) == 1

    def test_a_report_that_comes_after_the_scan_it_explains(self, parcel_of):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        parcel.reports("in-depot")
        assert standing_of(parcel) == (SHIPPED, PENDING)

        # Sent a minute before that scan, and heard of only now.
        parcel.clock = count(-60)
        parcel.reports("expired")

        assert parcel.row.parcel_state == "in_depot"
        assert standing_of(parcel) == (RETURNED, UNPAID)

    def test_no_outcome_is_in_both_lists(self):
        assert not MAY_STILL_ARRIVE & set(ORDER_STATUS_OF_OUTCOME)
        assert set(MAY_STILL_ARRIVE_NOTES) == MAY_STILL_ARRIVE


class TestStaffSeeIt:
    @pytest.mark.parametrize(
        ("what", "outcome"),
        [
            ("expired", UNCOLLECTED),
            ("missing", LOOKED_FOR),
            ("lost", LOOKED_FOR),
        ],
    )
    def test_a_note_once_and_the_follow_up_list(self, parcel_of, what, outcome):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        assert parcel.order not in Order.objects.needing_follow_up()

        parcel.reports(what)
        parcel.reports(what)

        assert notes_of(parcel) == note_texts(
            parcel, MAY_STILL_ARRIVE_NOTES[outcome]
        )
        assert parcel.order in Order.objects.needing_follow_up()

    @pytest.mark.parametrize(
        ("what", "said"),
        [
            ("expired", "the parcel was not collected in time"),
            ("missing", "the carrier cannot find the parcel"),
        ],
    )
    @pytest.mark.assert_english
    def test_the_orders_page_says_why(self, parcel_of, what, said):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        parcel.reports(what)
        staff = Client()
        staff.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )

        page = staff.get(
            reverse("admin:order_order_change", args=[parcel.order.pk])
        )

        assert f"Needs follow-up: {said}" in page.content.decode()

    @pytest.mark.parametrize("then", ["delivered", "in-depot", "returned"])
    def test_not_once_it_is_known(self, parcel_of, then):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        for what in ("expired", then):
            parcel.reports(what)

        assert parcel.order not in Order.objects.needing_follow_up()

    def test_nor_of_a_parcel_that_was_replaced(self, parcel_of):
        parcel = parcel_of("boxnow", SHIPPED)

        parcel.reports("lost")

        assert notes_of(parcel) == []
        assert parcel.order not in Order.objects.needing_follow_up()

    @pytest.mark.parametrize("what", ["expired", "missing", "lost"])
    def test_its_courier_is_asked_until_it_is_known(
        self, parcel_of, settings, what
    ):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        parcel.reports(what)
        assert parcel.is_asked_about()

        BoxNowShipment.objects.update(
            last_event_at=timezone.now()
            - timedelta(days=settings.RETURNED_PARCEL_WATCH_DAYS, hours=1)
        )
        assert not parcel.is_asked_about()


class TestWhatTheCustomerReads:
    @pytest.mark.parametrize("what", ["expired", "missing", "lost"])
    def test_nothing_while_it_may_still_arrive(self, parcel_of, commit, what):
        parcel = parcel_of("boxnow", SHIPPED, follows=None)

        with commit():
            parcel.reports(what)

        assert _heard() == []

    @pytest.mark.parametrize("code", ["acs", "boxnow"])
    def test_that_it_was_not_delivered(self, parcel_of, commit, code):
        parcel = parcel_of(code, SHIPPED, follows=None)

        with commit():
            parcel.reports("coming_back")

        [message] = mail.outbox
        assert "δεν παραδόθηκε" in message.body
        assert "Η επιστροφή σας παραλήφθηκε" not in message.body

    def test_a_return_after_the_delivery_reads_as_one(self, parcel_of, commit):
        parcel = parcel_of("boxnow", SHIPPED, cash=False, follows=None)
        with commit():
            parcel.reports("delivered")
        mail.outbox.clear()

        with commit():
            Order.objects.filter(pk=parcel.order.pk).update(status=DELIVERED)
            OrderLifecycleService.update_order_status(
                Order.objects.get(pk=parcel.order.pk), RETURNED
            )

        [message] = mail.outbox
        assert "δεν παραδόθηκε" not in message.body

    def test_not_that_it_reached_the_stores_locker(self, parcel_of, commit):
        """Goods sent from a locker come back to one."""
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        with commit():
            for what in ("expired", "in-depot"):
                parcel.reports(what)
        mail.outbox.clear()

        with commit():
            parcel.reports("final-destination")

        assert _heard() == []


class TestTheRepair:
    """``repair_early_returns``: an order in the state the releases before
    #1482 left it in."""

    @staticmethod
    def _run(*args: str) -> str:
        said = StringIO()
        call_command(
            "repair_early_returns", "--all-tenants", *args, stdout=said
        )
        return said.getvalue()

    @pytest.fixture
    def returned_early(self, parcel_of):
        """Returned at ``expired``, then delivered."""

        def make(
            *, cash: bool = True, late: str = "expired", **kwargs
        ) -> Parcel:
            parcel = parcel_of(
                "boxnow",
                RETURNED,
                cash=cash,
                payment=UNPAID if cash else PAID,
                **{"follows": None, **kwargs},
            )
            now = timezone.now()
            for index, event in enumerate((late, "delivered")):
                BoxNowParcelEvent.objects.create(
                    shipment=parcel.row,
                    webhook_message_id=f"{parcel.number}-{event}",
                    event_type=event,
                    event_time=now + timedelta(minutes=index),
                    raw_payload={},
                )
            BoxNowShipment.objects.filter(pk=parcel.row.pk).update(
                parcel_state="delivered", last_event_at=now
            )
            return parcel

        return make

    def test_it_is_listed_and_nothing_changes(self, returned_early):
        parcel = returned_early()
        before = Order.objects.filter(pk=parcel.order.pk).values().get()

        said = self._run()

        assert (
            f"order {parcel.order.pk}: RETURNED, payment CANCELED, parcel "
            f"{parcel.number} (boxnow) delivered\n"
        ) in said
        assert "1 order(s) to set right (dry run), 0 left alone." in said
        assert Order.objects.filter(pk=parcel.order.pk).values().get() == before
        assert cash_collections(parcel) == []

    @pytest.mark.parametrize("late", ["expired", "missing", "lost"])
    @pytest.mark.parametrize("booked", [False, True])
    def test_it_goes_on_as_after_a_delivery(
        self, returned_early, commit, late, booked
    ):
        """Also when ``book_collected_cash`` ran first and booked the cash as
        owed back."""
        parcel = returned_early(late=late)
        if booked:
            call_command(
                "book_collected_cash",
                "--all-tenants",
                "--apply",
                stdout=StringIO(),
            )
            assert to_refund() == [parcel.order]
        mail.outbox.clear()
        completed: list[int] = []

        def listener(sender, order, **kwargs):
            completed.append(order.pk)

        order_completed.connect(listener)
        try:
            with commit():
                said = self._run("--apply")
        finally:
            order_completed.disconnect(listener)

        assert "1 order(s) set right, 0 left alone." in said
        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        order = Order.objects.get(pk=parcel.order.pk)
        assert (order.closed_unpaid_at, order.overcharged_at) == (None, None)
        assert to_refund() == []
        # What gives the points of a delivered and paid order.
        assert completed == [order.pk]
        assert _heard() == []
        now = timezone.now()
        assert not awaiting_review_request(
            (now - timedelta(days=1), now + timedelta(days=1))
        ).exists()
        assert OrderHistory.objects.filter(
            order=order, new_value__note__startswith="Set right: "
        ).exists()
        assert "0 order(s) set right, 0 left alone." in self._run("--apply")

    def test_one_paid_online(self, returned_early):
        parcel = returned_early(cash=False, late="missing")

        self._run("--apply")

        assert standing_of(parcel) == (COMPLETED, PAID)
        assert cash_collections(parcel) == []

    @pytest.mark.parametrize(
        ("done", "why"),
        [
            ("credited", "its receipt was credited"),
            ("refunded", "something that was paid for it was given back"),
            ("restocked", "units of it were put back in stock"),
            ("replaced", "it follows another parcel, EL-B"),
        ],
    )
    def test_one_whose_return_led_to_more_is_left_alone(
        self, returned_early, done, why
    ):
        parcel = returned_early(
            **({"follows": ("EL-B", "ELTA")} if done == "replaced" else {})
        )
        if done == "credited":
            a_receipt(parcel.order)
            a_credit(parcel.order)
        elif done == "refunded":
            charge = PaymentTransaction.objects.create(
                order=parcel.order,
                kind=PaymentTransactionKind.COD_COLLECTION,
                provider="boxnow",
                provider_reference=parcel.number,
                amount=AMOUNT,
            )
            PaymentTransaction.objects.create(
                order=parcel.order,
                kind=PaymentTransactionKind.REFUND,
                provider="manual",
                provider_reference="r-1",
                amount=AMOUNT,
                charge=charge,
            )
        elif done == "restocked":
            OrderItemFactory(
                order=parcel.order, quantity=2, refunded_quantity=1
            )

        said = self._run("--apply")

        assert f"left alone: {why}" in said
        assert "0 order(s) set right, 1 left alone." in said
        assert standing_of(parcel) == (RETURNED, UNPAID)

    def test_a_return_after_a_delivery_is_no_early_one(self, returned_early):
        parcel = returned_early()
        OrderHistory.log_status_change(
            order=parcel.order, previous_status=SHIPPED, new_status=DELIVERED
        )

        assert "0 order(s) to set right (dry run), 0 left alone." in self._run()

    def test_nor_is_one_still_on_its_way(self, parcel_of):
        parcel = parcel_of("boxnow", RETURNED, payment=UNPAID, follows=None)
        parcel.reports("missing")

        assert "0 order(s) to set right (dry run), 0 left alone." in self._run()
