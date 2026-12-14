"""The withdrawal rules (``order.withdrawals.service``): until when an order
can be withdrawn from, which of its units are still open, and what staff may
do with a statement."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.enum.withdrawal import OrderWithdrawalStatus
from order.factories import PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.lifecycle.service import OrderLifecycleService
from order.models import Order, OrderHistory, OrderWithdrawal
from order.refunds.service import RefundService
from order.withdrawals.service import (
    WithdrawalLinesError,
    WithdrawalNotAvailable,
    WithdrawalService,
    WithdrawalStatusError,
)
from product.factories.product import ProductFactory
from tests.utils.orders import courier_cash_order
from tests.utils.store_settings import set_store_setting_int

pytestmark = pytest.mark.django_db


def _order(*quantities: int, **fields) -> Order:
    """A paid cash-on-delivery order, shipped, with one line of 10.00 per
    unit for each of *quantities*."""
    fields.setdefault("status", OrderStatus.SHIPPED)
    fields.setdefault("payment_status", PaymentStatus.COMPLETED)
    order = courier_cash_order(**fields)
    for quantity in quantities:
        OrderItemFactory(
            order=order,
            product=ProductFactory(),
            price=Money("10.00", "EUR"),
            quantity=quantity,
        )
    total = Money(Decimal("10.00") * sum(quantities), "EUR")
    Order.objects.filter(pk=order.pk).update(
        shipping_price=Money("0.00", "EUR"),
        payment_method_fee=Money("0.00", "EUR"),
        amount_due=total,
    )
    order.refresh_from_db()
    return order


def _lines(order: Order) -> list:
    return list(order.items.order_by("pk"))


def _delivered(order: Order, days_ago: int, at: time = time(12, 0)) -> None:
    """The order's history says it was delivered *days_ago* days ago."""
    moment = timezone.make_aware(
        datetime.combine(timezone.localdate() - timedelta(days=days_ago), at)
    )
    row = OrderHistory.log_status_change(
        order, OrderStatus.SHIPPED, OrderStatus.DELIVERED
    )
    OrderHistory.objects.filter(pk=row.pk).update(created_at=moment)


def _open(order: Order) -> dict[int, int]:
    """Order line id to the units still open, ``{}`` when none can be."""
    eligibility = WithdrawalService.eligibility(order)
    if eligibility is None:
        return {}
    return {line.item.pk: line.quantity for line in eligibility.lines}


def _submit(order: Order, *lines: tuple[int, int]) -> OrderWithdrawal:
    return WithdrawalService.submit(
        order, full_name="Maria Papadopoulou", lines=lines
    )


class TestPeriod:
    def test_it_is_open_before_delivery(self):
        order = _order(2)
        item = _lines(order)[0]

        assert WithdrawalService.eligibility(order).deadline is None
        assert _open(order) == {item.pk: 2}

    def test_it_is_open_on_the_last_day(self):
        order = _order(1, status=OrderStatus.DELIVERED)
        _delivered(order, days_ago=14, at=time(0, 30))

        eligibility = WithdrawalService.eligibility(order)

        assert eligibility.deadline == timezone.localdate()
        assert _open(order) == {_lines(order)[0].pk: 1}

    def test_it_is_closed_the_day_after(self):
        order = _order(1, status=OrderStatus.DELIVERED)
        _delivered(order, days_ago=15, at=time(23, 30))

        assert WithdrawalService.eligibility(order) is None
        with pytest.raises(WithdrawalNotAvailable):
            _submit(order, (_lines(order)[0].pk, 1))

    def test_it_counts_from_the_first_delivery(self):
        order = _order(1, status=OrderStatus.DELIVERED)
        _delivered(order, days_ago=20)
        _delivered(order, days_ago=2)

        assert WithdrawalService.eligibility(order) is None

    def test_a_delivery_made_by_the_lifecycle_starts_it(
        self, django_capture_on_commit_callbacks
    ):
        order = _order(1)

        with django_capture_on_commit_callbacks(execute=True):
            OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            )

        assert WithdrawalService.deadline(order) == (
            timezone.localdate() + timedelta(days=14)
        )

    @pytest.mark.parametrize(
        ("window", "period"), [(0, 14), (14, 14), (30, 30)]
    )
    def test_a_longer_return_window_lengthens_it(self, window, period):
        set_store_setting_int("RETURN_WINDOW_DAYS", window)
        order = _order(1, status=OrderStatus.DELIVERED)
        _delivered(order, days_ago=20)

        assert WithdrawalService.period_days() == period
        assert WithdrawalService.deadline(order) == (
            timezone.localdate() + timedelta(days=period - 20)
        )
        assert bool(_open(order)) is (period > 20)


