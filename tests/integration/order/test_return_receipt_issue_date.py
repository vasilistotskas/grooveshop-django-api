"""The day a return receipt (10.2) is issued (#1103): AADE's sandbox refused one
dated the day before with error 238 (2026-12-23)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.accounting.mydata.exceptions import MyDataTransportError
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

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("returns_in_force"),
]


class TestSentOnALaterDay:
    """AADE takes a 10.2 only on its issue date (error 238), so one it never
    registered is dated the day it is sent."""

    @pytest.fixture
    def dated_yesterday(self, aade, django_capture_on_commit_callbacks):
        """A return receipt created yesterday and not sent."""
        order, _invoice = _shipped_acs(django_capture_on_commit_callbacks)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.RETURNED)
        receipt = create_return_receipt(order.pk, by_staff=True)
        ReturnReceipt.objects.filter(pk=receipt.pk).update(
            issue_date=timezone.localdate() - timedelta(days=1)
        )
        receipt.refresh_from_db()
        return receipt

    def _registered_today(self, aade, receipt):
        [sent] = aade.returns
        receipt.refresh_from_db()
        assert sent.issue_date == timezone.localdate()
        assert receipt.issue_date == timezone.localdate()
        assert receipt.mydata_status == MyDataStatus.CONFIRMED

    def test_one_never_sent(self, aade, commit, dated_yesterday):
        with commit():
            send_return_receipt_to_mydata(dated_yesterday.pk)

        self._registered_today(aade, dated_yesterday)

    def test_one_aade_refused(self, aade, commit, dated_yesterday):
        ReturnReceipt.objects.filter(pk=dated_yesterday.pk).update(
            mydata_status=MyDataStatus.REJECTED, mydata_error_code="205"
        )

        with commit():
            issue_return_receipt(dated_yesterday.order_id, by_staff=True)

        self._registered_today(aade, dated_yesterday)

    def _unanswered(self, receipt):
        """Its send of yesterday got no answer."""
        then = timezone.now() - timedelta(days=1)
        ReturnReceipt.objects.filter(pk=receipt.pk).update(
            mydata_status=MyDataStatus.SUBMITTED,
            mydata_error_code="NO_ANSWER",
            mydata_uid="UID-OF-YESTERDAY",
            mydata_sent_at=then,
            mydata_send_deadline=then,
            mydata_unanswered_since=then,
            updated_at=then,
        )

    def test_one_aade_does_not_list(self, aade, commit, dated_yesterday):
        self._unanswered(dated_yesterday)

        with commit():
            assert retry_receipts_with_mydata() == 1

        self._registered_today(aade, dated_yesterday)

    def test_one_aade_lists_keeps_its_date(self, aade, commit, dated_yesterday):
        self._unanswered(dated_yesterday)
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
        self._unanswered(dated_yesterday)
        issued = dated_yesterday.issue_date
        with (
            patch(
                "order.accounting.mydata.client.MyDataClient."
                "request_transmitted_docs",
                side_effect=MyDataTransportError("connection refused"),
            ),
            commit(),
        ):
            assert retry_receipts_with_mydata() == 1

        assert aade.returns == []
        dated_yesterday.refresh_from_db()
        assert dated_yesterday.mydata_error_code == "238"
        assert dated_yesterday.issue_date == issued
        assert dated_yesterday.mydata_unanswered_since is not None

        _a_while_ago(dated_yesterday)
        with commit():
            assert retry_receipts_with_mydata() == 1

        self._registered_today(aade, dated_yesterday)
