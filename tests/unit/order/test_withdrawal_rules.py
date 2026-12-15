"""The withdrawal rules (``order.withdrawals.service``): until when an order
can be withdrawn from, which of its units are still open, and what staff may
do with a statement."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.factories import PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models import Order, OrderWithdrawal
from order.refunds.service import RefundService
from order.withdrawals.service import (
    WithdrawalLinesError,
    WithdrawalNotAvailable,
    WithdrawalService,
    WithdrawalStatusError,
)
from shipping.delivery import next_business_day
from tests.utils.store_settings import set_store_setting_int
from tests.utils.withdrawals import delivered, withdrawal_order

pytestmark = pytest.mark.django_db


def _lines(order: Order) -> list:
    return list(order.items.order_by("pk"))


def _open(order: Order) -> dict[int, int]:
    """Order line id to the units still open, ``{}`` when none can be."""
    eligibility = WithdrawalService.eligibility(order)
    if eligibility is None:
        return {}
    return {line.item.pk: line.quantity for line in eligibility.lines}


def _submit(order: Order, *lines: tuple[int, int]) -> OrderWithdrawal:
    return WithdrawalService.submit(
        order, key=uuid4(), full_name="Maria Papadopoulou", lines=lines
    )


@pytest.mark.usefixtures("a_plain_wednesday")
class TestPeriod:
    def test_it_is_open_before_delivery(self):
        order = withdrawal_order(2)
        item = _lines(order)[0]

        assert WithdrawalService.eligibility(order).deadline is None
        assert _open(order) == {item.pk: 2}

    def test_it_is_open_on_the_last_day(self):
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=14, at=time(0, 30))

        eligibility = WithdrawalService.eligibility(order)

        assert eligibility.deadline == timezone.localdate()
        assert _open(order) == {_lines(order)[0].pk: 1}

    def test_it_is_closed_the_day_after(self):
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=15, at=time(23, 30))

        assert WithdrawalService.eligibility(order) is None
        with pytest.raises(WithdrawalNotAvailable):
            _submit(order, (_lines(order)[0].pk, 1))

    def test_a_statement_is_judged_by_when_it_was_confirmed(self, monkeypatch):
        """Confirmed on the last day, the order's lock granted after
        midnight: still in time, and recorded at the confirmation."""
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=14, at=time(0, 30))
        confirmed = timezone.make_aware(datetime(2026, 11, 18, 23, 59, 59))
        after_midnight = confirmed + timedelta(seconds=2)
        moments = iter([confirmed])
        monkeypatch.setattr(
            timezone, "now", lambda: next(moments, after_midnight)
        )

        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        assert withdrawal.submitted_at == confirmed

    def test_a_period_ending_on_a_saturday_ends_on_the_monday(self):
        """Regulation 1182/71 art. 3(4): delivered Saturday 7 Nov, the 14th
        day is Saturday 21 Nov, so the period ends with Monday 23 Nov."""
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=11)

        assert WithdrawalService.deadline(order) == date(2026, 11, 23)

    def test_a_period_ending_on_a_public_holiday_ends_the_next_working_day(
        self,
    ):
        """Delivered Wednesday 14 Oct, the 14th day is 28 Oct, a Greek
        public holiday, so the period ends with Thursday 29 Oct."""
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=35)

        assert WithdrawalService.deadline(order) == date(2026, 10, 29)

    def test_it_counts_from_the_first_delivery(self):
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=20)
        delivered(order, days_ago=2)

        assert WithdrawalService.eligibility(order) is None

    def test_a_delivery_made_by_the_lifecycle_starts_it(
        self, django_capture_on_commit_callbacks
    ):
        order = withdrawal_order(1)

        with django_capture_on_commit_callbacks(execute=True):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            )

        assert WithdrawalService.deadline(order) == next_business_day(
            timezone.localdate() + timedelta(days=14)
        )

    @pytest.mark.parametrize(
        ("window", "period"), [(0, 14), (14, 14), (30, 30)]
    )
    def test_a_longer_return_window_lengthens_it(self, window, period):
        set_store_setting_int("RETURN_WINDOW_DAYS", window)
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=20)

        assert order.withdrawal_period_days == period
        assert WithdrawalService.deadline(order) == next_business_day(
            timezone.localdate() + timedelta(days=period - 20)
        )
        assert bool(_open(order)) is (period > 20)

    def test_a_window_lowered_after_the_order_does_not_shorten_it(self):
        """The period is a term of the contract the shopper accepted: an
        order placed under a 30-day window keeps it."""
        set_store_setting_int("RETURN_WINDOW_DAYS", 30)
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=20)

        set_store_setting_int("RETURN_WINDOW_DAYS", 0)

        assert order.withdrawal_period_days == 30
        assert WithdrawalService.deadline(order) == next_business_day(
            timezone.localdate() + timedelta(days=10)
        )
        assert _open(order) != {}

    def test_a_window_raised_after_the_order_does_not_lengthen_it(self):
        order = withdrawal_order(1, status=OrderStatus.DELIVERED)
        delivered(order, days_ago=20)

        set_store_setting_int("RETURN_WINDOW_DAYS", 60)

        assert order.withdrawal_period_days == 14
        assert WithdrawalService.eligibility(order) is None


class TestClosedOrders:
    @pytest.mark.parametrize(
        "status",
        [OrderStatus.CANCELED, OrderStatus.RETURNED, OrderStatus.REFUNDED],
    )
    def test_a_canceled_returned_or_refunded_order_has_nothing(self, status):
        order = withdrawal_order(1)
        Order.objects.filter(pk=order.pk).update(status=status)
        order.refresh_from_db()

        assert WithdrawalService.eligibility(order) is None

    def test_a_fully_refunded_payment_has_nothing(self):
        order = withdrawal_order(1, payment_status=PaymentStatus.REFUNDED)

        assert WithdrawalService.eligibility(order) is None

    def test_a_partly_refunded_payment_keeps_the_rest(self):
        order = withdrawal_order(
            2, payment_status=PaymentStatus.PARTIALLY_REFUNDED
        )

        assert _open(order) == {_lines(order)[0].pk: 2}


class TestErasedOrders:
    def test_an_erased_order_has_nothing(self):
        order = withdrawal_order(1)
        Order.objects.filter(pk=order.pk).update(
            personal_data_erased_at=timezone.now()
        )
        order.refresh_from_db()

        assert WithdrawalService.eligibility(order) is None


class TestKey:
    def test_a_key_another_order_records_first_is_refused(self, monkeypatch):
        """The two orders' locks do not serialise one key: the other
        statement commits between this one's check and its insert."""
        first, second = withdrawal_order(1), withdrawal_order(1)
        key = uuid4()
        manager = OrderWithdrawal.objects
        filter_ = manager.filter
        checks: list[object] = []

        def other_order_commits_after_the_check(*args, **kwargs):
            if not checks:
                checks.append(kwargs)
                missed = filter_(*args, **kwargs).none()
                manager.create(
                    uuid=key, order=first, full_name="Other", email="o@x.test"
                )
                return missed
            return filter_(*args, **kwargs)

        monkeypatch.setattr(
            manager, "filter", other_order_commits_after_the_check
        )

        with pytest.raises(WithdrawalNotAvailable):
            WithdrawalService.submit(
                second,
                key=key,
                full_name="Maria Papadopoulou",
                lines=[(_lines(second)[0].pk, 1)],
            )

        assert checks == [{"uuid": key}]


