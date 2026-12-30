"""The return receipt of a parcel that came back undelivered (#1103).

From 1 January 2027 (Α.1122/2024 art. 4 par. 5, phase B1) a store whose
receipt AADE registered with movement indication owes it a quantity receipt
(10.2, purpose 6) for a parcel that comes back undelivered, linked to the
receipt's MARK, and closes the movement with ``ConfirmDeliveryReturn``. It is
issued once per parcel, whoever reports the return, and apart from the credit
document (11.4), which stays the money side.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone
from extra_settings.models import Setting

from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataTransportError,
)
from order.accounting.return_documents import create_return_receipt
from order.enum.status import OrderStatus
from order.lifecycle.service import OrderLifecycleService
from order.models import (
    Invoice,
    Order,
    RetailCredit,
    ReturnCounter,
    ReturnReceipt,
)
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.tasks.mydata import (
    retry_receipts_with_mydata,
    send_invoice_to_mydata,
)
from order.tasks.periodic import finish_pending_shipment_cancels
from order.tasks.returns import (
    close_returned_movement,
    issue_return_receipt,
    send_return_receipt_to_mydata,
)
from shipping.exceptions import CarrierError, CarrierUnavailableError
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.models.shipment import BACK_IN_STORE
from shipping_acs.services.tracking import AcsTracking
from shipping_boxnow.factories import BoxNowLockerFactory, BoxNowShipmentFactory
from shipping_boxnow.services.tracking import BoxNowTracking
from tests.utils.concurrency import race
from tests.utils.mydata import (
    LOADING,
    RETURN_WITH_A_MOVEMENT_REFUSED,
    FakeAade,
    mydata_enabled,
)
from tests.utils.receipt_movement import (
    acs_order,
    issue_receipt_of,
    order_notes,
    paid_order,
    registered_cod_receipt,
    staff_cancel,
    unanswered_with_movement,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("returns_in_force"),
]

LOCKER = "apm-1103"


def _acs_client(*, returned: bool, delivered: bool = True) -> MagicMock:
    """ACS, whose summary sets ``delivery_flag`` for the delivery back to the
    sender too."""
    client = MagicMock()
    client.return_value.tracking_summary.return_value = {
        "shipment_status": "7" if returned else "5",
        "delivery_flag": "1" if delivered else "0",
        "returned_flag": "1" if returned else "0",
    }
    client.return_value.tracking_details.return_value = [
        {
            "checkpoint_date_time": timezone.localtime().isoformat(),
            "checkpoint_action": "ΕΠΙΣΤΡΟΦΗ" if returned else "ΑΦΙΞΗ",
            "checkpoint_location": "ΑΘΗΝΑ",
        }
    ]
    return client


def _acs_reports(shipment: AcsShipment, *, returned: bool, delivered=True):
    """One poll of ACS."""
    client = _acs_client(returned=returned, delivered=delivered)
    with patch("shipping_acs.client.AcsClient", client):
        AcsTracking.poll_shipment_tracking(shipment)


def _boxnow_webhook(shipment, event: str) -> None:
    now = timezone.now().isoformat()
    BoxNowTracking.apply_webhook_event(
        {
            "id": str(uuid.uuid4()),
            "time": now,
            "data": {
                "parcelId": shipment.parcel_id,
                "parcelState": event,
                "event": event,
                "time": now,
                "orderNumber": str(shipment.order_id),
            },
        }
    )


def _boxnow_poll(shipment, event: str) -> None:
    client = MagicMock()
    client.return_value.get_parcel_info.return_value = {
        "data": [
            {
                "id": shipment.parcel_id,
                "state": event,
                "events": [
                    {"type": event, "createTime": timezone.now().isoformat()}
                ],
            }
        ]
    }
    with patch("shipping_boxnow.client.BoxNowClient", client):
        BoxNowTracking.sync_shipment_state(shipment)


def _shipped_acs(django_capture_on_commit_callbacks):
    """A paid ACS order on its way, its receipt registered with movement."""
    order = acs_order()
    invoice = issue_receipt_of(order, django_capture_on_commit_callbacks)
    assert invoice.mydata_mark is not None
    with django_capture_on_commit_callbacks(execute=True):
        OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)
    return Order.objects.get(pk=order.pk), invoice


def _shipped_boxnow(django_capture_on_commit_callbacks):
    order = paid_order("boxnow")
    BoxNowLockerFactory(
        external_id=LOCKER,
        address_line_1="ΛΕΩΦΟΡΟΣ ΚΗΦΙΣΙΑΣ 155",
        address_line_2="ΑΘΗΝΑ",
        postal_code="14661",
    )
    shipment = BoxNowShipmentFactory(
        order=order, with_parcel=True, locker_external_id=LOCKER
    )
    invoice = issue_receipt_of(
        Order.objects.get(pk=order.pk), django_capture_on_commit_callbacks
    )
    assert invoice.mydata_mark is not None
    with django_capture_on_commit_callbacks(execute=True):
        OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)
    return shipment, invoice


def _mark(order: Order, status: OrderStatus) -> None:
    OrderLifecycleService.update_order_status(
        Order.objects.get(pk=order.pk), status
    )


def _a_while_ago(receipt: ReturnReceipt, *, hours: int = 1) -> None:
    """Nothing touched the row for *hours*, past any send's deadline."""
    then = timezone.now() - timedelta(hours=hours)
    row = ReturnReceipt.objects.filter(pk=receipt.pk)
    row.update(updated_at=then)
    row.filter(movement_close_asked_at__isnull=False).update(
        movement_close_asked_at=then
    )
    row.filter(mydata_sent_at__isnull=False).update(
        mydata_sent_at=then, mydata_send_deadline=then
    )
    row.filter(mydata_unanswered_since__isnull=False).update(
        mydata_unanswered_since=then
    )


