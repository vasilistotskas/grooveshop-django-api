"""What a returned parcel leaves for staff (#1103): a return receipt to cancel
in myDATA, one whose retail receipt was canceled there, one AADE never
answered, and one that is owed and that nothing issues by itself.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.contrib.admin.sites import AdminSite
from django.utils import timezone

from order.accounting.mydata.exceptions import (
    MyDataAuthError,
    MyDataTransportError,
)
from order.accounting.return_documents import (
    create_return_receipt,
    orders_owing_return_receipt,
)
from order.admin.order import OrderAdmin
from order.admin.order_filters import ReturnReceiptOwedFilter
from order.enum.status import OrderStatus
from order.models import Invoice, Order, ReturnReceipt
from order.models.invoice import MyDataStatus
from order.tasks.mydata import (
    _cancel_claim_key,
    cancel_mydata_invoice,
    retry_receipts_with_mydata,
)
from order.tasks.returns import (
    cancel_mydata_return,
    close_returned_movement,
    issue_return_receipt,
    send_return_receipt_to_mydata,
)
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.models.shipment import BACK_IN_STORE
from shipping_boxnow.enum.parcel_state import BoxNowParcelState
from shipping_boxnow.models import BoxNowShipment
from tests.integration.order.test_return_receipt import (
    _a_while_ago,
    _acs_reports,
    _boxnow_webhook,
    _mark,
    _shipped_acs,
    _shipped_boxnow,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.receipt_movement import (
    order_notes,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("returns_in_force"),
]

SEND = "order.accounting.mydata.client.MyDataClient.send_invoices"


@pytest.fixture
def returned(aade, commit, django_capture_on_commit_callbacks):
    """A returned parcel with its receipt registered and movement closed."""
    order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
    with commit():
        _mark(order, OrderStatus.RETURNED)
    receipt = ReturnReceipt.objects.get(order=order)
    assert receipt.movement_closed_at is not None
    return order, invoice, receipt


@pytest.fixture
def unanswered(aade, commit, django_capture_on_commit_callbacks):
    """A return receipt whose send AADE did not answer."""
    order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
    with (
        patch(SEND, side_effect=MyDataTransportError("connection refused")),
        patch.object(send_return_receipt_to_mydata, "max_retries", 0),
        commit(),
    ):
        _mark(order, OrderStatus.RETURNED)
    return order, invoice, ReturnReceipt.objects.get(order=order)


def _never_sent(order: Order) -> ReturnReceipt:
    """A return receipt whose worker stopped before the send."""
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
    receipt = create_return_receipt(order.pk, by_staff=True)
    assert receipt is not None
    return receipt


def _canceled_in_mydata(invoice: Invoice) -> None:
    Invoice.objects.filter(pk=invoice.pk).update(
        mydata_status=MyDataStatus.CANCELED
    )


class TestItsRetailReceiptIsCanceled:
    def test_one_not_sent_yet_is_withdrawn(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        receipt = _never_sent(order)
        assert cancel_mydata_invoice(order.pk) is True

        with commit():
            assert send_return_receipt_to_mydata(receipt.pk) is False

        assert aade.returns == []
        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CANCELED
        assert receipt.mydata_error_code == "RECEIPT"
        assert (
            f"Return receipt {receipt.return_number} was not sent to myDATA: "
            f"receipt {invoice.invoice_number}, whose parcel it returns, was "
            "canceled there first."
        ) in order_notes(order)
        assert not ReturnReceipt.objects.to_check().exists()
        _a_while_ago(receipt, hours=48)
        with commit():
            assert retry_receipts_with_mydata() == 0

    def test_an_unanswered_one_aade_does_not_hold_is_withdrawn(
        self, aade, commit, unanswered
    ):
        _order, invoice, receipt = unanswered
        _canceled_in_mydata(invoice)

        # A send may still land until its deadline.
        with commit():
            assert send_return_receipt_to_mydata(receipt.pk) is False
        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.SUBMITTED

        _a_while_ago(receipt)
        with commit():
            assert send_return_receipt_to_mydata(receipt.pk) is False
        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CANCELED
        assert aade.returns == []

    def test_an_unanswered_one_aade_holds_is_left_to_staff(
        self, aade, commit, unanswered
    ):
        order, invoice, receipt = unanswered
        aade.registered[receipt.mydata_uid] = 400000000000999
        _canceled_in_mydata(invoice)

        with commit():
            assert send_return_receipt_to_mydata(receipt.pk) is True

        receipt.refresh_from_db()
        assert receipt.mydata_mark == 400000000000999
        assert receipt.movement_close_code == "RECEIPT"
        assert aade.close_asked == []
        [note] = [n for n in order_notes(order) if "did not close" in n]
        assert note.endswith(
            f"Cancel return receipt {receipt.return_number} in myDATA too, "
            "from its own page under Return Receipts."
        )
        assert list(ReturnReceipt.objects.to_check()) == [receipt]

    def test_one_aade_says_it_holds_is_never_withdrawn(
        self, aade, commit, unanswered
    ):
        """228 without its MARK in AADE's listing: only staff can settle it."""
        order, invoice, receipt = unanswered
        ReturnReceipt.objects.filter(pk=receipt.pk).update(
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="228",
            mydata_unanswered_since=None,
        )
        assert cancel_mydata_invoice(order.pk) is False
        assert aade.cancelled == []
        _canceled_in_mydata(invoice)
        _a_while_ago(receipt)

        assert send_return_receipt_to_mydata(receipt.pk) is False

        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.REJECTED
        assert list(ReturnReceipt.objects.to_check()) == [receipt]

    @pytest.mark.parametrize("then", ["credentials", "build"])
    def test_a_later_error_does_not_hide_that_aade_holds_it(
        self, aade, commit, unanswered, then
    ):
        """228, its MARK not found, and then an error that says nothing of
        that send."""
        order, _invoice, receipt = unanswered
        sent_at = receipt.mydata_sent_at - timedelta(hours=1)
        ReturnReceipt.objects.filter(pk=receipt.pk).update(
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="228",
            mydata_unanswered_since=None,
            mydata_sent_at=sent_at,
            mydata_send_deadline=sent_at,
        )
        error = (
            patch(SEND, side_effect=MyDataAuthError("denied", code="401"))
            if then == "credentials"
            else patch(
                "order.accounting.mydata.service._build_document",
                side_effect=ValueError("no VAT category"),
            )
        )
        listing = patch(
            "order.accounting.mydata.client.MyDataClient."
            "request_transmitted_docs",
            side_effect=MyDataTransportError("timeout"),
        )

        with error, listing, commit():
            issue_return_receipt(order.pk, by_staff=True)

        receipt.refresh_from_db()
        assert receipt.mydata_error_code != "228"
        assert receipt.mydata_unanswered_since == sent_at
        assert cancel_mydata_invoice(order.pk) is False
        assert aade.cancelled == []

    def test_a_movement_still_open_is_not_asked_about(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        aade.close_refusals = ["828"]
        with commit():
            _mark(order, OrderStatus.RETURNED)
        _canceled_in_mydata(invoice)
        receipt = ReturnReceipt.objects.get(order=order)

        assert close_returned_movement(receipt.pk) == "refused"

        assert aade.close_asked == [invoice.mydata_qr_url]
        assert list(ReturnReceipt.objects.to_check()) == [receipt]


class TestCancelingTheRetailReceipt:
    def test_a_live_return_receipt_refuses_it(self, aade, returned):
        order, invoice, receipt = returned

        assert cancel_mydata_invoice(order.pk) is False

        assert aade.cancelled == []
        invoice.refresh_from_db()
        assert invoice.mydata_status == MyDataStatus.CONFIRMED
        assert (
            f"{invoice.invoice_number} was not canceled in myDATA: return "
            f"receipt {receipt.return_number} names it. Cancel the return "
            "receipt in myDATA first."
        ) in order_notes(order)

    def test_one_aade_may_hold_refuses_it_too(self, aade, unanswered):
        order, _invoice, _receipt = unanswered

        assert cancel_mydata_invoice(order.pk) is False

        assert aade.cancelled == []

    def test_it_waits_for_a_return_receipt_being_sent(
        self, aade, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        receipt = _never_sent(order)
        send, canceled = aade._send, []

        def cancel_meanwhile(xml_bytes):
            canceled.append(cancel_mydata_invoice(order.pk))
            return send(xml_bytes)

        with patch(SEND, side_effect=cancel_meanwhile):
            assert send_return_receipt_to_mydata(receipt.pk) is True

        assert canceled == [False]
        assert aade.cancelled == []

    def test_a_return_receipt_waits_for_a_cancel_being_sent(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        receipt = _never_sent(order)
        cancel = aade._cancel

        def send_meanwhile(mark, entity_vat_number=None):
            with pytest.raises(Retry):
                send_return_receipt_to_mydata(receipt.pk)
            return cancel(mark, entity_vat_number)

        with patch(
            "order.accounting.mydata.client.MyDataClient.cancel_invoice",
            side_effect=send_meanwhile,
        ):
            assert cancel_mydata_invoice(order.pk) is True

        assert aade.returns == []
        with commit():
            assert send_return_receipt_to_mydata(receipt.pk) is False
        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [invoice.mydata_mark]

    def test_it_goes_through_once_the_return_receipt_is_canceled(
        self, aade, returned
    ):
        order, invoice, receipt = returned
        assert cancel_mydata_return(receipt.pk) is True

        assert cancel_mydata_invoice(order.pk) is True

        assert aade.cancelled == [receipt.mydata_mark, invoice.mydata_mark]


class TestCancelingAReturnReceipt:
    def test_it_is_canceled_at_aade_and_keeps_the_cancellation_mark(
        self, aade, returned
    ):
        order, _invoice, receipt = returned

        assert cancel_mydata_return(receipt.pk) is True

        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CANCELED
        assert (
            receipt.mydata_cancellation_mark
            == aade.cancellations[receipt.mydata_mark]
        )
        assert (
            f"{receipt.return_number} cancelled in myDATA (cancellation "
            f"MARK={receipt.mydata_cancellation_mark})"
        ) in order_notes(order)

    def test_a_lost_answer_does_not_lock_the_retail_receipt(
        self, aade, returned
    ):
        """AADE canceled it and refuses a second cancel: unless that is found
        out, the retail receipt can never be canceled."""
        order, invoice, receipt = returned
        aade.lose_cancel_answers = True
        with patch.object(cancel_mydata_return, "max_retries", 0):
            assert cancel_mydata_return(receipt.pk) is False
        assert any("Cancel it again" in note for note in order_notes(order))
        aade.lose_cancel_answers = False

        assert cancel_mydata_return(receipt.pk) is True
        assert cancel_mydata_invoice(order.pk) is True

        receipt.refresh_from_db()
        assert receipt.mydata_status == MyDataStatus.CANCELED
        assert aade.cancelled == [receipt.mydata_mark, invoice.mydata_mark]

    def test_its_claim_is_not_a_credit_documents(self, returned):
        """The two have ids of their own, which can be the same number."""
        order, _invoice, receipt = returned

        assert _cancel_claim_key(order, receipt) == (
            f"mydata:cancel:returnreceipt:{receipt.pk}"
        )

    def test_only_staff_issue_another(self, aade, commit, returned):
        order, invoice, receipt = returned
        cancel_mydata_return(receipt.pk)

        with commit():
            _acs_reports(order.acs_shipment, returned=True)
        with commit():
            assert issue_return_receipt(order.pk) is None

        assert len(aade.returns) == 1
        [note] = [n for n in order_notes(order) if "To issue another" in n]
        assert "was canceled in myDATA" in note

        with commit():
            issue_return_receipt(order.pk, by_staff=True)

        year = timezone.localdate().year
        again = ReturnReceipt.objects.live().get(invoice=invoice)
        assert again.return_number == f"RET-{year}-000002"
        assert again.mydata_status == MyDataStatus.CONFIRMED
        assert len(aade.returns) == 2


class TestOneAadeNeverRegistered:
    def test_refused_credentials_are_shown_to_staff(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with (
            patch(SEND, side_effect=MyDataAuthError("denied", code="401")),
            commit(),
        ):
            _mark(order, OrderStatus.RETURNED)

        receipt = ReturnReceipt.objects.get(order=order)
        assert receipt.mydata_status == MyDataStatus.SUBMITTED
        assert receipt.mydata_error_code == "401"
        assert list(ReturnReceipt.objects.to_check()) == [receipt]

    @pytest.mark.parametrize("sent", [False, True], ids=["never", "no-answer"])
    def test_one_still_unregistered_a_day_later_is_too(
        self, aade, commit, django_capture_on_commit_callbacks, sent
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        receipts = ReturnReceipt.objects.filter(pk=_never_sent(order).pk)
        if sent:
            receipts.update(
                mydata_status=MyDataStatus.SUBMITTED,
                mydata_error_code="NO_ANSWER",
            )
        assert not receipts.to_check().exists()

        receipts.update(created_at=timezone.now() - timedelta(hours=25))

        assert receipts.to_check().exists()


class TestOneThatIsOwed:
    def _owed(self) -> list[Order]:
        """The orders the dashboard counts, through the order list's filter."""
        params = {"return_receipt": ["owed"]}
        model_admin = OrderAdmin(Order, AdminSite())
        owed = ReturnReceiptOwedFilter(None, params, Order, model_admin)
        orders = list(owed.queryset(None, Order.objects.all()))
        assert orders == list(orders_owing_return_receipt())
        return orders

    @pytest.mark.parametrize("by_carrier", [True, False])
    def test_a_store_that_issues_by_hand_is_told_once_and_it_is_counted(
        self, commit, django_capture_on_commit_callbacks, by_carrier
    ):
        with mydata_enabled(auto_submit=False), FakeAade():
            with mydata_enabled():
                order, _invoice = _shipped_acs(
                    django_capture_on_commit_callbacks
                )
            assert self._owed() == []

            with commit():
                if by_carrier:
                    # The order becomes RETURNED in the same poll.
                    _acs_reports(order.acs_shipment, returned=True)
                else:
                    _mark(order, OrderStatus.RETURNED)

            [note] = [n for n in order_notes(order) if "eturn receipt" in n]
            assert "This store issues its documents by hand" in note
            assert [o.pk for o in self._owed()] == [order.pk]

            with commit():
                issue_return_receipt(order.pk, by_staff=True)
            assert self._owed() == []

            # Canceled by staff: they know, so it is not owed again.
            cancel_mydata_return(ReturnReceipt.objects.get(order=order).pk)
            assert self._owed() == []

    def test_nothing_is_owed_before_the_day_it_starts(
        self, settings, commit, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(auto_submit=False), FakeAade():
            with mydata_enabled():
                order, _invoice = _shipped_acs(
                    django_capture_on_commit_callbacks
                )
            with commit():
                _acs_reports(order.acs_shipment, returned=True)
            assert [o.pk for o in self._owed()] == [order.pk]

            settings.MYDATA_RETURN_RECEIPTS_FROM += timedelta(days=1)

            assert self._owed() == []

    @pytest.mark.parametrize("carrier", ["acs", "boxnow"])
    @pytest.mark.parametrize(("days", "counted"), [(-1, False), (0, True)])
    def test_only_a_parcel_back_since_that_day_is_counted(
        self,
        settings,
        django_capture_on_commit_callbacks,
        carrier,
        days,
        counted,
    ):
        """A canceled order: only its carrier says when the parcel came."""
        settings.MYDATA_RETURN_RECEIPTS_FROM -= timedelta(days=30)
        came_back = timezone.now() - timedelta(days=30 - days)
        with mydata_enabled(), FakeAade():
            if carrier == "acs":
                order, _invoice = _shipped_acs(
                    django_capture_on_commit_callbacks
                )
                AcsShipment.objects.filter(order=order).update(
                    last_event_at=came_back, **BACK_IN_STORE
                )
            else:
                shipment, _invoice = _shipped_boxnow(
                    django_capture_on_commit_callbacks
                )
                order = shipment.order
                BoxNowShipment.objects.filter(pk=shipment.pk).update(
                    last_event_at=came_back,
                    parcel_state=BoxNowParcelState.RETURNED,
                )
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.CANCELED)

        assert [o.pk for o in self._owed()] == ([order.pk] if counted else [])

    @pytest.mark.parametrize("by_staff", [False, True])
    def test_only_staff_issue_one_for_a_parcel_back_before_that_day(
        self,
        commit,
        settings,
        django_capture_on_commit_callbacks,
        by_staff,
    ):
        """The receipt's own late registration asks for it too."""
        with mydata_enabled(), FakeAade() as aade:
            order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
            AcsShipment.objects.filter(order=order).update(
                last_event_at=timezone.now() - timedelta(days=1),
                **BACK_IN_STORE,
            )
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED
            )

            with commit():
                issue_return_receipt(order.pk, by_staff=by_staff)

        assert len(aade.returns) == int(by_staff)

    @pytest.mark.parametrize(
        ("started_days_ago", "last_event_days_ago", "counted"),
        [
            (30, 9, False),
            (30, 11, True),
            # Turned around shortly before the duty started, or long before.
            (30, 39, True),
            (30, 41, False),
        ],
    )
    @pytest.mark.parametrize("carrier", ["acs", "boxnow", "boxnow-scanned"])
    def test_one_that_should_be_back_by_now_is_counted(
        self,
        settings,
        django_capture_on_commit_callbacks,
        carrier,
        started_days_ago,
        last_event_days_ago,
        counted,
    ):
        """Its carrier turned it around and never said that it arrived."""
        settings.MYDATA_RETURN_RECEIPTS_FROM -= timedelta(days=started_days_ago)
        last_event_at = timezone.now() - timedelta(days=last_event_days_ago)
        with mydata_enabled(), FakeAade():
            if carrier == "acs":
                order, _invoice = _shipped_acs(
                    django_capture_on_commit_callbacks
                )
                AcsShipment.objects.filter(order=order).update(
                    last_event_at=last_event_at,
                    shipment_state=AcsShipmentState.RETURNED,
                    returned_flag="1",
                    delivery_flag="0",
                )
            else:
                shipment, _invoice = _shipped_boxnow(
                    django_capture_on_commit_callbacks
                )
                order = shipment.order
                _boxnow_webhook(shipment, "expired")
                if carrier == "boxnow-scanned":
                    _boxnow_webhook(shipment, "in-depot")
                BoxNowShipment.objects.filter(pk=shipment.pk).update(
                    last_event_at=last_event_at
                )

        assert [o.pk for o in self._owed()] == ([order.pk] if counted else [])

    def test_one_reported_lost_is_never_overdue(
        self, settings, django_capture_on_commit_callbacks
    ):
        settings.MYDATA_RETURN_RECEIPTS_FROM -= timedelta(days=30)
        with mydata_enabled(), FakeAade():
            shipment, _invoice = _shipped_boxnow(
                django_capture_on_commit_callbacks
            )
            _boxnow_webhook(shipment, "expired")
            _boxnow_webhook(shipment, "lost")
        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            last_event_at=timezone.now() - timedelta(days=20)
        )

        assert self._owed() == []

    def test_a_parcel_on_its_way_back_is_not_counted_yet(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)

        with commit():
            _acs_reports(order.acs_shipment, returned=True, delivered=False)

        order.refresh_from_db()
        assert order.status == OrderStatus.RETURNED
        assert self._owed() == []

    @pytest.mark.parametrize(
        "state",
        [
            AcsShipmentState.LOST,
            AcsShipmentState.CANCELED,
            AcsShipmentState.DELIVERED,
        ],
    )
    def test_a_parcel_that_is_not_back_is_not_counted(
        self, aade, commit, django_capture_on_commit_callbacks, state
    ):
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        AcsShipment.objects.filter(order=order).update(shipment_state=state)

        with commit():
            _mark(order, OrderStatus.RETURNED)

        assert not ReturnReceipt.objects.exists()
        assert self._owed() == []

    def test_a_box_now_parcel_staff_marked_as_returned_is_counted(
        self, commit, django_capture_on_commit_callbacks
    ):
        """BOX NOW has said nothing of how it ended."""
        with mydata_enabled(auto_submit=False), FakeAade():
            with mydata_enabled():
                shipment, _invoice = _shipped_boxnow(
                    django_capture_on_commit_callbacks
                )
            with commit():
                _mark(shipment.order, OrderStatus.RETURNED)

            assert [o.pk for o in self._owed()] == [shipment.order_id]

    def test_an_expired_one_is_counted_only_once_it_is_back(
        self, commit, django_capture_on_commit_callbacks
    ):
        with mydata_enabled(auto_submit=False), FakeAade():
            with mydata_enabled():
                shipment, _invoice = _shipped_boxnow(
                    django_capture_on_commit_callbacks
                )
            with commit():
                _boxnow_webhook(shipment, "expired")
            assert self._owed() == []

            with commit():
                _boxnow_webhook(shipment, "returned")

            assert [o.pk for o in self._owed()] == [shipment.order_id]