class TestUnitsLeft:
    def test_a_restocked_unit_is_gone(self):
        order = withdrawal_order(3)
        item = _lines(order)[0]
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 2}

    def test_a_unit_paid_back_by_a_refund_of_its_line_is_gone(self):
        order = withdrawal_order(3, status=OrderStatus.DELIVERED)
        item = _lines(order)[0]
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference=f"VOUCHER-{order.pk}",
            amount=Money("30.00", "EUR"),
        )

        RefundService.refund_order(
            order, lines=[(item, 2)], repayment_reference="bank-1"
        )
        order.refresh_from_db()

        assert _open(order) == {item.pk: 1}

    def test_an_earlier_statement_uses_its_units(self):
        order = withdrawal_order(3, 1)
        first, second = _lines(order)

        _submit(order, (first.pk, 2), (second.pk, 1))

        assert _open(order) == {first.pk: 1}

    def test_a_line_used_up_leaves_nothing_to_withdraw(self):
        order = withdrawal_order(1)
        item = _lines(order)[0]
        _submit(order, (item.pk, 1))

        assert WithdrawalService.eligibility(order) is None

    def test_a_rejected_statement_gives_its_units_back(self):
        order = withdrawal_order(2)
        item = _lines(order)[0]
        withdrawal = _submit(order, (item.pk, 2))

        WithdrawalService.reject(withdrawal, "Outside the store's terms")

        assert _open(order) == {item.pk: 2}

    def test_the_refund_of_a_statement_is_not_counted_twice(self):
        order = withdrawal_order(3)
        item = _lines(order)[0]
        _submit(order, (item.pk, 1))

        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 2}

    def test_a_refund_from_before_a_statement_counts_beside_it(self):
        order = withdrawal_order(3)
        item = _lines(order)[0]
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])
        _submit(order, (item.pk, 1))

        assert _open(order) == {item.pk: 1}

        item.refunded_quantity = 2
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 1}

    def test_refunds_between_two_statements_count(self):
        order = withdrawal_order(3)
        item = _lines(order)[0]
        _submit(order, (item.pk, 1))
        item.refunded_quantity = 2
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 1}

        _submit(order, (item.pk, 1))

        assert WithdrawalService.eligibility(order) is None

    def test_a_refund_declined_since_a_statement_gives_its_unit_back(self):
        """A refund still in flight when the statement was sent counted
        before it; declined, its unit is open again."""
        order = withdrawal_order(2)
        item = _lines(order)[0]
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])
        _submit(order, (item.pk, 1))
        item.refunded_quantity = 0
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 1}


