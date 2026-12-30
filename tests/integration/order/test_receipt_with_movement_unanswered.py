"""A receipt with movement myDATA does not answer for: the loss of
connection, sends left without an answer, and what lands between two steps.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone

from order.accounting.invoicing import (
    generate_invoice,
)
from order.accounting.movement import (
    parcel_left_unregistered,
    unanswered_sends,
)
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataTransportError,
)
from order.accounting.mydata.service import (
    submit_document,
)
from order.accounting.mydata.types import (
    ERROR_NO_ANSWER,
    MarkLookup,
)
from order.accounting.receipt_rules import (
    ReceiptNotIssuable,
)
from order.enum.status import OrderStatus
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import OrderLifecycleService
from order.models import RetailCredit
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.tasks.credit_receipts import (
    issue_pending_credits,
    settle_canceled_receipt,
)
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_invoice_to_mydata,
)
from order.tasks.receipts import (
    send_invoice_email,
)
from tests.utils.concurrency import in_thread, wait_for_a_blocked_backend
from tests.utils.mydata import (
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    cod_order,
    deferred_on_commit,
    emailed,
    issue_receipt_of,
    issued_days_ago,
    registered_cod_receipt,
    staff_cancel,
    stalled,
    unanswered_with_movement,
    untouched_for_a_while,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint"),
]


@pytest.mark.usefixtures("dispatch_point")
class TestWhenMyDataDoesNotAnswer:
    def test_one_unanswered_send_is_no_loss_of_connection(
        self, django_capture_on_commit_callbacks
    ):
        """While the parcel is with the store the receipt is only a send
        that went unanswered: no indication is stamped on it."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )

        assert invoice.invoice_number
        assert invoice.mydata_mark is None
        assert invoice.transmission_failed_at is None
        assert invoice.mydata_status == MyDataStatus.SUBMITTED
        assert invoice.mydata_error_code == ERROR_NO_ANSWER

    def test_the_sweep_sends_it_again_plainly_while_the_parcel_is_here(
        self, django_capture_on_commit_callbacks
    ):
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        issued = invoice.movement
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            queued = retry_receipts_with_mydata()

        assert queued == 1
        [sent] = aade.receipts
        assert sent.transmission_failure is None
        assert sent.is_delivery_note
        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert invoice.movement == issued

    def test_once_the_parcel_leaves_unregistered_every_send_says_so(
        self, django_capture_on_commit_callbacks
    ):
        """Α.1233/2026 annex §12.1: its movement started during the loss
        of connection, so from the moment the parcel leaves, every
        transmission carries ``transmissionFailure`` 3."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        invoice.refresh_from_db()
        assert invoice.transmission_failed_at is not None
        # Sent at once, with the indication.
        [sent] = aade.receipts
        assert sent.transmission_failure == "3"
        assert invoice.mydata_mark is not None

    def test_a_send_unanswered_after_the_parcel_left_is_stamped_too(
        self, django_capture_on_commit_callbacks
    ):
        """The parcel leaves while the first send is in flight (SHIPPED finds
        nothing unanswered yet), and that send then goes unanswered:
        whichever of the two comes second stamps the receipt."""
        order = acs_order()

        def ships_then_goes_unanswered(xml_bytes):
            # Only SHIPPED here: what it would send is not under test.
            with (
                patch("order.signals.handlers.send_invoice_to_mydata"),
                patch("order.signals.handlers.generate_order_invoice"),
                django_capture_on_commit_callbacks(execute=True),
            ):
                OrderLifecycleService.update_order_status(
                    type(order).objects.get(pk=order.pk), OrderStatus.SHIPPED
                )
            raise MyDataTransportError("connection refused")

        with (
            mydata_enabled(),
            FakeAade(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=ships_then_goes_unanswered,
            ),
            patch.object(send_invoice_to_mydata, "max_retries", 0),
        ):
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        assert invoice.mydata_error_code == ERROR_NO_ANSWER
        assert invoice.transmission_failed_at is not None

    def test_a_resend_finds_the_mark_of_a_send_that_registered(
        self, django_capture_on_commit_callbacks
    ):
        """The unanswered send reached AADE after all: its MARK is looked up
        before anything is sent again."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            aade.registered[invoice.mydata_uid] = 400000000000777
            retry_receipts_with_mydata()

        assert aade.sent == []
        invoice.refresh_from_db()
        assert invoice.mydata_mark == 400000000000777

    def test_the_sweep_leaves_a_receipt_just_tried_and_a_refused_one(
        self, django_capture_on_commit_callbacks
    ):
        just_tried = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        refused = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        # Refused when it was sent: no send of it is left undecided.
        Invoice.objects.filter(pk=refused.pk).update(
            mydata_status=MyDataStatus.REJECTED,
            mydata_unanswered_since=None,
            updated_at=timezone.now() - timedelta(hours=1),
        )

        with mydata_enabled(), FakeAade() as aade:
            assert retry_receipts_with_mydata() == 0

        assert aade.sent == []
        just_tried.refresh_from_db()
        assert just_tried.mydata_mark is None

    def test_a_refusal_is_no_loss_of_connection(
        self, django_capture_on_commit_callbacks
    ):
        refusal = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>bad</message><code>101</code></error>"
            b"</errors></response></ResponseDoc>"
        )

        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=refusal,
            ),
        ):
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )

        assert invoice.mydata_status == MyDataStatus.REJECTED
        assert invoice.transmission_failed_at is None