class TestTheCarrierBringsTheParcelBack:
    def test_acs_reports_it_and_the_movement_is_receipted_and_closed(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)
        assert sent.correlated is None
        assert [line.quantity for line in sent.lines] == ["2"]
        assert sent.gross == 0
        assert sent.payments == []
        assert aade.closed == [invoice.mydata_qr_url]
        receipt = ReturnReceipt.objects.get(invoice=invoice)
        year = timezone.localdate().year
        assert receipt.return_number == f"RET-{year}-000001"
        assert receipt.mydata_status == MyDataStatus.CONFIRMED
        assert receipt.mydata_mark == aade.marks[-1]
        assert receipt.movement_close_mark == 700000000000001
        assert receipt.movement_closed_at is not None
        order.refresh_from_db()
        assert order.status == OrderStatus.RETURNED
        [note] = [n for n in order_notes(order) if "eturn receipt" in n]
        assert note == (
            f"Return receipt {receipt.return_number} registered with myDATA "
            f"(MARK={receipt.mydata_mark}, for the parcel of receipt "
            f"{invoice.invoice_number})"
        )

    @pytest.mark.parametrize(
        "report", [_boxnow_webhook, _boxnow_poll], ids=["webhook", "poll"]
    )
    def test_box_now_reports_it(
        self,
        aade,
        commit,
        django_capture_on_commit_callbacks,
        report: Callable,
    ):
        shipment, invoice = _shipped_boxnow(django_capture_on_commit_callbacks)

        with commit():
            report(shipment, "returned")

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)
        assert aade.closed == [invoice.mydata_qr_url]

    @pytest.mark.parametrize("event", ["accepted-for-return", "lost"])
    def test_a_parcel_that_is_not_in_the_store_is_only_noted(
        self, aade, commit, django_capture_on_commit_callbacks, event
    ):
        """The order is returned when its parcel turns around, days before the
        store has it, or by staff who gave up on a lost one."""
        shipment, _invoice = _shipped_boxnow(django_capture_on_commit_callbacks)

        with commit():
            _boxnow_webhook(shipment, event)
        if event == "lost":
            with commit():
                _mark(
                    Order.objects.get(pk=shipment.order_id),
                    OrderStatus.RETURNED,
                )

        order = Order.objects.get(pk=shipment.order_id)
        assert order.status == OrderStatus.RETURNED
        assert aade.returns == []
        assert not ReturnReceipt.objects.exists()
        [note] = [n for n in order_notes(order) if "No return receipt" in n]
        assert "does not report the parcel as back" in note

    def test_an_expired_parcel_is_receipted_when_it_arrives(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        shipment, invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        with commit():
            _boxnow_webhook(shipment, "expired")
        assert aade.returns == []

        with commit():
            _boxnow_webhook(shipment, "returned")

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    def test_a_parcel_acs_lost_gets_none(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        AcsShipment.objects.filter(order=order).update(
            shipment_state=AcsShipmentState.LOST
        )

        with commit():
            _mark(order, OrderStatus.RETURNED)

        assert aade.returns == []
        assert any("No return receipt" in note for note in order_notes(order))


class TestStaffSayTheParcelIsBack:
    def test_marking_the_order_as_returned_issues_it(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with commit():
            _mark(order, OrderStatus.RETURNED)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    def test_the_carriers_later_report_issues_no_second_one(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _mark(order, OrderStatus.RETURNED)

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        assert len(aade.returns) == 1
        assert aade.closed == [invoice.mydata_qr_url]
        assert aade.close_asked == [invoice.mydata_qr_url]


class TestAReturnAfterTheDelivery:
    """The goods move back in a movement of their own, not the receipt's:
    the refund and its credit document are all it needs."""

    def test_an_order_the_carrier_delivered(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _acs_reports(order.acs_shipment, returned=False)
        AcsShipment.objects.filter(order=order).update(
            shipment_state=AcsShipmentState.IN_TRANSIT
        )
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.DELIVERED)

        with commit():
            _mark(order, OrderStatus.RETURNED)

        assert aade.returns == []
        assert not any("eturn receipt" in note for note in order_notes(order))

    def test_an_order_whose_carrier_alone_knows_of_the_delivery(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        AcsShipment.objects.filter(order=order).update(
            shipment_state=AcsShipmentState.DELIVERED
        )

        with commit():
            _mark(order, OrderStatus.RETURNED)

        assert aade.returns == []

    def test_a_carrier_that_contradicts_the_order_is_noted_for_staff(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        shipment, _invoice = _shipped_boxnow(django_capture_on_commit_callbacks)
        order = Order.objects.get(pk=shipment.order_id)
        with commit():
            _mark(order, OrderStatus.DELIVERED)

        with commit():
            _boxnow_webhook(shipment, "returned")

        assert aade.returns == []
        [note] = [n for n in order_notes(order) if "return receipt" in n]
        assert "marked as delivered" in note


class TestBesideTheCreditDocument:
    """The 11.4 returns the money and the 10.2 the goods: neither waits for
    the other, in either order."""

    def test_the_return_first_then_the_settlement_credit(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = registered_cod_receipt(
            django_capture_on_commit_callbacks
        )
        with commit():
            _mark(order, OrderStatus.SHIPPED)

        with commit():
            _mark(order, OrderStatus.RETURNED)

        [credit] = aade.credits
        [returned] = aade.returns
        assert credit.gross == invoice.total.amount
        assert credit.connected is None
        assert returned.gross == 0
        assert RetailCredit.objects.filter(order=order).count() == 1
        assert ReturnReceipt.objects.filter(order=order).count() == 1

    def test_a_credit_registered_before_the_return_changes_nothing_of_it(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        item = order.items.get()
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])
        RetailCredit.objects.create(
            order=order,
            invoice=invoice,
            reason=CreditReason.SETTLEMENT,
            credit_number="CRD-2027-000001",
            mydata_status=MyDataStatus.CONFIRMED,
            mydata_mark=400000000001104,
        )

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        [sent] = aade.returns
        # Both units came back in the parcel, the refunded one too.
        assert [line.quantity for line in sent.lines] == ["2"]
        assert sent.connected == str(invoice.mydata_mark)

    def test_a_refused_return_receipt_never_holds_the_credit(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = registered_cod_receipt(
            django_capture_on_commit_callbacks
        )
        with commit():
            _mark(order, OrderStatus.SHIPPED)
        send = aade._send

        def refuse_returns(xml_bytes):
            if b"<invoiceType>10.2<" in xml_bytes:
                return RETURN_WITH_A_MOVEMENT_REFUSED
            return send(xml_bytes)

        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=refuse_returns,
            ),
            commit(),
        ):
            _mark(order, OrderStatus.RETURNED)

        assert len(aade.credits) == 1
        assert RetailCredit.objects.get(order=order).mydata_mark is not None


class TestWhoOwesOne:
    def test_nobody_before_the_day_it_starts(
        self, aade, commit, settings, django_capture_on_commit_callbacks
    ):
        settings.MYDATA_RETURN_RECEIPTS_FROM = timezone.localdate() + timedelta(
            days=1
        )
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        assert aade.returns == []
        assert not ReturnReceipt.objects.exists()

    def test_not_a_store_that_issues_outside_the_platform(
        self, commit, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade():
            order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with mydata_enabled(ready=False), FakeAade() as aade, commit():
            _acs_reports(order.acs_shipment, returned=True)

        assert aade.sent == []
        assert aade.close_asked == []
        assert not ReturnReceipt.objects.exists()

    def test_a_store_that_issues_by_hand_does_it_from_the_order(
        self, commit, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(), FakeAade():
            order, invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with mydata_enabled(auto_submit=False), FakeAade() as aade:
            with commit():
                _acs_reports(order.acs_shipment, returned=True)
            assert aade.returns == []

            with commit():
                issue_return_receipt(order.pk, by_staff=True)

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    def test_not_a_plain_receipt(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """One issued before the store set its dispatch point declares no
        movement, so there is none to return."""
        Setting.objects.filter(name__in=LOADING).delete()
        order = acs_order()
        with commit():
            _mark(order, OrderStatus.SHIPPED)
        invoice = Invoice.objects.get(order=order)
        assert invoice.mydata_mark is not None
        assert invoice.movement == {}

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        assert aade.returns == []

    def test_an_order_canceled_while_its_parcel_could_not_be_stopped(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """The order stays CANCELED; the parcel comes back all the same."""
        order, invoice = registered_cod_receipt(
            django_capture_on_commit_callbacks
        )
        staff_cancel(
            order,
            django_capture_on_commit_callbacks,
            side_effect=CarrierError("voucher on a pickup list"),
        )

        with commit():
            _acs_reports(order.acs_shipment, returned=True)

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    def test_a_receipt_held_for_a_cancel_waits_for_the_couriers_answer(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """While the cancel is undecided the receipt may still be canceled in
        myDATA. Once the courier says it could not stop the parcel, the
        receipt stands and the return that came in meanwhile is issued."""
        order, invoice = registered_cod_receipt(
            django_capture_on_commit_callbacks
        )
        staff_cancel(
            order,
            django_capture_on_commit_callbacks,
            side_effect=CarrierUnavailableError("ACS is down"),
        )
        with commit():
            _acs_reports(order.acs_shipment, returned=True)
        assert aade.returns == []
        Order.objects.filter(pk=order.pk).update(
            status_updated_at=timezone.now() - timedelta(hours=1)
        )

        with (
            patch(
                "shipping.services.ShippingService.cancel_shipment",
                side_effect=CarrierError("the parcel is on its way"),
            ),
            patch.object(send_return_receipt_to_mydata, "max_retries", 0),
            commit(),
        ):
            finish_pending_shipment_cancels()

        # Queued while the settle still held the receipt's claim: a worker
        # retries it, and the sweep takes up one that ran out of retries.
        assert aade.returns == []
        _a_while_ago(ReturnReceipt.objects.get(order=order))
        with commit():
            assert retry_receipts_with_mydata() == 1

        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)

    def test_a_receipt_registered_after_the_parcel_came_back(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """myDATA was unreachable from the pickup until after the return: the
        return waits for the MARK it names, then goes at once."""
        order = acs_order()
        unanswered_with_movement(order, django_capture_on_commit_callbacks)
        down = patch(
            "order.accounting.mydata.client.MyDataClient.send_invoices",
            side_effect=MyDataTransportError("connection refused"),
        )
        with down, patch.object(send_invoice_to_mydata, "max_retries", 0):
            with commit():
                _acs_reports(order.acs_shipment, returned=True)
        assert not ReturnReceipt.objects.exists()

        Invoice.objects.filter(order=order).update(
            mydata_send_deadline=timezone.now() - timedelta(hours=1)
        )
        with commit():
            send_invoice_to_mydata(order.pk)

        invoice = Invoice.objects.get(order=order)
        [sent] = aade.returns
        assert sent.connected == str(invoice.mydata_mark)


class TestOncePerParcel:
    @pytest.mark.django_db(transaction=True)
    def test_racing_reports_create_one_row_and_one_number(self, settings):
        with mydata_enabled(), FakeAade():
            order = acs_order()
            invoice = Invoice.objects.create(
                order=order,
                invoice_number="INV-2027-000001",
                movement={"goods": []},
                mydata_status=MyDataStatus.CONFIRMED,
                mydata_mark=400000000001103,
            )
            AcsShipment.objects.filter(order=order).update(
                last_event_at=timezone.now(), **BACK_IN_STORE
            )

            def _create_pk() -> int:
                created = create_return_receipt(order.pk)
                assert created is not None
                return created.pk

            results, failures = race(_create_pk, workers=4)

        assert failures == []
        receipt = ReturnReceipt.objects.get(invoice=invoice)
        assert results == [receipt.pk] * 4
        assert ReturnCounter.objects.get().next_number == 2

    def test_the_database_refuses_a_second_one(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _mark(order, OrderStatus.RETURNED)

        with pytest.raises(IntegrityError), transaction.atomic():
            ReturnReceipt.objects.create(
                order=order, invoice=invoice, return_number="RET-2027-999999"
            )

    def test_issuing_again_sends_nothing_more(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with commit():
            _mark(order, OrderStatus.RETURNED)

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        assert len(aade.returns) == 1
        assert aade.close_asked == [invoice.mydata_qr_url]

    def test_two_closes_at_once_ask_aade_once(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = ["828"]
        with commit():
            _mark(order, OrderStatus.RETURNED)
        receipt = ReturnReceipt.objects.get(order=order)
        confirm = aade._confirm_return
        second = []

        def confirm_while_another_closes(xml_bytes):
            if not second:
                second.append(close_returned_movement(receipt.pk))
            return confirm(xml_bytes)

        with patch(
            "order.accounting.mydata.client.MyDataClient."
            "confirm_delivery_return",
            side_effect=confirm_while_another_closes,
        ) as asked:
            assert close_returned_movement(receipt.pk) == "closed"

        assert second == ["closing_elsewhere"]
        assert asked.call_count == 1


class TestWhenAadeRefusesOrDoesNotAnswer:
    def test_a_refusal_is_shown_to_staff_and_leaves_the_movement_open(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                return_value=RETURN_WITH_A_MOVEMENT_REFUSED,
            ),
            commit(),
        ):
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.mydata_status == MyDataStatus.REJECTED
        assert receipt.mydata_error_code == "205"
        assert (
            f"myDATA rejected {receipt.return_number}: 205 MovePurpose is "
            "forbidden for this invoice type; 205 otherDeliveryNoteHeader is "
            "forbidden for this invoice type"
        ) in order_notes(order)
        assert receipt.mydata_error_message == (
            "MovePurpose is forbidden for this invoice type; 205 "
            "otherDeliveryNoteHeader is forbidden for this invoice type"
        )
        assert aade.close_asked == []

        # Staff press the order's action again, once it is dealt with.
        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CONFIRMED
        assert receipt.movement_closed_at is not None
        assert ReturnReceipt.objects.count() == 1

    def test_no_answer_is_sent_again_by_the_sweep(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient.send_invoices",
                side_effect=MyDataTransportError("connection refused"),
            ),
            patch.object(send_return_receipt_to_mydata, "max_retries", 0),
            commit(),
        ):
            _mark(order, OrderStatus.RETURNED)
        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.mydata_status == MyDataStatus.SUBMITTED
        with commit():
            assert retry_receipts_with_mydata() == 0

        _a_while_ago(receipt)
        with commit():
            assert retry_receipts_with_mydata() == 1

        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CONFIRMED
        assert receipt.movement_closed_at is not None

    def test_one_created_but_never_sent_is_sent_by_the_sweep(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """Its worker stopped between the row and the send."""
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
        receipt = create_return_receipt(order.pk, by_staff=True)
        assert receipt is not None
        assert receipt.mydata_status == MyDataStatus.NOT_SENT
        _a_while_ago(receipt)

        with commit():
            assert retry_receipts_with_mydata() == 1

        assert len(aade.returns) == 1


class TestClosingTheMovement:
    @pytest.mark.parametrize("code", ["827", "828"])
    def test_it_waits_for_the_courier_to_declare_the_failed_delivery(
        self, aade, commit, django_capture_on_commit_callbacks, code
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = [code, code]

        with commit():
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.movement_closed_at is None
        assert receipt.movement_close_code == code
        told = [n for n in order_notes(order) if "did not close" in n]
        assert len(told) == 1
        assert "asked again automatically" in told[0]
        # Not asked at every sweep: the courier needs hours, not minutes.
        _a_while_ago(receipt, hours=1)
        with commit():
            assert retry_receipts_with_mydata() == 0

        _a_while_ago(receipt, hours=7)
        with commit():
            assert retry_receipts_with_mydata() == 1
        receipt.refresh_from_db()
        assert receipt.movement_closed_at is None
        # The same answer again is no news.
        assert [n for n in order_notes(order) if "did not close" in n] == told

        _a_while_ago(receipt, hours=7)
        with commit():
            retry_receipts_with_mydata()
        receipt.refresh_from_db()
        assert receipt.movement_closed_at is not None
        assert receipt.movement_close_code == ""
        assert aade.closed == [invoice.mydata_qr_url]

    def test_a_movement_closed_already_is_closed_and_the_note_says_so(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """An earlier close whose answer was lost, or one made outside the
        platform: the note tells the two answers apart."""
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = ["826"]

        with commit():
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.movement_closed_at is not None
        assert receipt.movement_close_mark is None
        assert (
            f"The movement of receipt {invoice.invoice_number} was closed in "
            "myDATA already when its return was declared (826)."
        ) in order_notes(order)

    @pytest.mark.parametrize(
        ("refusal", "code"),
        [("829", "829"), (MyDataAuthError("Access denied", code="401"), "401")],
        ids=["not-the-issuer", "credentials"],
    )
    def test_any_other_refusal_waits_for_staff(
        self, aade, commit, django_capture_on_commit_callbacks, refusal, code
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = [refusal]

        with commit():
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.movement_close_code == code
        [note] = [n for n in order_notes(order) if "did not close" in n]
        assert "It is not asked again automatically" in note
        assert list(ReturnReceipt.objects.to_check()) == [receipt]
        _a_while_ago(receipt, hours=48)
        with commit():
            assert retry_receipts_with_mydata() == 0

        with commit():
            issue_return_receipt(order.pk, by_staff=True)
        receipt.refresh_from_db()
        assert receipt.movement_closed_at is not None

    def test_no_answer_is_asked_again_by_the_sweep(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = ["828"]
        with commit():
            _mark(order, OrderStatus.RETURNED)
        receipt = ReturnReceipt.objects.get(order=order)

        with (
            patch(
                "order.accounting.mydata.client.MyDataClient."
                "confirm_delivery_return",
                side_effect=MyDataTransportError("timed out"),
            ),
            pytest.raises(MyDataTransportError),
        ):
            close_returned_movement(receipt.pk)
        receipt.refresh_from_db()
        assert receipt.movement_close_code == "NO_ANSWER"
        _a_while_ago(receipt)

        with commit():
            assert retry_receipts_with_mydata() == 1

        receipt.refresh_from_db()
        assert receipt.movement_closed_at is not None

    def test_a_receipt_without_a_qr_address_is_shown_to_staff(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        Invoice.objects.filter(pk=invoice.pk).update(mydata_qr_url="")
        aade.lists_qr = False

        with commit():
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.movement_close_code == "NO_QR"
        assert aade.close_asked == []
        assert any(
            "no myDATA QR address" in note for note in order_notes(order)
        )
        assert list(ReturnReceipt.objects.to_check()) == [receipt]

    def test_a_missing_qr_address_is_read_from_aades_listing(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """Its MARK was recovered from a listing that carried no address. It
        is looked for again, so staff are never left with a movement that
        cannot be closed."""
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        qr_url = invoice.mydata_qr_url
        Invoice.objects.filter(pk=invoice.pk).update(mydata_qr_url="")

        with commit():
            _mark(order, OrderStatus.RETURNED)

        invoice.refresh_from_db()
        assert invoice.mydata_qr_url == qr_url
        assert aade.closed == [qr_url]
        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.movement_closed_at is not None

    def test_one_still_waiting_for_its_courier_a_day_later_needs_a_look(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = ["828"]
        with commit():
            _mark(order, OrderStatus.RETURNED)
        receipts = ReturnReceipt.objects.filter(order=order)
        assert not receipts.to_check().exists()

        receipts.update(
            mydata_confirmed_at=timezone.now() - timedelta(hours=25)
        )

        assert receipts.to_check().exists()