class TestClosedOrders:
    @pytest.mark.parametrize(
        "status", [OrderStatus.CANCELED, OrderStatus.REFUNDED]
    )
    def test_a_canceled_or_refunded_order_has_nothing(self, status):
        order = _order(1)
        Order.objects.filter(pk=order.pk).update(status=status)
        order.refresh_from_db()

        assert WithdrawalService.eligibility(order) is None

    def test_a_fully_refunded_payment_has_nothing(self):
        order = _order(1, payment_status=PaymentStatus.REFUNDED)

        assert WithdrawalService.eligibility(order) is None

    def test_a_partly_refunded_payment_keeps_the_rest(self):
        order = _order(2, payment_status=PaymentStatus.PARTIALLY_REFUNDED)

        assert _open(order) == {_lines(order)[0].pk: 2}


class TestUnitsLeft:
    def test_a_restocked_unit_is_gone(self):
        order = _order(3)
        item = _lines(order)[0]
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 2}

    def test_a_unit_paid_back_by_a_refund_of_its_line_is_gone(self):
        order = _order(3, status=OrderStatus.DELIVERED)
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
        order = _order(3, 1)
        first, second = _lines(order)

        _submit(order, (first.pk, 2), (second.pk, 1))

        assert _open(order) == {first.pk: 1}

    def test_a_line_used_up_leaves_nothing_to_withdraw(self):
        order = _order(1)
        item = _lines(order)[0]
        _submit(order, (item.pk, 1))

        assert WithdrawalService.eligibility(order) is None

    def test_a_rejected_statement_gives_its_units_back(self):
        order = _order(2)
        item = _lines(order)[0]
        withdrawal = _submit(order, (item.pk, 2))

        WithdrawalService.reject(withdrawal, "Outside the store's terms")

        assert _open(order) == {item.pk: 2}

    def test_the_refund_of_a_statement_is_not_counted_twice(self):
        order = _order(3)
        item = _lines(order)[0]
        _submit(order, (item.pk, 1))

        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 2}

    def test_a_refund_from_before_a_statement_counts_beside_it(self):
        order = _order(3)
        item = _lines(order)[0]
        item.refunded_quantity = 1
        item.save(update_fields=["refunded_quantity"])
        _submit(order, (item.pk, 1))

        assert _open(order) == {item.pk: 1}

        item.refunded_quantity = 2
        item.save(update_fields=["refunded_quantity"])

        assert _open(order) == {item.pk: 1}


class TestLineRules:
    @pytest.fixture
    def order(self):
        return _order(2)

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
        other = _lines(_order(1))[0]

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
        order = _order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        WithdrawalService.accept(withdrawal)
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED
        WithdrawalService.mark_refunded(withdrawal)

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_a_rejected_statement_keeps_the_note_and_moves_no_further(self):
        order = _order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        WithdrawalService.reject(withdrawal, "Sent twice")

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REJECTED
        assert withdrawal.staff_note == "Sent twice"
        with pytest.raises(WithdrawalStatusError):
            WithdrawalService.accept(withdrawal)

    def test_an_unaccepted_statement_is_not_marked_refunded(self):
        order = _order(1)
        withdrawal = _submit(order, (_lines(order)[0].pk, 1))

        with pytest.raises(WithdrawalStatusError):
            WithdrawalService.mark_refunded(withdrawal)

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.SUBMITTED