@pytest.mark.usefixtures("dispatch_point")
class TestASendWithNoAnswerOnRecord:
    """Stand-in review of #760: every way a send can end without an answer
    is found again, and a resend on a later day carries a date AADE takes."""

    def test_an_unreadable_answer_is_no_answer(
        self, django_capture_on_commit_callbacks
    ):
        """An HTTP 200 with an empty body says nothing of the document: it is
        recorded unanswered and retried, not a crash."""
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=b"",
            ),
            patch.object(send_invoice_to_mydata, "max_retries", 0),
        ):
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )

        assert invoice.mydata_status == MyDataStatus.SUBMITTED
        assert invoice.mydata_error_code == ERROR_NO_ANSWER

    def test_a_send_whose_worker_stopped_is_sent_again(
        self, django_capture_on_commit_callbacks
    ):
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        stalled(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        assert len(aade.receipts) == 1
        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None

    def test_one_in_flight_now_is_left_to_its_sender(
        self, django_capture_on_commit_callbacks
    ):
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(mydata_error_code="")

        assert not unanswered_sends(Invoice.objects.filter(pk=invoice.pk))

    def test_refused_credentials_wait_for_staff(
        self, django_capture_on_commit_callbacks
    ):
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "AADE rejected credentials (401)", code="401"
                ),
            ),
        ):
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )
        assert invoice.mydata_error_code == "401"
        untouched_for_a_while(invoice)

        with mydata_enabled(), FakeAade() as aade:
            assert retry_receipts_with_mydata() == 0

        assert aade.sent == []

    def test_the_parcel_leaving_after_a_stopped_send_stamps_it(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        stalled(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )

        [sent] = aade.receipts
        assert sent.transmission_failure == "3"

    def test_a_canceled_orders_receipt_whose_sender_stopped_is_canceled(
        self, django_capture_on_commit_callbacks
    ):
        """Never answered, never registered, set aside by the cancel: the
        sweep sends it, and its registration cancels it in myDATA."""
        order = cod_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        stalled(invoice)
        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )
            stalled(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                retry_receipts_with_mydata()

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_a_plain_resend_on_a_later_day_is_dated_today(
        self, django_capture_on_commit_callbacks
    ):
        """AADE refuses a dispatchDate before the current date (error 280):
        once it says it holds nothing under the uid, the resend is dated
        today, its addresses as issued."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        issued = invoice.movement
        uid = invoice.mydata_uid
        issued_days_ago(invoice, 1)
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry_receipts_with_mydata()

        [sent] = aade.receipts
        today = timezone.localdate().isoformat()
        assert f"<dispatchDate>{today}</dispatchDate>".encode() in sent.xml
        invoice.refresh_from_db()
        assert invoice.movement == issued
        # The start of the movement is no part of the uid: the resend is
        # the same document, which AADE answers with 228 if it holds it.
        assert invoice.mydata_uid == uid

    def test_not_when_aade_could_not_say_whether_it_holds_it(
        self, django_capture_on_commit_callbacks
    ):
        """A registered document keeps the date AADE has: without an answer
        to the lookup, the resend goes as issued (228 finds it if it is)."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        issued_days_ago(invoice, 1)
        untouched_for_a_while(invoice)
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch(
                "order.accounting.mydata.client.MyDataClient."
                "request_transmitted_docs",
                side_effect=MyDataTransportError("timeout"),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry_receipts_with_mydata()

        [sent] = aade.receipts
        assert f"<dispatchDate>{yesterday}</dispatchDate>".encode() in sent.xml


@pytest.mark.usefixtures("dispatch_point")
class TestWhatHappensBetweenTwoSteps:
    """Second independent review of #760: what another worker can see or do
    between two steps of a cancel, a send or an issue."""

    def test_the_cancel_sets_the_receipt_aside_before_it_commits(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        """No credit can be created for it, and no email sent, between the
        cancel and its commit hooks: the hold is in the cancel itself."""

        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            with (
                patch("django.db.transaction.on_commit", deferred_on_commit),
                django_capture_on_commit_callbacks(execute=False),
                patch(
                    "shipping.services.ShippingService.cancel_shipment",
                    return_value=True,
                ),
            ):
                OrderCancellation.cancel_order(
                    order, "changed my mind", customer_initiated=False
                )
                invoice.refresh_from_db()
                assert invoice.cancel_requested_at is not None
                # Another worker runs the credit and email tasks now.
                issue_pending_credits(order.id)
                send_invoice_email(order.id)

        assert not RetailCredit.objects.filter(order=order).exists()
        assert aade.credits == []
        assert not emailed(mailoutbox, invoice)

    def test_a_receipt_not_for_the_customer_is_never_emailed(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        """The email task reads the receipt when it runs: a movement receipt
        whose parcel has not left is not sent, whoever queued the email."""

        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )
            send_invoice_email(invoice.order_id)

        assert not emailed(mailoutbox, invoice)

    def test_shipped_while_the_mark_was_stored_it_is_still_emailed(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        """SHIPPED commits, and its handler runs, while AADE is registering
        the receipt: the handler finds no MARK yet, so the send reads the
        order again after storing the MARK, and emails."""
        order = acs_order()

        with mydata_enabled(), FakeAade() as aade:
            answer = aade._send

            def ships_while_aade_registers(xml_bytes):
                # SHIPPED's own resend of the unregistered receipt would
                # overlap this one (AADE answers it with 228); not under
                # test here.
                with (
                    patch("order.signals.handlers.generate_order_invoice"),
                    django_capture_on_commit_callbacks(execute=True),
                ):
                    OrderLifecycleService.update_order_status(
                        type(order).objects.get(pk=order.pk),
                        OrderStatus.SHIPPED,
                    )
                return answer(xml_bytes)

            with patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=ships_while_aade_registers,
            ):
                invoice = issue_receipt_of(
                    order, django_capture_on_commit_callbacks
                )

        assert invoice.mydata_mark is not None
        assert emailed(mailoutbox, invoice)

    def test_one_canceled_as_issued_in_error_is_not_emailed_at_shipped(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_status=MyDataStatus.CANCELED
            )
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        assert not emailed(mailoutbox, invoice)

    def test_an_order_canceled_since_it_was_read_gets_no_receipt(self):
        """The issuing task read the order before the cancel committed; the
        locked row decides."""

        order = acs_order()
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED
        )

        with mydata_enabled(), pytest.raises(ReceiptNotIssuable):
            generate_invoice(order)

        assert not Invoice.objects.filter(order=order).exists()

    def test_a_sender_never_demotes_a_receipt_another_registered(
        self, django_capture_on_commit_callbacks
    ):
        """A late retry holding the row as it was before the MARK: it sends
        nothing, and the registered row stays as it is."""

        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                acs_order(), django_capture_on_commit_callbacks
            )
            stale = Invoice.objects.get(pk=invoice.pk)
            stale.mydata_mark = None
            stale.mydata_status = MyDataStatus.SUBMITTED

            row = submit_document(stale)

        assert row is not None
        assert row.invoice_mark == invoice.mydata_mark
        assert len(aade.receipts) == 1
        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.mydata_mark == row.invoice_mark

    def test_a_228_after_another_sender_registered_it_is_no_refusal(
        self, django_capture_on_commit_callbacks
    ):
        """Two senders in flight: the other registers it while this one
        waits, and AADE answers this one with error 228."""

        order = acs_order()
        with mydata_enabled(), FakeAade():
            invoice = unanswered_with_movement(
                order, django_capture_on_commit_callbacks
            )
        duplicate = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>duplicate</message><code>228</code>"
            b"</error></errors></response></ResponseDoc>"
        )

        def the_other_sender_registers_it(xml_bytes):
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_status=MyDataStatus.CONFIRMED,
                mydata_mark=400000000000999,
            )
            return duplicate

        stalled(invoice)
        invoice.refresh_from_db()
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=the_other_sender_registers_it,
            ),
            # AADE cannot say whether it holds it, before the send or after.
            patch(
                "order.accounting.mydata.lookup.look_up_mark",
                return_value=MarkLookup.UNKNOWN,
            ),
        ):
            row = submit_document(invoice)

        assert row is not None
        assert row.invoice_mark == 400000000000999
        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.mydata_error_code == ""

    def test_two_settles_of_one_receipt_send_one_cancel(
        self, django_capture_on_commit_callbacks
    ):
        """A second settle while the first waits for AADE (the sweep, the
        courier's answer) returns at once: one CancelInvoice, and no
        "already canceled" error left on the receipt."""
        with mydata_enabled(), FakeAade() as aade:
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                return_value=True,
            )
            answer = aade._cancel
            second = []

            def cancel_while_another_settles(mark, **kwargs):
                if not second:
                    second.append(settle_canceled_receipt(order.id))
                return answer(mark, **kwargs)

            with (
                patch(
                    "order.accounting.mydata.client.MyDataClient."
                    "cancel_invoice",
                    side_effect=cancel_while_another_settles,
                ) as cancel,
                django_capture_on_commit_callbacks(execute=True),
            ):
                assert settle_canceled_receipt(order.id) == "canceled"

        assert second == ["settling_elsewhere"]
        assert cancel.call_count == 1
        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert invoice.mydata_error_message == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("dispatch_point")
