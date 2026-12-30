"""The day a return receipt (10.2) is issued (#1103): AADE's sandbox refused one
dated the day before with error 238 (2026-12-23)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.accounting.mydata import service
from order.accounting.mydata.exceptions import (
    MyDataDuplicateError,
    MyDataSendInFlight,
    MyDataTransportError,
)
from order.accounting.mydata.lookup import look_up_mark
from order.accounting.mydata.types import MarkLookup
from order.accounting.return_documents import create_return_receipt
from order.enum.status import OrderStatus
from order.models import Order, ReturnReceipt
from order.models.invoice import MyDataStatus
from order.tasks.mydata import retry_receipts_with_mydata
from order.tasks.returns import (
    issue_return_receipt,
    send_return_receipt_to_mydata,
)
from tests.integration.order.test_return_receipt import (
    _a_while_ago,
    _shipped_acs,
)
from tests.utils.mydata import _error, _refusal
from tests.utils.receipt_movement import order_notes

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("returns_in_force"),
]


CLIENT = "order.accounting.mydata.client.MyDataClient"
UNREADABLE_LISTING = {
    "target": f"{CLIENT}.request_transmitted_docs",
    "side_effect": MyDataTransportError("connection refused"),
}


@pytest.fixture
def dated_yesterday(aade, django_capture_on_commit_callbacks):
    """A return receipt created yesterday and not sent."""
    order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
    receipt = create_return_receipt(order.pk, by_staff=True)
    assert receipt is not None
    ReturnReceipt.objects.filter(pk=receipt.pk).update(
        issue_date=timezone.localdate() - timedelta(days=1)
    )
    receipt.refresh_from_db()
    return receipt


def _sent_yesterday(receipt, status, code, **values) -> None:
    """Its send of yesterday ended with *status* and *code*."""
    then = timezone.now() - timedelta(days=1)
    ReturnReceipt.objects.filter(pk=receipt.pk).update(
        mydata_status=status,
        mydata_error_code=code,
        mydata_uid="UID-OF-YESTERDAY",
        mydata_sent_at=then,
        mydata_send_deadline=then,
        updated_at=then,
        **values,
    )


def _unanswered(receipt) -> None:
    _sent_yesterday(
        receipt,
        MyDataStatus.SUBMITTED,
        "NO_ANSWER",
        mydata_unanswered_since=timezone.now() - timedelta(days=1),
    )


def _registered_today(aade, receipt) -> None:
    [sent] = aade.returns
    receipt.refresh_from_db()
    assert sent.issue_date == timezone.localdate()
    assert receipt.issue_date == timezone.localdate()
    assert receipt.mydata_status == MyDataStatus.CONFIRMED


class TestSentOnALaterDay:
    """AADE takes a 10.2 only on its issue date (error 238), so one it never
    registered is dated the day it is sent."""

    def test_one_never_sent(self, aade, commit, dated_yesterday):
        with commit():
            send_return_receipt_to_mydata(dated_yesterday.pk)

        _registered_today(aade, dated_yesterday)

    def test_one_aade_refused(self, aade, commit, dated_yesterday):
        ReturnReceipt.objects.filter(pk=dated_yesterday.pk).update(
            mydata_status=MyDataStatus.REJECTED, mydata_error_code="205"
        )

        with commit():
            issue_return_receipt(dated_yesterday.order_id, by_staff=True)

        _registered_today(aade, dated_yesterday)

    def test_one_aade_does_not_list(self, aade, commit, dated_yesterday):
        _unanswered(dated_yesterday)

        with commit():
            assert retry_receipts_with_mydata() == 1

        _registered_today(aade, dated_yesterday)

    def test_one_aade_lists_keeps_its_date(self, aade, commit, dated_yesterday):
        _unanswered(dated_yesterday)
        aade.registered["UID-OF-YESTERDAY"] = 400000000009999

        with commit():
            assert retry_receipts_with_mydata() == 1

        assert aade.returns == []
        issued = dated_yesterday.issue_date
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_mark == 400000000009999
        assert dated_yesterday.issue_date == issued

    def test_one_that_may_be_registered_keeps_its_date_until_a_lookup_decides(
        self, aade, commit, dated_yesterday
    ):
        """The listing cannot be read: another date would be another uid, and
        AADE may hold the first. It is sent as issued, which AADE refuses, and
        the sweep asks again."""
        _unanswered(dated_yesterday)
        issued = dated_yesterday.issue_date
        with patch(**UNREADABLE_LISTING), commit():
            assert retry_receipts_with_mydata() == 1

        assert aade.returns == []
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_error_code == "238"
        assert dated_yesterday.issue_date == issued
        assert dated_yesterday.mydata_unanswered_since is not None

        _a_while_ago(dated_yesterday)
        with commit():
            assert retry_receipts_with_mydata() == 1

        _registered_today(aade, dated_yesterday)

    def test_one_built_before_midnight_and_read_after(
        self, aade, commit, dated_yesterday
    ):
        """AADE read it the next day: nothing of it is registered, and nobody
        has to press anything."""
        _sent_yesterday(dated_yesterday, MyDataStatus.REJECTED, "238")

        with commit():
            assert retry_receipts_with_mydata() == 1

        _registered_today(aade, dated_yesterday)

    def test_one_whose_credentials_were_refused_the_day_before(
        self, aade, commit, dated_yesterday
    ):
        """Staff send it again and the listing cannot be read: it goes with
        its date, which AADE refuses, and the sweep dates it anew."""
        _sent_yesterday(dated_yesterday, MyDataStatus.SUBMITTED, "401")
        with patch(**UNREADABLE_LISTING), commit():
            issue_return_receipt(dated_yesterday.order_id, by_staff=True)
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_status == MyDataStatus.REJECTED
        assert dated_yesterday.mydata_error_code == "238"
        assert dated_yesterday.mydata_unanswered_since is None

        _a_while_ago(dated_yesterday)
        with commit():
            assert retry_receipts_with_mydata() == 1

        _registered_today(aade, dated_yesterday)

    def test_the_same_refusal_at_every_sweep_is_noted_once(
        self, aade, commit, dated_yesterday
    ):
        _unanswered(dated_yesterday)
        with patch(**UNREADABLE_LISTING):
            for _sweep in range(2):
                with commit():
                    assert retry_receipts_with_mydata() == 1
                _a_while_ago(dated_yesterday)

        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_error_code == "238"
        [note] = [
            note
            for note in order_notes(dated_yesterday.order)
            if "myDATA rejected" in note
        ]
        assert note == (
            f"myDATA rejected {dated_yesterday.return_number}: 238 IssueDate "
            "is invalid, it must be equal with current date"
        )


class TestAadeHoldsIt:
    """AADE answered 228: it holds the return receipt under its uid. Dated
    another day it would be another document."""

    def test_it_is_never_sent_again(self, aade, commit, dated_yesterday):
        held = "it has already been sent for another invoice (MARK: 4 )"
        _sent_yesterday(
            dated_yesterday,
            MyDataStatus.REJECTED,
            "228",
            mydata_error_message=held,
        )
        issued = dated_yesterday.issue_date

        with patch(f"{CLIENT}.send_invoices") as send:
            with commit():
                issue_return_receipt(dated_yesterday.order_id, by_staff=True)
            _a_while_ago(dated_yesterday)
            with commit():
                assert retry_receipts_with_mydata() == 0

        send.assert_not_called()
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_status == MyDataStatus.REJECTED
        assert dated_yesterday.mydata_error_code == "228"
        assert dated_yesterday.issue_date == issued
        # AADE's message names the MARK, which staff need to settle it.
        [note] = [
            note
            for note in order_notes(dated_yesterday.order)
            if dated_yesterday.mydata_uid in note
        ]
        assert held in note
        assert "«Καταγραφή επιστροφής δέματος (myDATA)»" in note

    @pytest.mark.parametrize("before", ["238", "205"])
    def test_an_answer_that_says_so_after_another_error(
        self, aade, commit, dated_yesterday, before
    ):
        with (
            patch(
                f"{CLIENT}.send_invoices",
                return_value=_refusal(
                    _error(before, "Another error"), _error("228", "Held")
                ),
            ) as send,
            commit(),
        ):
            send_return_receipt_to_mydata(dated_yesterday.pk)
            issue_return_receipt(dated_yesterday.order_id, by_staff=True)

        send.assert_called_once()
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_status == MyDataStatus.REJECTED
        assert dated_yesterday.mydata_error_code == "228"
        assert dated_yesterday.mydata_error_message == (
            f"Held; {before} Another error"
        )

    def test_its_mark_is_taken_once_aade_lists_it(
        self, aade, commit, dated_yesterday
    ):
        _sent_yesterday(dated_yesterday, MyDataStatus.REJECTED, "228")
        issued = dated_yesterday.issue_date
        aade.registered["UID-OF-YESTERDAY"] = 400000000009999

        with commit():
            issue_return_receipt(dated_yesterday.order_id, by_staff=True)

        assert aade.returns == []
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_mark == 400000000009999
        assert dated_yesterday.issue_date == issued

    def test_an_answer_that_came_after_the_row_was_read(
        self, aade, dated_yesterday
    ):
        """This sender read the row before the 228 was written on it."""
        _unanswered(dated_yesterday)
        dated_yesterday.refresh_from_db()
        ReturnReceipt.objects.filter(pk=dated_yesterday.pk).update(
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="228",
            mydata_unanswered_since=None,
        )

        with (
            patch(f"{CLIENT}.send_invoices") as send,
            pytest.raises(MyDataDuplicateError),
        ):
            service.submit_document(dated_yesterday)

        send.assert_not_called()


class TestTwoSendsUnderTwoDates:
    def test_a_sender_that_stalled_after_its_claim_sends_nothing(
        self, aade, commit, dated_yesterday
    ):
        """Another sender may date the document anew once the claim's deadline
        passed, so a request must not begin long after its claim."""
        claim = service.persist_submission_intent

        def claim_then_stall(receipt, **identity):
            claimed = claim(receipt, **identity)
            receipt.mydata_sent_at -= timedelta(minutes=2)
            ReturnReceipt.objects.filter(pk=receipt.pk).update(
                mydata_sent_at=receipt.mydata_sent_at
            )
            return claimed

        with (
            patch.object(
                service, "persist_submission_intent", claim_then_stall
            ),
            patch(f"{CLIENT}.send_invoices") as send,
            pytest.raises(MyDataSendInFlight, match="never started"),
        ):
            service.submit_document(dated_yesterday)
        send.assert_not_called()

        # The sweep takes it up as one whose sender stopped.
        _a_while_ago(dated_yesterday)
        with commit():
            assert retry_receipts_with_mydata() == 1
        _registered_today(aade, dated_yesterday)

    def test_a_late_registration_keeps_the_identity_it_was_sent_with(
        self, aade, dated_yesterday
    ):
        """Another sender dated the row anew before this one's answer came:
        the MARK belongs to the uid and the date AADE registered."""
        send = service.MyDataClient.send_invoices
        sent_uid = []

        def answered_after_another_claim(xml_bytes):
            answer = send(xml_bytes)
            row = ReturnReceipt.objects.get(pk=dated_yesterday.pk)
            sent_uid.append(row.mydata_uid)
            row.mydata_uid = "UID-OF-THE-NEXT-DAY"
            row.issue_date = timezone.localdate() + timedelta(days=1)
            row.save(update_fields=["mydata_uid", "issue_date"])
            return answer

        with patch(
            f"{CLIENT}.send_invoices", side_effect=answered_after_another_claim
        ):
            service.submit_document(dated_yesterday)

        row = ReturnReceipt.objects.get(pk=dated_yesterday.pk)
        assert row.mydata_mark == aade.marks[-1]
        for receipt in (row, dated_yesterday):
            assert receipt.mydata_uid == sent_uid[0]
            assert receipt.issue_date == timezone.localdate()

    def test_a_late_lookup_keeps_the_identity_it_found(
        self, aade, dated_yesterday
    ):
        _unanswered(dated_yesterday)
        dated_yesterday.refresh_from_db()
        aade.registered["UID-OF-YESTERDAY"] = 400000000009999
        ReturnReceipt.objects.filter(pk=dated_yesterday.pk).update(
            mydata_uid="UID-OF-TODAY", issue_date=timezone.localdate()
        )

        assert look_up_mark(dated_yesterday) is MarkLookup.FOUND

        row = ReturnReceipt.objects.get(pk=dated_yesterday.pk)
        assert row.mydata_mark == 400000000009999
        assert row.mydata_uid == "UID-OF-YESTERDAY"
        assert row.issue_date == timezone.localdate() - timedelta(days=1)
