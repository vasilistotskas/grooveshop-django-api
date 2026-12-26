"""A press whose task is gone, and an order that moved on before the task ran."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.utils import timezone

from emails.status import Status
from order.communications.email_claim import NOT_DUE
from order.communications.send_again import (
    send_again,
)
from order.enum.status import OrderStatus
from order.models import Order
from order.models.invoice import Invoice, MyDataStatus
from order.models.retail_credit import RetailCredit
from order.tasks.shipping_email import send_shipping_notification_email
from tenant.models import DeferredDispatch
from tests.integration.order.email_again.support import (
    ADDRESS,
    BACK,
    CARD,
    CASH,
    CONFIRMED,
    OTHER,
    PART_BACK,
    RECEIVED,
    SHIPPING,
    STAFF,
    TRANSPORT,
    a_credit,
    a_receipt,
    a_refund,
    a_shipped_order,
    an_order,
    choices,
    hours_later,
    lines,
    offered_by,
    press,
    press_with_no_worker,
    report_failed,
    sent_to,
)


@pytest.mark.django_db
class TestATaskThatIsGone:
    """Its worker could not run it, the hard limit ended it, or its publish
    was dropped: nothing gives the mark back."""

    #: The hard limit of one try and the wait for the next: 30 and 5 minutes.
    LONGEST = timedelta(minutes=35)

    @pytest.mark.parametrize(
        ("past", "abandoned"),
        [(timedelta(seconds=-5), False), (timedelta(seconds=5), True)],
    )
    @pytest.mark.parametrize("type_key", [RECEIVED, "order.refunded"])
    def test_how_long_a_live_task_can_be_silent(
        self, type_key, past, abandoned
    ):
        order = a_shipped_order()
        a_refund(order)
        press_with_no_worker(order, type_key)
        now = timezone.now()

        with patch(
            "order.communications.email_claim.timezone.now",
            return_value=now + self.LONGEST + past,
        ):
            [due] = [e for e in offered_by(order) if e.type_key == type_key]

        assert (due.abandoned, due.being_sent) == (abandoned, not abandoned)

    @pytest.mark.parametrize("type_key", ["order.shipped", "order.refunded"])
    def test_every_try_counts_anew(self, type_key):
        order = a_shipped_order()
        a_refund(order)
        run = press_with_no_worker(order, type_key)

        with (
            hours_later(1),
            patch(TRANSPORT, side_effect=OSError("relay down")),
            pytest.raises(Retry),
        ):
            run()
        with hours_later(1.5):
            [due] = [e for e in offered_by(order) if e.type_key == type_key]

        assert due.being_sent

    def test_one_kept_while_the_broker_is_down_is_still_there(self):
        """A press on another email keeps no other task."""
        order = a_shipped_order()
        with patch("tenant.celery._broker_known_down", return_value=True):
            send_again(order.pk, choices(order)["order.shipped"], by=STAFF)
        assert DeferredDispatch.objects.count() == 1
        press_with_no_worker(order, RECEIVED)

        with hours_later(48):
            assert {e.type_key: e.being_sent for e in offered_by(order)} == {
                RECEIVED: False,
                "order.shipped": True,
            }
            DeferredDispatch.objects.all().delete()
            assert [e.being_sent for e in offered_by(order)] == [False, False]

    def test_a_press_takes_it_over_and_the_old_copy_stands_down(self):
        order = a_shipped_order()
        old = press_with_no_worker(order, "order.shipped")

        with hours_later(1):
            press(order, "order.shipped")
        assert sent_to() == [ADDRESS]

        old()
        assert sent_to() == [ADDRESS]

    def test_the_old_copy_stands_down_before_the_new_one_ran(self):
        order = a_shipped_order()
        old = press_with_no_worker(order, "order.shipped")
        with hours_later(1):
            new = press_with_no_worker(order, "order.shipped")

        old()
        assert sent_to() == []

        new()
        assert sent_to() == [ADDRESS]

    def test_the_old_copy_does_not_take_what_the_new_one_gave_back(self):
        """Nobody has the email then, and an event's task would take it: the
        one staff asked for sends only while the mark holds its own id."""
        order = a_shipped_order()
        old = press_with_no_worker(order, "order.shipped")
        with hours_later(1):
            new = press_with_no_worker(order, "order.shipped")
        with patch(TRANSPORT, side_effect=OSError("relay down")):
            new(retries=3)
        [shipped] = [
            e for e in offered_by(order) if e.type_key == "order.shipped"
        ]
        assert (shipped.state, shipped.last.status) == (None, Status.FAILED)

        old()

        assert sent_to() == []

    def test_an_events_old_copy_sends_the_one_nobody_got(self):
        order = a_shipped_order()
        [due] = [e for e in offered_by(order) if e.type_key == "order.shipped"]
        with (
            patch(TRANSPORT, side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            due.task.apply(args=due.args, task_id=OTHER)
        with hours_later(1):
            new = press_with_no_worker(order, "order.shipped")
        with patch(TRANSPORT, side_effect=OSError("relay down")):
            new(retries=3)

        for _copy in range(2):
            due.task.apply(args=due.args, task_id=OTHER)

        assert sent_to() == [ADDRESS]

    def test_one_taken_by_a_release_that_wrote_no_time(self):
        """Taking it saved the order, so it is no newer than that."""
        order = a_shipped_order(
            metadata={"shipping_notification_email_sent": OTHER}
        )
        for hours, being_sent in ((0.5, True), (1, False)):
            Order.objects.filter(pk=order.pk).update(
                updated_at=timezone.now() - timedelta(hours=hours)
            )
            [due] = [
                e for e in offered_by(order) if e.type_key == "order.shipped"
            ]
            assert due.being_sent is being_sent


@pytest.mark.django_db
class TestTheOrderMovedOnBeforeTheTaskRan:
    @pytest.mark.parametrize(
        ("make", "type_key", "change"),
        [
            (an_order, RECEIVED, {"status": OrderStatus.CANCELED}),
            (a_shipped_order, "order.shipped", {"tracking_number": ""}),
            (
                partial(an_order, OrderStatus.DELIVERED),
                "order.delivered",
                {"status": OrderStatus.RETURNED},
            ),
        ],
    )
    def test_nothing_goes_and_the_order_says_why(self, make, type_key, change):
        order = make()
        run = press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(**change)

        run()

        assert sent_to() == []
        assert [line.get("status") for line in lines(order)] == [
            None,
            NOT_DUE,
        ]
        assert Order.objects.get(pk=order.pk).metadata == {}

    @pytest.mark.parametrize(
        ("settlement", "type_key"), [(CARD, CONFIRMED), (CASH, RECEIVED)]
    )
    def test_the_line_names_the_confirmation_that_was_asked_for(
        self, settlement, type_key
    ):
        order = an_order(settlement=settlement)
        run = press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED, payment_status=BACK
        )

        run()

        assert [line["type"] for line in lines(order)] == [type_key, type_key]

    def test_a_refund_that_failed_since(self):
        order = an_order(settlement=CARD, payment=PART_BACK)
        refund = a_refund(order)
        run = press_with_no_worker(order, "order.refunded")
        report_failed(refund)

        run()

        assert sent_to() == []
        assert lines(order)[-1]["status"] == NOT_DUE

    @pytest.mark.parametrize(
        ("type_key", "model"),
        [
            ("order.receipt_issued", Invoice),
            ("order.credit_issued", RetailCredit),
        ],
    )
    def test_a_document_canceled_in_mydata_since(self, type_key, model):
        order = a_shipped_order()
        a_receipt(order)
        a_credit(order)
        run = press_with_no_worker(order, type_key)
        model.objects.filter(order=order).update(
            mydata_status=MyDataStatus.CANCELED
        )

        run()

        assert sent_to() == []
        assert lines(order)[-1]["status"] == NOT_DUE

    @pytest.mark.parametrize("held", [{}, {SHIPPING: OTHER}])
    def test_an_events_own_email_that_waits_leaves_no_line(self, held):
        """The shipping email is asked for before its order ships, and a retry
        gives it back when the voucher was canceled meanwhile."""
        order = an_order(
            tracking_number="TRK-1", shipping_carrier="ELTA", metadata=held
        )

        send_shipping_notification_email.apply(args=[order.pk], task_id=OTHER)

        assert (sent_to(), lines(order)) == ([], [])
        assert Order.objects.get(pk=order.pk).metadata == {}
