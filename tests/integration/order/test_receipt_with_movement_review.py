"""Cases a review of the receipt with movement found: holds, lookups,
renders, the sweep and the pickup point.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import override
from kombu.exceptions import OperationalError

from order.accounting.invoicing import (
    _persist_invoice_row,
    generate_invoice,
)
from order.accounting.movement import (
    flag_a_movement_the_receipt_does_not_cover,
    receipt_movement,
)
from order.accounting.mydata.lookup import (
    look_up_mark,
)
from order.accounting.mydata.parser import ResponseRow, TransmittedDoc
from order.accounting.mydata.persistence import (
    persist_recovered_mark,
    persist_success,
)
from order.accounting.mydata.service import (
    submit_document,
)
from order.accounting.mydata.types import (
    ERROR_NO_ANSWER,
    ERROR_PICKUP_POINT_UNKNOWN,
    MarkLookup,
)
from order.accounting.receipt_render import (
    build_context,
)
from order.enum.status import OrderStatus
from order.lifecycle.service import OrderLifecycleService
from order.models.invoice import Invoice, MyDataStatus
from order.tasks.credit_receipts import (
    _credit_receipt_instead,
    settle_canceled_receipt,
)
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_invoice_to_mydata,
)
from order.tasks.receipts import (
    send_invoice_email,
)
from shipping.enum import ShippingKind
from shipping.exceptions import CarrierUnavailableError
from shipping.interfaces import PickupPointUnknown
from shipping_acs.factories import AcsStationFactory
from shipping_boxnow.factories import BoxNowLockerFactory, BoxNowShipmentFactory
from tenant.models import DeferredDispatch
from tests.utils.mydata import (
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    cod_order,
    issue_receipt_of,
    order_notes,
    paid_order,
    registered_cod_receipt,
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


@pytest.mark.usefixtures("dispatch_point")
class TestCodeRabbitReview:
    """CodeRabbit's review of #760 at ae8bacff9."""

    def test_regenerating_a_receipt_keeps_a_cancels_hold(
        self, django_capture_on_commit_callbacks
    ):
        """The regeneration read the row before the cancel set it aside; it
        writes back only what rendering owns."""

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        stale = Invoice.objects.get(pk=invoice.pk)
        Invoice.objects.filter(pk=invoice.pk).update(
            cancel_requested_at=timezone.now()
        )

        _persist_invoice_row(order, stale, issuing=False)

        invoice.refresh_from_db()
        assert invoice.cancel_requested_at is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED

    def test_an_unanswered_plain_receipt_stays_plain(self):
        """Sent without movement (no dispatch point then), it may be
        registered as it was: setting the dispatch point since adds none."""
        invoice = Invoice(
            order=acs_order(),
            movement={},
            mydata_status=MyDataStatus.SUBMITTED,
            mydata_uid="u",
        )

        assert receipt_movement(invoice) is None
        assert receipt_movement(invoice, nothing_registered=True) is None

    def test_a_movement_cannot_start_past_the_days_the_law_allows(self):
        """Redated, or built anew after a refusal, more than five days after
        the receipt was issued: stopped as a BUILD refusal, not sent."""
        order = acs_order()
        issued = timezone.localdate() - timedelta(days=6)
        stored = receipt_movement(Invoice(order=order, movement={}))
        unanswered = Invoice(
            order=order,
            issue_date=issued,
            movement=replace(stored, dispatch_date=issued).as_json(),
            mydata_status=MyDataStatus.SUBMITTED,
        )
        refused = Invoice(
            order=order,
            issue_date=issued,
            movement={},
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="XSD",
        )

        with pytest.raises(ValueError, match="5 days"):
            receipt_movement(unanswered, nothing_registered=True)
        with pytest.raises(ValueError, match="5 days"):
            receipt_movement(refused)
        # Within the window it is redated as before.
        unanswered.issue_date = timezone.localdate() - timedelta(days=5)
        redated = receipt_movement(unanswered, nothing_registered=True)
        assert redated is not None
        assert redated.dispatch_date == timezone.localdate()

    def test_the_sweep_stamps_a_stopped_send_whose_parcel_left(
        self, django_capture_on_commit_callbacks
    ):
        """It went stale only after SHIPPED had looked: the sweep stamps it
        before it sends it again."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        stalled(invoice)

        with (
            mydata_enabled(),
            FakeAade() as aade,
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry_receipts_with_mydata()

        [sent] = aade.receipts
        assert sent.transmission_failure == "3"

    def test_an_answer_that_is_not_a_requested_doc_concludes_nothing(
        self, django_capture_on_commit_callbacks
    ):

        invoice = unanswered_with_movement(
            acs_order(), django_capture_on_commit_callbacks
        )
        with (
            mydata_enabled(),
            patch(
                "order.accounting.mydata.client.MyDataClient."
                "request_transmitted_docs",
                return_value=b"<html><body>Unavailable</body></html>",
            ),
        ):
            assert look_up_mark(invoice) is MarkLookup.UNKNOWN

    def test_the_registered_movement_is_the_one_kept(
        self, django_capture_on_commit_callbacks
    ):
        """Another sender wrote a redated block while this send was with
        AADE; AADE registered this one, so its block is what the row keeps."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        other = dict(invoice.movement, dispatch_date="2099-01-01")
        # The block this send carries, as its claim stored it (a resend
        # after midnight is dated that day): read when the send goes out.
        sent = []

        with mydata_enabled(), FakeAade() as aade:
            answer = aade._send

            def another_sender_writes(xml_bytes):
                sent.append(Invoice.objects.get(pk=invoice.pk).movement)
                Invoice.objects.filter(pk=invoice.pk).update(movement=other)
                return answer(xml_bytes)

            with patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=another_sender_writes,
            ):
                stalled(invoice)
                submit_document(Invoice.objects.get(pk=invoice.pk))

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert [invoice.movement] == sent
        assert invoice.movement != other

    def test_a_canceled_receipt_stays_canceled_when_a_late_answer_lands(
        self, django_capture_on_commit_callbacks
    ):

        _order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_status=MyDataStatus.CANCELED
        )
        stale = Invoice.objects.get(pk=invoice.pk)
        stale.mydata_mark = None

        persist_recovered_mark(
            stale, TransmittedDoc(uid="u", invoice_mark=invoice.mydata_mark)
        )
        persist_success(
            Invoice.objects.get(pk=invoice.pk),
            ResponseRow(
                index=0,
                status_code="Success",
                invoice_mark=invoice.mydata_mark,
            ),
            uid=invoice.mydata_uid,
            issue_date=invoice.issue_date,
        )

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED

    def test_a_held_receipt_never_sent_is_sent_and_canceled(
        self, django_capture_on_commit_callbacks
    ):
        """Its worker stopped before the PDF and the send: nothing reached
        AADE, so the sweep renders and sends it, and its registration
        cancels it in myDATA."""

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
        invoice = Invoice.objects.get(order=order)
        assert invoice.mydata_status == MyDataStatus.NOT_SENT

        with mydata_enabled(), FakeAade() as aade:
            staff_cancel(
                order, django_capture_on_commit_callbacks, return_value=True
            )
            untouched_for_a_while(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                retry_receipts_with_mydata()

        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]
        assert aade.credits == []

    def test_a_waiting_settle_goes_to_the_back_of_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade():
            order, invoice = registered_cod_receipt(
                django_capture_on_commit_callbacks
            )
            staff_cancel(
                order,
                django_capture_on_commit_callbacks,
                settle=False,
                side_effect=CarrierUnavailableError("ACS is down"),
            )
            untouched_for_a_while(invoice)
            with patch(
                "order.tasks.credit_receipts.settle_canceled_receipt.apply_async"
            ):
                assert retry_receipts_with_mydata() == 1
                # Touched: not taken again ahead of newer ones next run.
                assert retry_receipts_with_mydata() == 0

    def test_the_release_emails_a_receipt_registered_meanwhile(
        self, django_capture_on_commit_callbacks
    ):
        """The settle read the receipt before its MARK; the registration saw
        the hold and left the email to the release, which reads the MARK
        as it is now."""

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        Invoice.objects.filter(pk=invoice.pk).update(
            cancel_requested_at=timezone.now()
        )
        before_its_mark = Invoice.objects.get(pk=invoice.pk)
        before_its_mark.mydata_mark = None

        with patch(
            "order.tasks.credit_receipts.tenant_celery.dispatch_on_commit"
        ) as dispatch:
            _credit_receipt_instead(order, before_its_mark, "a reason")

        queued = [call.args[0] for call in dispatch.call_args_list]

        assert send_invoice_email in queued

    def test_an_acs_station_from_another_branch_is_no_address(self):
        """The shipment kept a station of the same area but another branch
        (the code-only fallback): the receipt must not name its address."""
        station = AcsStationFactory(
            external_id="ATH", branch_code="1", postal_code="10434"
        )
        order = acs_order(
            delivery_kind=ShippingKind.PICKUP_POINT,
            station_destination=station,
            station_destination_external_id="ATH",
            station_branch_destination="2",
        )

        with pytest.raises(ValueError, match="not known"):
            receipt_movement(Invoice(order=order, movement={}))

    def test_the_registered_pdf_lists_the_goods_moved(
        self, django_capture_on_commit_callbacks
    ):

        order = acs_order()
        item = order.items.get()
        type(item).objects.filter(pk=item.pk).update(refunded_quantity=1)
        with mydata_enabled(), FakeAade():
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )

        with override("en"):
            html = render_to_string(
                "invoices/invoice.html",
                build_context(order, invoice, invoice.vat_breakdown, {}),
            )

        assert f"{item.product_name} × 1" in html

    def test_a_long_street_is_cut_where_the_movement_is_built(self):
        order = acs_order()
        type(order).objects.filter(pk=order.pk).update(street="Ο" * 200)
        order.refresh_from_db()

        movement = receipt_movement(Invoice(order=order, movement={}))
        assert movement is not None

        assert movement.delivery.street == "Ο" * 150

    def test_the_log_names_what_differs_but_no_address(
        self, django_capture_on_commit_callbacks, caplog
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            issue_receipt_of(order, django_capture_on_commit_callbacks)
            type(order).objects.filter(pk=order.pk).update(street="Πατησίων")
            order.refresh_from_db()
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        [line] = [r for r in caplog.records if "does not cover" in r.message]
        assert "delivery place" in line.message
        assert "Πατησίων" not in line.message

    def test_goods_refunded_before_the_pickup_are_flagged(
        self, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        with mydata_enabled(), FakeAade():
            issue_receipt_of(order, django_capture_on_commit_callbacks)
            item = order.items.get()
            type(item).objects.filter(pk=item.pk).update(refunded_quantity=1)
            with django_capture_on_commit_callbacks(execute=True):
                OrderLifecycleService.update_order_status(
                    order, OrderStatus.SHIPPED
                )

        assert any("goods it declares differ" in n for n in order_notes(order))


@pytest.mark.usefixtures("dispatch_point")
class TestCodeRabbitThirdReview:
    """CodeRabbit's review of #760 at 01f4df945."""

    def test_a_render_a_newer_regeneration_overtook_is_discarded(
        self, django_capture_on_commit_callbacks
    ):
        """Two regenerations share the MARK; the slower one, rendered from
        the older snapshot, must not replace the newer one's PDF."""

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )

        def regenerated_meanwhile(_context):
            row = Invoice.objects.get(pk=invoice.pk)
            row.seller_snapshot = {**row.seller_snapshot, "name": "Renamed"}
            row.document_file.save(
                f"{row.invoice_number}.pdf",
                ContentFile(b"%PDF-1.4 newer"),
                save=False,
            )
            row.save(update_fields=["seller_snapshot", "document_file"])
            return b"%PDF-1.4 older"

        with patch(
            "order.accounting.receipt_render.render_pdf_bytes",
            side_effect=regenerated_meanwhile,
        ):
            generate_invoice(order, force=True)

        invoice.refresh_from_db()
        assert invoice.seller_snapshot["name"] == "Renamed"
        with invoice.document_file.open("rb") as stored:
            assert stored.read() == b"%PDF-1.4 newer"

    def test_a_rebuild_never_declares_a_start_after_the_parcel_left(self):
        """AADE refused it for its content and staff corrected it after the
        pickup: built anew today it would start after the movement did."""
        order = acs_order()
        yesterday = timezone.localdate() - timedelta(days=1)
        type(order).objects.filter(pk=order.pk).update(
            shipped_at=timezone.now() - timedelta(days=1)
        )
        order.refresh_from_db()
        refused = Invoice(
            order=order,
            issue_date=yesterday,
            movement={},
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="BUILD",
        )

        with pytest.raises(ValueError, match="left on"):
            receipt_movement(refused)
        # Sent during a loss of connection, it declares the day it left.
        refused.transmission_failed_at = timezone.now()
        failed_movement = receipt_movement(refused)
        assert failed_movement is not None
        assert failed_movement.dispatch_date == yesterday
        # Left today: built today, as before.
        type(order).objects.filter(pk=order.pk).update(
            shipped_at=timezone.now()
        )
        order.refresh_from_db()
        refused.transmission_failed_at = None
        today_movement = receipt_movement(refused)
        assert today_movement is not None
        assert today_movement.dispatch_date == timezone.localdate()

    def test_a_destination_that_cannot_be_checked_is_flagged(
        self, django_capture_on_commit_callbacks
    ):
        """The new voucher names a pickup point the catalogue lacks: staff
        are told it could not be compared, the receipt is left as it is."""

        order, invoice = registered_cod_receipt_in(
            django_capture_on_commit_callbacks
        )
        with patch(
            "shipping.services.ShippingService.delivery_address",
            side_effect=ValueError("ACS station ATH 99 is not known."),
        ):
            flag_a_movement_the_receipt_does_not_cover(order)

        [note] = [n for n in order_notes(order) if "movement indication" in n]
        assert "address is not known" in note
        assert Invoice.objects.get(pk=invoice.pk).movement == invoice.movement

    def test_a_pdf_that_cannot_be_removed_never_stops_the_registration(
        self, django_capture_on_commit_callbacks
    ):
        """The unregistered PDF is removed after the MARK is committed; a
        storage error there is logged, and the send still renders the
        registered PDF."""
        order = acs_order()
        invoice = unanswered_with_movement(
            order, django_capture_on_commit_callbacks
        )
        assert Invoice.objects.get(pk=invoice.pk).has_document()

        with (
            mydata_enabled(),
            FakeAade(),
            patch(
                "django.core.files.storage.FileSystemStorage.delete",
                side_effect=OSError("read-only file system"),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert send_invoice_to_mydata(order.id) is True

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert invoice.has_document()

    def test_a_held_plain_receipt_without_an_answer_is_sent_again(
        self, django_capture_on_commit_callbacks
    ):
        """Its dispatch point was cleared before its first send, which went
        out plain and unanswered; its order was canceled before the pickup.
        Its cancel waits for a MARK, so the sweep sends it again."""
        order = acs_order()
        invoice, payload = unanswered_without_movement(order)
        assert b"<isDeliveryNote>true</isDeliveryNote>" not in payload
        assert invoice.movement == {}
        assert invoice.mydata_error_code == ERROR_NO_ANSWER
        Invoice.objects.filter(pk=invoice.pk).update(
            cancel_requested_at=timezone.now()
        )
        untouched_for_a_while(invoice)

        with (
            mydata_enabled(),
            patch.object(send_invoice_to_mydata, "apply_async") as sent,
            patch.object(settle_canceled_receipt, "apply_async") as settled,
        ):
            assert retry_receipts_with_mydata() == 1

        sent.assert_called_once()
        assert sent.call_args.kwargs["args"] == [order.id]
        settled.assert_not_called()
        assert Invoice.objects.get(pk=invoice.pk).transmission_failed_at is None

    def test_a_broker_that_is_down_never_stops_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        """Each settle it cannot publish is kept for later, and the sweep
        goes on to the next instead of stopping at the first."""

        held = []
        with mydata_enabled(), FakeAade():
            for _ in range(2):
                _order, invoice = registered_cod_receipt(
                    django_capture_on_commit_callbacks
                )
                Invoice.objects.filter(pk=invoice.pk).update(
                    cancel_requested_at=timezone.now()
                )
                untouched_for_a_while(invoice)
                held.append(invoice.order_id)

        with (
            mydata_enabled(),
            patch.object(
                settle_canceled_receipt,
                "apply_async",
                side_effect=OperationalError("broker unreachable"),
            ),
        ):
            assert retry_receipts_with_mydata() == 2

        kept = DeferredDispatch.objects.filter(
            task_name=settle_canceled_receipt.name
        )
        assert sorted(row.args[0] for row in kept) == sorted(held)

    def test_a_station_the_catalogue_adds_later_is_found(self):
        """Checkout kept the code-only fallback row; once a sync adds the
        exact station ACS books, the receipt names it."""
        fallback = AcsStationFactory(
            external_id="ATH", branch_code="1", postal_code="10434"
        )
        order = acs_order(
            delivery_kind=ShippingKind.PICKUP_POINT,
            station_destination=fallback,
            station_destination_external_id="ATH",
            station_branch_destination="2",
        )
        with pytest.raises(PickupPointUnknown):
            receipt_movement(Invoice(order=order, movement={}))

        AcsStationFactory(
            external_id="ATH",
            branch_code="2",
            address_line_1="Πατησίων 2",
            postal_code="11257",
            city="Αθήνα",
        )

        movement = receipt_movement(Invoice(order=order, movement={}))
        assert movement is not None
        assert movement.delivery.postal_code == "11257"

    def test_a_booking_without_a_branch_names_no_station_of_its_area(self):
        """ACS booked only the area: the first locker of that area is not
        the place the parcel goes."""
        locker = AcsStationFactory(
            external_id="ATH", branch_code="1", postal_code="10434"
        )
        order = acs_order(
            delivery_kind=ShippingKind.PICKUP_POINT,
            station_destination=locker,
            station_destination_external_id="ATH",
            station_branch_destination="",
        )

        with pytest.raises(PickupPointUnknown):
            receipt_movement(Invoice(order=order, movement={}))

    def test_a_receipt_for_an_unknown_locker_is_built_again_by_the_sweep(
        self, django_capture_on_commit_callbacks
    ):
        """Refused before sending, noted once; the sweep builds it again
        until BOX NOW's catalogue holds the locker, and then it is sent."""
        order = paid_order("boxnow")
        BoxNowShipmentFactory(
            order=order, locker_external_id="apm-748", parcel_id="9200000748"
        )

        with mydata_enabled(), FakeAade() as aade:
            invoice = issue_receipt_of(
                order, django_capture_on_commit_callbacks
            )
            assert invoice.mydata_error_code == ERROR_PICKUP_POINT_UNKNOWN
            untouched_for_a_while(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                assert retry_receipts_with_mydata() == 1
            refused = [n for n in order_notes(order) if "myDATA rejected" in n]
            assert len(refused) == 1

            BoxNowLockerFactory(
                external_id="apm-748",
                address_line_1="ΛΕΩΦΟΡΟΣ ΚΗΦΙΣΙΑΣ 155",
                address_line_2="ΑΘΗΝΑ",
                postal_code="14661",
            )
            untouched_for_a_while(invoice)
            with django_capture_on_commit_callbacks(execute=True):
                assert retry_receipts_with_mydata() == 1

        invoice.refresh_from_db()
        assert invoice.mydata_mark is not None
        [sent] = aade.receipts
        assert sent.is_delivery_note
