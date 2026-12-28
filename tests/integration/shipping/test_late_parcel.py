"""A parcel that may still be delivered returns no order (#1482).

BOX NOW's ``expired`` made an order RETURNED and closed its cash on delivery
payment while the customer could still collect the parcel, and one did. The
rows are those of "Which reports end a parcel's way" in
``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from notification.models.notification import Notification
from order.lifecycle.follow_up import late_parcel
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome
from shipping.parcel_reports import (
    CASH_AFTER_CLOSE,
    MAY_STILL_ARRIVE_NOTES,
    ORDER_STATUS_OF_OUTCOME,
)
from shipping.services import ShippingService
from shipping_boxnow.models import BoxNowShipment
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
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
)
from tests.utils.voucher_states import add_shipment
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

UNCOLLECTED, LOOKED_FOR, COMING_BACK = (
    ParcelOutcome.UNCOLLECTED,
    ParcelOutcome.LOOKED_FOR,
    ParcelOutcome.COMING_BACK,
)

#: What the customer of any other returned order reads.
RETURN_RECEIVED = "Η επιστροφή σας έχει ληφθεί"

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


def _marked_returned(parcel: Parcel) -> None:
    OrderLifecycleService.update_order_status(
        Order.objects.get(pk=parcel.order.pk), RETURNED
    )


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

    def test_a_delayed_scan_does_not_beat_a_delivery(self, parcel_of):
        """Staff changed the order's parcel away and back, and a depot scan
        from before the delivery arrives before catch-up runs: the order is
        delivered, not returned."""
        parcel = parcel_of("boxnow", SHIPPED)
        # While the order follows B, parcel A expires and is later delivered.
        parcel.clock = count(0, 60)
        parcel.reports("expired")
        parcel.clock = count(120, 60)
        parcel.reports("delivered")
        assert parcel.row.parcel_state == "delivered"
        assert standing_of(parcel) == (SHIPPED, PAID)

        # Staff point the order back to A before catch-up runs.
        Order.objects.filter(pk=parcel.order.pk).update(
            tracking_number=parcel.number, shipping_carrier="boxnow"
        )

        # A delayed depot scan from between expired and delivered arrives.
        parcel.clock = count(60, 60)
        parcel.reports("in-depot")

        assert parcel.row.parcel_state == "delivered"
        assert standing_of(parcel) == (COMPLETED, PAID)

    @pytest.mark.parametrize(
        ("what", "outcome"),
        [("back", ParcelOutcome.RETURNED), ("coming_back", COMING_BACK)],
    )
    def test_a_delayed_delivery_does_not_beat_the_way_back(
        self, parcel_of, what, outcome
    ):
        """The customer sent parcel A back, and its delivery is heard of only
        once the order follows A again: the order is returned, and the cash
        the locker took is owed back."""
        parcel = parcel_of("boxnow", SHIPPED)
        parcel.clock = count(120, 60)
        parcel.reports(what)
        assert standing_of(parcel) == (SHIPPED, PENDING)

        # Staff point the order back to A before catch-up runs.
        Order.objects.filter(pk=parcel.order.pk).update(
            tracking_number=parcel.number, shipping_carrier="boxnow"
        )

        # The delivery, from before the parcel turned around.
        parcel.clock = count(60, 60)
        parcel.reports("delivered")

        assert ShippingService.shipment_outcome(parcel.row) is outcome
        assert standing_of(parcel) == (RETURNED, UNPAID)
        assert cash_collections(parcel) == [(parcel.number, AMOUNT)]
        assert (
            notes_of(parcel).count(note_texts(parcel, CASH_AFTER_CLOSE)[0]) == 1
        )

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

    @pytest.mark.parametrize("own", ["acs", "boxnow"])
    @pytest.mark.parametrize("followed", ["acs", "boxnow"])
    def test_of_two_parcels_the_one_it_follows_counts(
        self, parcel_of, monkeypatch, own, followed
    ):
        """Whichever of them its receipt declares: the customer waits for the
        one that the order follows."""
        order = parcel_of(own, SHIPPED, follows=None).order
        beside = {"acs": "boxnow", "boxnow": "acs"}[own]
        add_shipment(order, beside, "live")
        parcels = {
            code: Parcel(code, Order.objects.get(pk=order.pk), monkeypatch)
            for code in (own, beside)
        }
        Order.objects.filter(pk=order.pk).update(
            tracking_number=parcels[followed].number, shipping_carrier=followed
        )

        parcels["boxnow"].reports("expired")

        flagged = followed == "boxnow"
        order = Order.objects.get(pk=order.pk)
        assert (order in Order.objects.needing_follow_up()) is flagged
        assert late_parcel(order) is (UNCOLLECTED if flagged else None)
        assert bool(notes_of(parcels["boxnow"])) is flagged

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
    @pytest.mark.parametrize("was", [PROCESSING, SHIPPED])
    def test_nothing_while_it_may_still_arrive(
        self, parcel_of, commit, was, what
    ):
        """Nor that it was sent, when this is the first report we hear."""
        parcel = parcel_of("boxnow", was, follows=None)

        with commit():
            parcel.reports(what)

        assert _heard() == []

    @pytest.mark.parametrize(
        ("what", "reads"),
        [
            ("lost", "Ο courier δεν βρίσκει το δέμα σας"),
            ("missing", "Ο courier δεν βρίσκει το δέμα σας"),
            ("expired", "Το δέμα σας δεν παραλήφθηκε εγκαίρως"),
        ],
    )
    def test_the_truth_when_staff_give_up_on_it(
        self, parcel_of, commit, what, reads
    ):
        """The note tells staff to mark the order of a lost one as returned:
        nothing goes back to the store then."""
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        parcel.reports(what)

        with commit():
            _marked_returned(parcel)

        [message] = mail.outbox
        assert reads in message.body
        assert "επιστρέφει στο κατάστημα" not in message.body

    def test_a_return_with_the_same_parcel_after_its_delivery(
        self, parcel_of, commit
    ):
        """The customer sends it back by the parcel it came with: BOX NOW
        reports that one as coming back, and it was delivered all the same."""
        parcel = parcel_of("boxnow", SHIPPED, follows=None)
        parcel.reports("delivered")
        parcel.reports("coming_back")
        assert ShippingService.shipment_outcome(parcel.row) is COMING_BACK
        # Part of its payment went back, so it was never completed.
        Order.objects.filter(pk=parcel.order.pk).update(status=DELIVERED)
        mail.outbox.clear()

        with commit():
            _marked_returned(parcel)

        [message] = mail.outbox
        assert "δεν παραδόθηκε" not in message.body
        assert RETURN_RECEIVED in message.body

    def test_nothing_of_a_parcel_no_courier_speaks_of(self, parcel_of, commit):
        """The first parcel was delivered; the order follows another, sent by
        hand, and staff mark it as returned."""
        parcel = parcel_of("boxnow", SHIPPED)
        parcel.reports("delivered")
        mail.outbox.clear()

        with commit():
            _marked_returned(parcel)

        [message] = mail.outbox
        assert "δεν παραδόθηκε" not in message.body
        assert RETURN_RECEIVED in message.body

    @pytest.mark.parametrize("code", ["acs", "boxnow"])
    def test_that_it_was_not_delivered(self, parcel_of, commit, code):
        parcel = parcel_of(code, SHIPPED, follows=None)

        with commit():
            parcel.reports("coming_back")

        [message] = mail.outbox
        assert "δεν παραδόθηκε" in message.body
        assert RETURN_RECEIVED not in message.body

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
