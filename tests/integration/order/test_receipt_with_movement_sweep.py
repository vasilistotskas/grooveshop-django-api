"""Sends of a receipt with movement that may still be running, and the
order the sweep takes them up in.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db.models import F
from django.utils import timezone
from extra_settings.models import Setting

from order.accounting.movement import (
    parcel_left_unregistered,
    unanswered_sends,
)
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataSendInFlight,
    MyDataTransportError,
)
from order.accounting.mydata.lookup import (
    look_up_mark,
)
from order.accounting.mydata.persistence import (
    persist_send_error,
)
from order.accounting.mydata.service import (
    submit_document,
)
from order.accounting.mydata.types import (
    ERROR_NO_ANSWER,
    MarkLookup,
)
from order.enum.status import OrderStatus
from order.models import RetailCredit
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_credit_to_mydata,
    send_invoice_to_mydata,
)
from shipping.exceptions import CarrierError, CarrierUnavailableError
from tests.utils.mydata import (
    ISSUER_VAT,
    LOADING,
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    listing_patch,
    registered_cod_receipt,
    staff_cancel,
    stalled,
    unanswered_with_movement,
    unanswered_without_movement,
    untouched_for_a_while,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("no_weasyprint"),
]


@pytest.mark.usefixtures("dispatch_point")
class TestCodeRabbitSecondReview:
    """CodeRabbit's review of #760 at 0a715e286, and its replies on the
    threads of the review before."""

    def test_a_released_plain_receipt_still_sending_is_swept_later(
        self, django_capture_on_commit_callbacks
    ):
        """Its plain send's worker stopped a minute before the courier
        refused the cancel: still in flight as far as anyone can tell, so
        the release sends nothing, and the sweep takes it up once the send
        is stale."""
        order = acs_order()
        invoice, _payload = unanswered_without_movement(order, stopped=True)

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierError("voucher on a pickup list"),
            )
        assert aade.sent == []
        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_mark is None

        a_while_ago = timezone.now() - timedelta(hours=1)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_sent_at=a_while_ago,
            mydata_send_deadline=a_while_ago,
            updated_at=a_while_ago,
        )
        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        [sent] = aade.receipts
        assert not sent.is_delivery_note

    def test_finding_nothing_within_a_sends_window_decides_nothing(
        self, django_capture_on_commit_callbacks
    ):
        """The unanswered send began a moment ago: it may still register
        after AADE's listing is read, so a listing without it does not
        decide it, and a resend refused for the credentials leaves it
        undecided."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        with (
            mydata_enabled(),
            FakeAade(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            pytest.raises(MyDataAuthError),
        ):
            submit_document(Invoice.objects.get(pk=invoice.pk))

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since is not None

    def test_a_refused_resend_never_replaces_the_issued_block_while_undecided(
        self, django_capture_on_commit_callbacks
    ):
        """AADE refused a resend for its past date (280) while the first
        send is undecided, and the store cleared its dispatch point since:
        the next resend is still the document as issued, never a new or a
        plain one, until a lookup decides the first send."""

        refusal = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>dispatchDate is before the current "
            b"date</message><code>280</code></error></errors></response>"
            b"</ResponseDoc>"
        )
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        issued = invoice.movement
        untouched_for_a_while(invoice)
        undecided = listing_patch(side_effect=MyDataTransportError("timeout"))
        with (
            mydata_enabled(),
            undecided,
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=refusal,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry_receipts_with_mydata()
        assert (
            Invoice.objects.get(pk=invoice.pk).mydata_status
            == MyDataStatus.REJECTED
        )
        Setting.objects.filter(name__in=LOADING).delete()

        with (
            mydata_enabled(),
            FakeAade() as aade,
            listing_patch(side_effect=MyDataTransportError("timeout")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_invoice_to_mydata(order.id)

        [sent] = aade.receipts
        assert sent.is_delivery_note
        invoice.refresh_from_db()
        assert invoice.movement == issued

    def test_a_late_lost_answer_stamps_a_parcel_that_left_after_the_others(
        self, django_capture_on_commit_callbacks
    ):
        """Send B was refused for the credentials and the parcel left; then
        send A's answer is lost. A is undecided and no send is in flight, so
        the receipt is stamped even though B owns the row's outcome."""

        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        send_a = Invoice.objects.get(pk=invoice.pk)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_sent_at=timezone.now(),
            mydata_error_code="401",
            mydata_unanswered_since=None,
        )
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )

        persist_send_error(send_a, code=ERROR_NO_ANSWER, message="timeout")

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since == send_a.mydata_sent_at
        assert invoice.transmission_failed_at is not None

    def test_the_lookup_asks_with_the_resends_configuration(
        self, django_capture_on_commit_callbacks
    ):
        """One AADE environment and seller VAT per attempt: the lookup
        before the resend is asked with the ones the resend goes with."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        with (
            mydata_enabled() as config,
            FakeAade(),
            patch(
                "order.accounting.mydata.lookup.look_up_mark",
                wraps=look_up_mark,
            ) as lookup,
        ):
            submit_document(Invoice.objects.get(pk=invoice.pk))

        assert lookup.call_args.kwargs == {
            "config": config,
            "issuer_vat": ISSUER_VAT,
        }

    def test_a_receipt_whose_pdf_keeps_failing_goes_to_the_back(
        self, django_capture_on_commit_callbacks
    ):
        """Its send is skipped while its PDF cannot be rendered; the render
        attempt writes the row again, so it goes to the back of the sweep
        instead of holding a place in every batch."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(document_file="")
        untouched_for_a_while(invoice)
        before = Invoice.objects.get(pk=invoice.pk).updated_at

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=RuntimeError("renderer down"),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        assert aade.sent == []
        assert Invoice.objects.get(pk=invoice.pk).updated_at > before

    def test_a_send_keeps_the_deadline_it_was_claimed_with(
        self, django_capture_on_commit_callbacks
    ):
        """The send began 17 minutes ago under a long timeout that gave it
        until 38 minutes from now; the store's timeout is shorter now. Its
        own deadline still holds: a listing without it decides nothing, and
        a resend never moves the deadline back."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        claimed_until = timezone.now() + timedelta(minutes=38)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_sent_at=timezone.now() - timedelta(minutes=17),
            mydata_send_deadline=claimed_until,
        )
        with (
            mydata_enabled(),
            FakeAade(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            pytest.raises(MyDataAuthError),
        ):
            submit_document(Invoice.objects.get(pk=invoice.pk))

        invoice.refresh_from_db()
        assert invoice.mydata_unanswered_since is not None
        assert invoice.mydata_send_deadline == claimed_until

    def test_no_send_goes_over_one_still_running(
        self, django_capture_on_commit_callbacks
    ):
        """Another worker claimed the receipt a moment ago and its send has
        no answer yet: nothing is sent over it before its deadline."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(mydata_error_code="")
        running = Invoice.objects.get(pk=invoice.pk)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            pytest.raises(MyDataSendInFlight),
        ):
            submit_document(running)

        assert aade.sent == []
        assert (
            Invoice.objects.get(pk=invoice.pk).mydata_sent_at
            == running.mydata_sent_at
        )

    def test_a_send_begun_while_this_one_looked_is_not_sent_over(
        self, django_capture_on_commit_callbacks
    ):
        """Another worker claims the receipt while this one looks its MARK
        up: this one reads the row again and sends nothing over the send
        still running."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        untouched_for_a_while(invoice)
        copy = Invoice.objects.get(pk=invoice.pk)
        other_send = timezone.now()

        def another_worker_claims(_invoice, **_asked_with):
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_sent_at=other_send,
                mydata_send_deadline=other_send + timedelta(hours=1),
                mydata_error_code="",
            )
            return MarkLookup.UNKNOWN

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch(
                "order.accounting.mydata.lookup.look_up_mark",
                side_effect=another_worker_claims,
            ),
            pytest.raises(MyDataSendInFlight),
        ):
            submit_document(copy)

        assert aade.sent == []
        assert Invoice.objects.get(pk=invoice.pk).mydata_sent_at == other_send

    def test_a_credit_whose_sender_stopped_is_sent_again_by_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        """The worker sending a credit document stopped mid-request: its
        retries would all end before the send's deadline, so the sweep
        takes it up once the deadline passed, as it does a receipt."""

        with mydata_enabled(), FakeAade():
            order, _invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            with patch.object(send_credit_to_mydata, "apply_async"):
                staff_cancel(
                    order,
                    django_capture_on_commit_callbacks,
                    side_effect=CarrierError("voucher on a pickup list"),
                )
        credit = RetailCredit.objects.get(order=order)
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=RuntimeError("worker stopped"),
            ),
            pytest.raises(RuntimeError),
        ):
            send_credit_to_mydata(credit.pk)
        credit.refresh_from_db()
        assert credit.mydata_status == MyDataStatus.SUBMITTED
        assert credit.mydata_error_code == ""
        a_while_ago = timezone.now() - timedelta(hours=1)
        RetailCredit.objects.filter(pk=credit.pk).update(
            mydata_sent_at=a_while_ago,
            mydata_send_deadline=a_while_ago,
            updated_at=a_while_ago,
        )

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        credit.refresh_from_db()
        assert credit.mydata_mark is not None
        assert len(aade.credits) == 1

    def test_a_document_built_over_a_live_send_is_not_refused_over_it(
        self, django_capture_on_commit_callbacks
    ):
        """Another worker's send is still running when this sender's build
        fails: recording that refusal would end the guard on the live send,
        so nothing is written, and the task leaves it to the sweep."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(mydata_error_code="")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch(
                "order.accounting.mydata.service._build_document",
                side_effect=ValueError("pickup point left the catalogue"),
            ),
        ):
            assert send_invoice_to_mydata(invoice.order_id) is False

        assert aade.sent == []
        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.SUBMITTED
        assert invoice.mydata_error_code == ""
        assert invoice.mydata_unanswered_since is not None
        assert not unanswered_sends(Invoice.objects.filter(pk=invoice.pk))

    def test_a_send_over_a_live_one_spends_no_retries(
        self, django_capture_on_commit_callbacks
    ):
        """The task finds another send of the receipt still running: its
        retries would all end inside that send's deadline, so it stops at
        once and the sweep takes the receipt up later."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(mydata_error_code="")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch.object(send_invoice_to_mydata, "retry") as retried,
        ):
            assert send_invoice_to_mydata(invoice.order_id) is False

        retried.assert_not_called()
        assert aade.sent == []

    def test_a_resend_by_hand_carries_the_stamp_for_a_parcel_that_left(
        self, django_capture_on_commit_callbacks
    ):
        """The sender stopped mid-request, and the parcel left while that
        send was still in flight, so SHIPPED could not stamp it. Staff send
        it again once the send's deadline passed, before the sweep: the
        claim stamps it, and the document goes with the indication."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_error_code="", mydata_unanswered_since=None
        )
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        assert not parcel_left_unregistered(order.id)
        stalled(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            listing_patch(side_effect=MyDataTransportError("timeout")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert send_invoice_to_mydata(order.id) is True

        [sent] = aade.receipts
        assert sent.transmission_failure == "3"
        invoice.refresh_from_db()
        assert invoice.transmission_failed_at is not None

    def test_the_sweep_takes_the_least_recently_touched_first(
        self, django_capture_on_commit_callbacks, settings
    ):
        settings.MYDATA_RETRY_SWEEP_BATCH = 1
        first = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        second = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=first.pk).update(
            updated_at=timezone.now() - timedelta(hours=1)
        )
        Invoice.objects.filter(pk=second.pk).update(
            updated_at=timezone.now() - timedelta(hours=2)
        )

        with (
            mydata_enabled(),
            patch(
                "order.tasks.mydata.send_invoice_to_mydata.apply_async"
            ) as send,
        ):
            assert retry_receipts_with_mydata() == 1

        send.assert_called_once()
        assert send.call_args.kwargs["args"] == [second.order_id]

    def test_waiting_settles_take_turns_across_the_cooldown(
        self, django_capture_on_commit_callbacks, settings
    ):
        """A batch of one: each run takes the receipt touched longest ago,
        so the one taken last time waits behind the other."""
        settings.MYDATA_RETRY_SWEEP_BATCH = 1
        held = []
        with mydata_enabled(), FakeAade():
            for _ in range(2):
                order, invoice = registered_cod_receipt(
                    django_capture_on_commit_callbacks
                )
                staff_cancel(
                    order,
                    django_capture_on_commit_callbacks,
                    settle=False,
                    side_effect=CarrierUnavailableError("ACS is down"),
                )
                held.append(invoice)
            first, second = held
            Invoice.objects.filter(pk=second.pk).update(
                updated_at=timezone.now() - timedelta(hours=2)
            )
            taken = []
            with patch(
                "order.tasks.credit_receipts.settle_canceled_receipt.apply_async"
            ) as settle:
                for _ in range(3):
                    Invoice.objects.filter(pk=first.pk).update(
                        updated_at=F("updated_at") - timedelta(hours=1)
                    )
                    Invoice.objects.filter(pk=second.pk).update(
                        updated_at=F("updated_at") - timedelta(hours=1)
                    )
                    retry_receipts_with_mydata()
                    taken.append(settle.call_args.kwargs["args"][0])

        assert taken == [second.order_id, first.order_id, second.order_id]