class TestLineRules:
    @pytest.fixture
    def order(self):
        return withdrawal_order(2)

    def _refused(self, order, *lines) -> str:
        with pytest.raises(WithdrawalLinesError) as refused:
            _submit(order, *lines)
        assert OrderWithdrawal.objects.count() == 0
        return refused.value.code

    def test_more_units_than_are_left(self, order):
        item = _lines(order)[0]

        assert (
            self._refused(order, (item.pk, 3)) == "withdrawal_quantity_exceeded"
        )

    def test_a_quantity_below_one(self, order):
        item = _lines(order)[0]

        assert self._refused(order, (item.pk, 0)) == "quantity_not_positive"

    def test_a_line_of_another_order(self, order):
        other = _lines(withdrawal_order(1))[0]

        assert self._refused(order, (other.pk, 1)) == (
            "withdrawal_line_unavailable"
        )

    def test_a_line_named_twice(self, order):
        item = _lines(order)[0]

        assert self._refused(order, (item.pk, 1), (item.pk, 1)) == (
            "withdrawal_line_duplicate"
        )

    def test_no_line(self, order):
        assert self._refused(order) == "withdrawal_lines_required"


class TestStaffReview:
    def test_a_statement_is_accepted_then_refunded(self):
        order = withdrawal_order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        WithdrawalService.accept(withdrawal)
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED
        WithdrawalService.mark_refunded(withdrawal)

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_a_rejected_statement_keeps_the_note_and_moves_no_further(self):
        order = withdrawal_order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        WithdrawalService.reject(withdrawal, "Sent twice")

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REJECTED
        assert withdrawal.staff_note == "Sent twice"
        with pytest.raises(WithdrawalStatusError):
            WithdrawalService.accept(withdrawal)

    def test_an_erased_order_takes_no_rejection_note(self):
        """A rejection that waited on the order's lock while it was being
        erased cannot write the buyer's name back into a note."""
        order = withdrawal_order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))
        Order.objects.filter(pk=order.pk).update(
            personal_data_erased_at=timezone.now()
        )

        with pytest.raises(WithdrawalStatusError):
            WithdrawalService.reject(withdrawal, "Maria Papadopoulou called")

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.SUBMITTED
        assert withdrawal.staff_note == ""

    def test_an_unaccepted_statement_is_not_marked_refunded(self):
        order = withdrawal_order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        with pytest.raises(WithdrawalStatusError):
            WithdrawalService.mark_refunded(withdrawal)

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.SUBMITTED
