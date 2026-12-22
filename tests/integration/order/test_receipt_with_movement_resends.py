"""A receipt with movement rendered and sent again: the PDF follows the
registration, and a resend never loses an undecided earlier send.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from extra_settings.models import Setting

from order.accounting.invoicing import (
    generate_invoice,
)
from order.accounting.movement import (
    ReceiptMovement,
    parcel_left_unregistered,
    unanswered_sends,
)
from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataDuplicateError,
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
    ERROR_DUPLICATE_UID,
    ERROR_NO_ANSWER,
    MarkLookup,
)
from order.enum.status import OrderStatus
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_invoice_to_mydata,
)
from shipping.exceptions import CarrierError
from tests.utils.mydata import (
    LOADING,
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    cod_order,
    issue_receipt_of,
    issued_days_ago,
    listing,
    listing_patch,
    order_notes,
    registered_cod_receipt_in,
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


def _stored_file_exists(invoice) -> bool:
    return invoice.document_file.storage.exists(invoice.document_file.name)


@pytest.mark.usefixtures("dispatch_point")
class TestCodeRabbitSecondReview:
    """CodeRabbit's review of #760 at 0a715e286, and its replies on the
    threads of the review before."""

    def test_a_failed_re_render_keeps_the_row_and_its_file(
        self, django_capture_on_commit_callbacks
    ):

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        assert _stored_file_exists(invoice)

        with (
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=RuntimeError("render failed"),
            ),
            pytest.raises(RuntimeError),
        ):
            generate_invoice(order, force=True)

        invoice.refresh_from_db()
        assert invoice.has_document()
        assert _stored_file_exists(invoice)

    def test_a_failed_write_of_the_new_pdf_leaves_a_row_without_one(
        self, django_capture_on_commit_callbacks
    ):
        """The old file is gone once the new one is written: a write that
        fails must not leave the row naming it, or nothing renders it
        again (``has_document`` would still say yes)."""

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        storage = type(invoice.document_file.storage)

        with (
            patch.object(storage, "_save", side_effect=OSError("disk full")),
            pytest.raises(OSError),
        ):
            generate_invoice(order, force=True)

        invoice.refresh_from_db()
        assert not invoice.has_document()

        regenerated = generate_invoice(order, force=True)
        assert regenerated.has_document()
        assert _stored_file_exists(regenerated)

    def test_the_registration_clears_the_pdf_rendered_before_it(
        self, django_capture_on_commit_callbacks
    ):
        """Between the MARK and its re-render the stored PDF has no MARK:
        nothing may hand it to the customer as the registered receipt."""

        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        before = Invoice.objects.get(pk=invoice.pk)
        assert before.has_document()
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )

        with mydata_enabled(), FakeAade():
            submit_document(Invoice.objects.get(pk=invoice.pk))

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert not invoice.has_document()
        assert not invoice.is_deliverable()
        assert not before.document_file.storage.exists(
            before.document_file.name
        )

    def test_the_registered_pdf_is_rendered_after_the_mark(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            FakeAade(),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert invoice.has_document()
        assert _stored_file_exists(invoice)

    def test_a_render_a_registration_overtook_is_discarded(
        self, django_capture_on_commit_callbacks
    ):
        """It began before the MARK and would print none: the
        registration's own render stores the receipt."""

        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )

        def registered_meanwhile(_context):
            Invoice.objects.filter(pk=invoice.pk).update(
                mydata_mark=400000000000747,
                mydata_status=MyDataStatus.CONFIRMED,
                document_file="",
            )
            return b"%PDF-1.4 without its MARK"

        with patch(
            "order.accounting.receipt_render.render_pdf_bytes",
            side_effect=registered_meanwhile,
        ):
            generate_invoice(order, force=True)

        invoice.refresh_from_db()
        assert not invoice.has_document()

    def test_a_listed_document_without_a_uid_concludes_nothing(
        self, django_capture_on_commit_callbacks
    ):

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        with (
            mydata_enabled(),
            listing_patch(
                return_value=listing(
                    "<invoice><mark>400000000000900</mark></invoice>"
                )
            ),
        ):
            assert look_up_mark(invoice) is MarkLookup.UNKNOWN

    def test_a_recovered_mark_keeps_aade_s_qr_url_and_movement_start(
        self, django_capture_on_commit_callbacks
    ):
        """The row holds a block redated after an ABSENT lookup while an
        earlier send, dated yesterday, was registered: the recovery keeps
        what AADE holds."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        yesterday = timezone.localdate() - timedelta(days=1)
        qr = "https://www1.aade.gr/mydata/qr/747"
        with (
            mydata_enabled(),
            listing_patch(
                return_value=listing(
                    f"<invoice><uid>{invoice.mydata_uid}</uid>"
                    "<mark>400000000000747</mark>"
                    f"<invoiceHeader><dispatchDate>{yesterday.isoformat()}"
                    "</dispatchDate></invoiceHeader>"
                    f"<qrCodeUrl>{qr}</qrCodeUrl></invoice>"
                )
            ),
        ):
            assert look_up_mark(invoice) is MarkLookup.FOUND

        invoice.refresh_from_db()
        assert invoice.mydata_mark == 400000000000747
        assert invoice.mydata_qr_url == qr
        assert ReceiptMovement.from_json(invoice.movement).dispatch_date == (
            yesterday
        )

    def test_a_stamp_landing_during_the_lookup_is_sent(
        self, django_capture_on_commit_callbacks
    ):
        """The parcel left while this retry looked the MARK up: the send
        carries the loss-of-connection indication and its date as issued,
        not a plain resend dated today."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        issued_days_ago(invoice, 1)
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()

        def the_parcel_leaves(**_query):
            Invoice.objects.filter(pk=invoice.pk).update(
                transmission_failed_at=timezone.now()
            )
            return listing()

        with (
            mydata_enabled(),
            FakeAade() as aade,
            listing_patch(side_effect=the_parcel_leaves),
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_invoice_to_mydata(order.id)

        [sent] = aade.receipts
        assert sent.transmission_failure == "3"
        assert f"<dispatchDate>{yesterday}</dispatchDate>".encode() in sent.xml

    def test_a_held_receipt_never_sent_is_sent_when_it_is_credited(
        self, django_capture_on_commit_callbacks
    ):
        """Its worker stopped before the send, and the courier could not
        stop the parcel: released from the hold, it is sent at once."""

        order = cod_order()
        with (
            mydata_enabled(),
            patch(
                "order.accounting.receipt_render.render_pdf_bytes",
                side_effect=RuntimeError("worker stopped"),
            ),
            pytest.raises(RuntimeError),
        ):
            generate_invoice(order)

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierError("voucher on a pickup list"),
            )

        invoice = Invoice.objects.get(order=order)
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_mark is not None
        assert len(aade.receipts) == 1

    def test_a_held_plain_receipt_without_an_answer_is_sent_when_credited(
        self, django_capture_on_commit_callbacks
    ):
        """Its plain send went unanswered, and the courier could not stop
        the parcel: released from the hold, it is in no sweep any more, so
        it is sent at once, its MARK looked up first."""
        order = acs_order()
        invoice, _payload = unanswered_without_movement(order)
        assert invoice.mydata_status == MyDataStatus.SUBMITTED

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierError("voucher on a pickup list"),
            )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_mark is not None
        [sent] = aade.receipts
        assert not sent.is_delivery_note

    def test_a_held_plain_receipt_whose_sender_stopped_is_sent_when_credited(
        self, django_capture_on_commit_callbacks
    ):
        """Its plain send's worker stopped mid-request long ago; the cancel
        that set it aside wrote the row just now. Whether the send still
        runs is read from the send's own start, so it is sent at once."""
        order = acs_order()
        invoice, _payload = unanswered_without_movement(order, stopped=True)
        assert invoice.mydata_status == MyDataStatus.SUBMITTED
        assert invoice.mydata_error_code == ""
        an_hour_ago = timezone.now() - timedelta(hours=1)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_sent_at=an_hour_ago, mydata_send_deadline=an_hour_ago
        )

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                side_effect=CarrierError("voucher on a pickup list"),
            )

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is None
        assert invoice.mydata_mark is not None
        assert len(aade.receipts) == 1

    def test_a_receipt_refused_and_sent_again_plain_keeps_no_block(
        self, django_capture_on_commit_callbacks
    ):
        """AADE refused the receipt with movement for its content, and the
        store cleared its dispatch point before staff sent it again: the
        registered receipt is plain, and so is the row the PDF prints."""

        refusal = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>dispatchDate is before the current "
            b"date</message><code>280</code></error></errors></response>"
            b"</ResponseDoc>"
        )
        order = acs_order()
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=refusal,
            ),
        ):
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
        assert invoice.mydata_status == MyDataStatus.REJECTED
        assert invoice.movement != {}
        Setting.objects.filter(name__in=LOADING).delete()

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_invoice_to_mydata(order.id)

        [sent] = aade.receipts
        assert not sent.is_delivery_note
        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert invoice.movement == {}

    def test_credentials_refused_at_the_lookup_keep_the_send_unanswered(
        self, django_capture_on_commit_callbacks
    ):
        """The lookup before a resend is refused for the store's
        credentials: that says nothing of the document, whose last send
        still has no answer. Staff are told once, the sweep tries again
        every retry delay, and the parcel that leaves meanwhile is stamped
        as one that left while myDATA did not answer."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        refused = MyDataAuthError("subscription key rejected", code="401")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            patch(
                "order.accounting.mydata.client.MyDataClient."
                "request_transmitted_docs",
                side_effect=refused,
            ),
        ):
            for _ in range(2):
                untouched_for_a_while(invoice)
                with django_capture_on_commit_callbacks(execute=True):
                    assert retry_receipts_with_mydata() == 1
        assert aade.sent == []
        invoice.refresh_from_db()
        assert invoice.mydata_error_code == ERROR_NO_ANSWER
        assert invoice.mydata_error_message == refused.message
        assert [
            note for note in order_notes(order) if refused.message in note
        ] == [
            f"myDATA rejected {invoice.invoice_number}: 401 {refused.message}"
        ]

        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        assert parcel_left_unregistered(order.id)

    def test_credentials_refused_on_a_resend_keep_the_earlier_send_undecided(
        self, django_capture_on_commit_callbacks
    ):
        """The first send went unanswered, the lookup could not say whether
        AADE holds it, and the resend was refused for the store's
        credentials. That refusal decides only the resend: the first send
        stays undecided, so the sweep keeps it and its parcel is stamped."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        untouched_for_a_while(invoice)
        first_send = Invoice.objects.get(pk=invoice.pk).mydata_sent_at

        with (
            mydata_enabled(),
            listing_patch(side_effect=MyDataTransportError("timeout")),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since == first_send
        assert unanswered_sends(Invoice.objects.filter(pk=invoice.pk))
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        assert parcel_left_unregistered(order.id)

    def test_a_stopped_send_the_lookup_cannot_decide_stays_undecided(
        self, django_capture_on_commit_callbacks
    ):
        """Its sender stopped mid-request, which records nothing; the
        lookup before the resend cannot decide it, so it is recorded as
        undecided from that send's start before the resend is refused."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        stalled(invoice)
        stopped_send = Invoice.objects.get(pk=invoice.pk).mydata_sent_at

        with (
            mydata_enabled(),
            listing_patch(side_effect=MyDataTransportError("timeout")),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since == stopped_send
        assert unanswered_sends(Invoice.objects.filter(pk=invoice.pk))

    def test_a_lookup_that_finds_nothing_decides_the_earlier_send(
        self, django_capture_on_commit_callbacks
    ):
        """AADE lists nothing under the uid: the unanswered send is decided,
        and a resend refused for the credentials leaves nothing undecided;
        it waits for staff."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            FakeAade(),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since is None
        assert not unanswered_sends(Invoice.objects.filter(pk=invoice.pk))

    def test_an_answered_send_decides_every_earlier_one(
        self, django_capture_on_commit_callbacks
    ):
        """The lookup cannot decide the unanswered send, so it is still
        undecided when the resend goes out; the resend's registration
        decides it."""
        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        assert invoice.mydata_unanswered_since is not None
        untouched_for_a_while(invoice)
        undecided_while_sending = []

        with (
            mydata_enabled(),
            FakeAade() as aade,
            listing_patch(side_effect=MyDataTransportError("timeout")),
        ):

            def registers(xml_bytes):
                undecided_while_sending.append(
                    Invoice.objects.get(pk=invoice.pk).mydata_unanswered_since
                )
                return aade._send(xml_bytes)

            with (
                patch(
                    "order.accounting.mydata.client.MyDataClient.send_invoices",
                    side_effect=registers,
                ),
                django_capture_on_commit_callbacks(execute=True),
            ):
                retry_receipts_with_mydata()

        [undecided] = undecided_while_sending
        assert undecided is not None
        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert invoice.mydata_unanswered_since is None

    def test_a_228_decides_every_earlier_send(
        self, django_capture_on_commit_callbacks
    ):
        """AADE answers the resend with 228, that it holds the document:
        no send of it is undecided, whether or not its MARK can be read
        back yet."""

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        assert invoice.mydata_unanswered_since is not None
        duplicate = (
            b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
            b"<index>1</index><statusCode>ValidationError</statusCode>"
            b"<errors><error><message>duplicate</message><code>228</code>"
            b"</error></errors></response></ResponseDoc>"
        )
        with (
            mydata_enabled(),
            listing_patch(side_effect=MyDataTransportError("timeout")),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=duplicate,
            ),
            pytest.raises(MyDataDuplicateError),
        ):
            submit_document(Invoice.objects.get(pk=invoice.pk))

        invoice.refresh_from_db()
        assert invoice.mydata_error_code == ERROR_DUPLICATE_UID
        assert invoice.mydata_unanswered_since is None

    def test_a_refused_resend_keeps_an_undecided_earlier_send_followed(
        self, django_capture_on_commit_callbacks
    ):
        """The first send went unanswered, the lookup could not decide it,
        and AADE refused the resend for its content: the earlier send may
        still be registered, so the receipt stays followed and its parcel
        is stamped."""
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
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            listing_patch(side_effect=MyDataTransportError("timeout")),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=refusal,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.REJECTED
        assert invoice.mydata_unanswered_since is not None
        assert unanswered_sends(Invoice.objects.filter(pk=invoice.pk))
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        assert parcel_left_unregistered(order.id)

    def test_a_late_answer_never_overwrites_a_newer_send(
        self, django_capture_on_commit_callbacks
    ):
        """Send A's answer is lost after send B began: A is recorded as
        undecided from A's own start, and B, still in flight, keeps its
        outcome and is not stamped."""

        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_unanswered_since=None, mydata_error_code=""
        )
        send_a = Invoice.objects.get(pk=invoice.pk)
        send_b_start = timezone.now()
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_sent_at=send_b_start
        )
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )

        persist_send_error(send_a, code=ERROR_NO_ANSWER, message="timeout")

        invoice.refresh_from_db()
        assert invoice.mydata_sent_at == send_b_start
        assert invoice.mydata_error_code == ""
        assert invoice.mydata_unanswered_since == send_a.mydata_sent_at
        assert invoice.transmission_failed_at is None
        assert not unanswered_sends(Invoice.objects.filter(pk=invoice.pk))

    def test_an_older_lookup_never_clears_a_newer_unanswered_send(
        self, django_capture_on_commit_callbacks
    ):
        """Lookup A finds nothing, but before A claims the row send B
        begins and loses its answer. A's verdict was about the earlier
        send, not B's: B stays undecided, and A looks again."""

        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        # Send A ended long ago, so finding nothing decides it.
        untouched_for_a_while(invoice)
        stale_copy = Invoice.objects.get(pk=invoice.pk)
        send_a_start = stale_copy.mydata_sent_at
        send_b_start = timezone.now()
        verdicts = iter([MarkLookup.ABSENT, MarkLookup.UNKNOWN])
        looked_up = []

        def lookup(_invoice, **_asked_with):
            verdict = next(verdicts)
            looked_up.append(_invoice.mydata_sent_at)
            if verdict is MarkLookup.ABSENT:
                # Send B begins and loses its answer meanwhile.
                Invoice.objects.filter(pk=invoice.pk).update(
                    mydata_sent_at=send_b_start,
                    mydata_send_deadline=send_b_start + timedelta(hours=1),
                    mydata_error_code=ERROR_NO_ANSWER,
                    mydata_unanswered_since=send_b_start,
                )
            return verdict

        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.lookup.look_up_mark",
                side_effect=lookup,
            ),
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataAuthError(
                    "subscription key rejected", code="401"
                ),
            ),
            pytest.raises(MyDataAuthError),
        ):
            submit_document(stale_copy)

        # A looked B up before it sent anything.
        assert looked_up == [send_a_start, send_b_start]
        invoice.refresh_from_db()
        assert invoice.mydata_error_code == "401"
        assert invoice.mydata_unanswered_since == send_b_start
        assert unanswered_sends(Invoice.objects.filter(pk=invoice.pk))