class TestTheStampBesideAClaim:
    """The stamp and a claim of a send meet on the receipt's row lock."""

    def test_a_send_claimed_while_the_stamp_waited_is_not_stamped(
        self, django_capture_on_commit_callbacks
    ):
        """The sender stopped long ago and the parcel left. A claim of a
        new send holds the receipt while SHIPPED comes to stamp it: the
        stamp waits for the lock, then finds that send in flight and
        stamps nothing, so the row never says a send AADE may register
        without the indication carried it."""
        wait = 10
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        stalled(invoice)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        claimed = threading.Event()
        go_on = threading.Event()
        failures: list[BaseException] = []
        stamped: list[bool] = []

        def claim() -> None:
            with transaction.atomic():
                Invoice.objects.select_for_update().get(pk=invoice.pk)
                now = timezone.now()
                Invoice.objects.filter(pk=invoice.pk).update(
                    mydata_sent_at=now,
                    mydata_send_deadline=now + timedelta(hours=1),
                    mydata_error_code="",
                )
                claimed.set()
                assert go_on.wait(wait)

        claiming = in_thread(claim, failures)
        assert claimed.wait(wait)
        stamping = in_thread(
            lambda: stamped.append(parcel_left_unregistered(order.id)),
            failures,
        )
        wait_for_a_blocked_backend(wait)
        go_on.set()
        claiming.finish(wait)
        stamping.finish(wait)

        assert failures == []
        assert stamped == [False]
        assert Invoice.objects.get(pk=invoice.pk).transmission_failed_at is None
