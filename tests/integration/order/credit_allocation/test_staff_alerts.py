"""What staff see of the books: the dashboard alerts, the admin action and the
acknowledgements.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.utils import timezone

from admin.dashboard.store import alerts
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.receipt_rules import (
    receipt_refusal,
)
from order.admin.order import OrderAdmin
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
    OrderHistory,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.refunds.booking import RefundBooking
from order.tasks.receipts import (
    generate_order_invoice,
)
from tests.integration.order.credit_allocation.support import pending_claim
from tests.integration.order.test_admin_retail_documents import (
    _messages,
    _request,
)
from tests.unit.admin.dashboard.test_store_widgets import _context, _superuser
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestMoneyBeyondTheReceiptIsAnAlert:
    def test_the_dashboard_lists_the_order(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("150.00"), reference="re_150"
            )

        [uncovered] = credit_blockers.uncovered_orders()
        assert uncovered.uncovered == Decimal("50.00")
        titles = [
            str(alert["title"])
            for alert in _context(alerts.StoreAlerts, _superuser())["alerts"]
        ]
        assert "Refunded money beyond the receipt" in titles


class TestUncoveredFollowsWhatStands:
    @pytest.mark.parametrize(
        ("reversed_", "left"), [("30.00", "20.00"), ("100.00", None)]
    )
    def test_a_reversal_shrinks_it(self, reversed_, left):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("150.00"), reference="re_150"
            )
            [row] = credit_blockers.uncovered_orders()
            assert row.uncovered == Decimal("50.00")

            RefundBooking.book_refund_reversal(
                order,
                charge=charge,
                amount=eur(reversed_),
                reference="re_150",
            )

        rows = list(credit_blockers.uncovered_orders().filter(order=order))
        if left is None:
            assert rows == []
        else:
            [row] = rows
            assert row.uncovered == Decimal(left)

    def test_staff_acknowledge_it_and_the_alert_clears(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("150.00"), reference="re_150"
            )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)

        assert credit_blockers.acknowledge_uncovered(order, user=staff) == 1

        assert not credit_blockers.uncovered_orders().exists()
        titles = [
            str(alert["title"])
            for alert in _context(alerts.StoreAlerts, _superuser())["alerts"]
        ]
        assert "Refunded money beyond the receipt" not in titles
        assert OrderHistory.objects.filter(
            order=order, new_value__note__icontains="acknowledged"
        ).exists()


class TestADeferredReceiptIsVisible:
    def _deferred(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        claim = pending_claim(order, "100.00")
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("30.00"), reference="re_30"
        )
        mark_shipped(order)
        generate_order_invoice(order.id)
        return order, claim

    def test_the_dashboard_names_the_blocking_claim(self):

        with mydata_enabled(), FakeAade():
            order, _claim = self._deferred()

        [alert] = [
            a
            for a in _context(alerts.StoreAlerts, _superuser())["alerts"]
            if str(a["title"]) == "Receipts waiting for a refund"
        ]
        assert any(
            f"#{order.pk}" in str(item) and "100" in str(item)
            for item in alert["items"]
        )

    def test_the_admin_action_says_why_instead_of_scheduling(self):

        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(), FakeAade():
            order = paid_receipt_order(lines=(("24", "100.00"),))
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            pending_claim(order, "100.00")
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_30"
            )

            mark_shipped(order)
            request = _request(staff)
            OrderAdmin(Order, AdminSite()).issue_receipt_now(
                request, object_id=order.pk
            )

        [message] = _messages(request)
        assert "deferred" in message
        assert "payment provider" in message
        order.refresh_from_db()
        assert order.metadata["receipt_deferred"] is True

    def test_a_full_refund_before_the_receipt_is_said_not_scheduled(self):

        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled():
            order = paid_receipt_order(lines=(("24", "100.00"),))
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            RefundBooking.book_refund(
                order,
                charge=charge,
                amount=eur("100.00"),
                reference="re_100",
            )
            mark_shipped(order)
            request = _request(staff)
            with patch.object(generate_order_invoice, "delay") as delay:
                OrderAdmin(Order, AdminSite()).issue_receipt_now(
                    request, object_id=order.pk
                )

        [message] = _messages(request)
        assert message == (
            f"Order #{order.id} was refunded in full before its "
            "receipt was issued, so there is no sale to document."
        )
        delay.assert_not_called()
        assert Invoice.objects.filter(order=order).count() == 0

    def test_a_full_refund_decided_by_the_action_is_said_not_scheduled(
        self,
    ):
        # The refund is booked but its allocation is not decided yet (the
        # periodic task has not run): the first refusal check reads the
        # order as not refunded, the action decides the allocation, and
        # must then say the order was refunded in full (#929).

        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled():
            order = paid_receipt_order(lines=(("24", "100.00"),))
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            RefundBooking.book_refund(
                order,
                charge=charge,
                amount=eur("100.00"),
                reference="re_100_undecided",
            )
            CreditAllocation.objects.filter(order=order).delete()
            mark_shipped(order)
            request = _request(staff)
            with patch.object(generate_order_invoice, "delay") as delay:
                OrderAdmin(Order, AdminSite()).issue_receipt_now(
                    request, object_id=order.pk
                )

        [message] = _messages(request)
        assert message == (
            f"Order #{order.id} was refunded in full before its "
            "receipt was issued, so there is no sale to document."
        )
        delay.assert_not_called()
        assert CreditAllocation.objects.filter(order=order).exists()

    def test_receipt_refusal_names_each_reason(self):

        # Not shipped yet.
        order = paid_receipt_order(lines=(("24", "100.00"),))
        assert receipt_refusal(order) == (
            "A retail receipt is issued for a receipt order from shipment "
            "on, or before pickup with movement indication. "
            f"Order #{order.id} is "
            f"{order.get_document_type_display()}, status "
            f"{order.get_status_display()}."
        )

        # Shipped, but myDATA is not ready.
        mark_shipped(order)
        assert receipt_refusal(order) == (
            "This store issues its receipts outside the platform, "
            f"so no receipt is created for order #{order.id}."
        )

        # Shipped, paid, myDATA ready -> None.
        with mydata_enabled():
            assert receipt_refusal(order) is None

            # Refunded in full before receipt -> refunded in full reason.
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            RefundBooking.book_refund(
                order,
                charge=charge,
                amount=eur("100.00"),
                reference="re_full",
            )
            assert receipt_refusal(order) == (
                f"Order #{order.id} was refunded in full before its "
                "receipt was issued, so there is no sale to document."
            )


class TestAStoredValueReturnLeftUnfinishedIsVisible:
    def test_it_is_in_an_alert_once_the_reconcile_window_has_passed(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        attempt = RefundAttempt.objects.create(
            order=order,
            kind=RefundAttemptKind.STORED_VALUE,
            charge=None,
            amount=eur("10.00"),
        )

        def titles():
            return [
                str(a["title"])
                for a in _context(alerts.StoreAlerts, _superuser())["alerts"]
            ]

        assert "Gift card and points refunds left unfinished" not in titles()
        RefundAttempt.objects.filter(pk=attempt.pk).update(
            created_at=attempt.created_at - timedelta(days=1)
        )
        assert "Gift card and points refunds left unfinished" in titles()


class TestOnlyTheClaimsThatBlockAreNamed:
    def test_a_claim_that_holds_nothing_is_left_out(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        blocker = pending_claim(order, "60.00")
        # A gift card and points return owes no credit and holds no room.
        RefundAttempt.objects.create(
            order=order,
            kind=RefundAttemptKind.STORED_VALUE,
            charge=None,
            amount=eur("10.00"),
        )
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("50.00"), reference="re_50"
        )

        assert credit_allocation.undecided(order)
        assert credit_blockers.blocking_claims(order) == [blocker]
        said = credit_blockers.describe_blockers(order)
        assert "payment provider" in said
        assert "gift card" not in said


class TestTheUnfinishedReturnsAlertListsEachOrderOnce:
    def test_an_order_with_many_stalled_returns_does_not_hide_the_others(self):

        first = paid_receipt_order(lines=(("24", "100.00"),))
        Order.objects.filter(pk=first.pk).update(payment_id="pi_first")
        first.payment_transactions.update(provider_reference="pi_first")
        second = paid_receipt_order(lines=(("24", "100.00"),))
        for order, count in ((first, 6), (second, 1)):
            for _i in range(count):
                RefundAttempt.objects.create(
                    order=order,
                    kind=RefundAttemptKind.STORED_VALUE,
                    charge=None,
                    amount=eur("1.00"),
                )
        RefundAttempt.objects.update(
            created_at=timezone.now() - timedelta(days=2)
        )

        [alert] = [
            a
            for a in _context(alerts.StoreAlerts, _superuser())["alerts"]
            if str(a["title"]) == "Gift card and points refunds left unfinished"
        ]

        assert len(alert["items"]) == 2


class TestEachKindOfDifferenceIsAcknowledgedOnItsOwn:
    def test_acknowledging_one_kind_leaves_the_other_showing(self):
        """A source with money past the receipt, already acknowledged, and a
        receipt short of goods: the short receipt still shows, and
        acknowledging it stamps only its own timestamp."""

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        refund, _ = RefundBooking.book_refund(
            order, charge=charge, amount=eur("10.00"), reference="re_10"
        )
        stamp = timezone.now()
        CreditAllocation.objects.filter(refund=refund).delete()
        row = CreditAllocation.objects.create(
            order=order,
            refund=refund,
            rate=Decimal(24),
            amount=eur("0.00"),
            uncovered=Decimal("5.00"),
            uncovered_acknowledged_at=stamp,
            understated=Decimal("3.00"),
        )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)

        assert not credit_blockers.beyond_receipt_orders().exists()
        assert credit_blockers.understated_orders().filter(pk=row.pk)

        assert credit_blockers.acknowledge_uncovered(order, user=staff) == 1

        row.refresh_from_db()
        assert row.uncovered_acknowledged_at == stamp
        assert row.understated_acknowledged_at is not None
        assert not credit_blockers.uncovered_orders().exists()
