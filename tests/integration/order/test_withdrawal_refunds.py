"""A refund made for a withdrawal statement records it
(``RefundService.refund_order(withdrawal=...)``), and the statement's units
are counted once (``order.withdrawals.service``, ``order.refunds
.refund_lines``).

Only Stripe is faked (``FakeStripeRefunds``): the claim, the shares and the
credit allocations are the real ones.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
import stripe
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from djmoney.money import Money

from order.enum.status import OrderStatus
from order.enum.withdrawal import (
    OrderWithdrawalRefundedBy,
    OrderWithdrawalStatus,
)
from order.exceptions import PaymentError
from order.models import OrderWithdrawal
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.refunds.refund_lines import (
    held_values,
    paid_units,
    statement_refund_room,
)
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService, WithdrawalStatusError
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import delivered, stripe_withdrawal_order

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


def _submit(order, *lines: tuple) -> OrderWithdrawal:
    return WithdrawalService.submit(
        order,
        key=uuid4(),
        full_name="Maria Papadopoulou",
        lines=[(item.pk, units) for item, units in lines],
    )


def _accepted(order, *lines: tuple) -> OrderWithdrawal:
    withdrawal = _submit(order, *lines)
    WithdrawalService.accept(withdrawal)
    return withdrawal


def _open(order) -> dict[int, int]:
    eligibility = WithdrawalService.eligibility(order)
    if eligibility is None:
        return {}
    return {line.item.pk: line.quantity for line in eligibility.lines}


def _pending_refund(order, item, units, **kwargs) -> RefundAttempt:
    """A refund whose outcome is unknown: its attempt stays PENDING."""
    with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
        RefundService.refund_order(order, lines=[(item, units)], **kwargs)
    return RefundAttempt.objects.filter(order=order).latest("pk")


class TestTheIssueSequence:
    def test_a_refund_declined_before_the_statements_own_is_not_counted(self):
        """Two units. One is refunded and the refund is still PENDING when the
        customer withdraws from the other; it is then declined and the
        statement's own unit is refunded. The statement's unit and the
        declined one are two units, and exactly one of them is gone."""
        order = stripe_withdrawal_order(2)
        item = order.items.get()

        pending = _pending_refund(order, item, 1)
        assert _open(order) == {item.pk: 1}
        withdrawal = _accepted(order, (item, 1))
        assert _open(order) == {}

        RefundAttempt.objects.filter(pk=pending.pk).update(
            status=RefundAttemptStatus.DECLINED
        )
        assert _open(order) == {item.pk: 1}

        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )

        assert _open(order) == {item.pk: 1}


class TestUnitsOwnedByAStatement:
    """A statement's own refund or restock and one made for no statement on
    the same line are different units: neither stands in for the other."""

    @staticmethod
    def _delivered(quantity):
        order = stripe_withdrawal_order(quantity)
        delivered(order, days_ago=1)
        type(order).objects.filter(pk=order.pk).update(
            status=OrderStatus.DELIVERED
        )
        order.refresh_from_db()
        return order, order.items.get()

    def test_its_restock_and_a_refund_for_no_statement(self):
        order, item = self._delivered(3)
        withdrawal = _accepted(order, (item, 1))
        item.refund(1, reason="Parcel back")
        WithdrawalService.record_restock(order, withdrawal.pk, {item.pk: 1})
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        assert _open(order) == {item.pk: 1}

    def test_its_refund_and_a_restock_for_no_statement(self):
        order, item = self._delivered(3)
        withdrawal = _accepted(order, (item, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )
        item.refresh_from_db()
        item.refund(1, reason="Another unit back")

        assert _open(order) == {item.pk: 1}

    def test_a_return_and_refund_for_no_statement_is_one_unit(self):
        # The goods came back and the money went for the same unit.
        order, item = self._delivered(3)
        _accepted(order, (item, 1))
        item.refund(1, reason="Parcel back")
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        assert _open(order) == {item.pk: 1}


class TestARefundForAStatement:
    def test_every_share_records_the_statement(self):
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))

        with FakeStripeRefunds() as stripe_api:
            result = RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=withdrawal
            )

        assert result.complete
        # 20.00 over the two 15.00 charges: two shares.
        assert stripe_api.amounts == [1500, 500]
        shares = RefundAttempt.objects.filter(order=order).order_by("pk")
        assert [share.withdrawal_id for share in shares] == [withdrawal.pk] * 2
        assert shares[0].request_id == shares[1].request_id
        assert statement_refund_room(order, withdrawal) == {item.pk: 0}

    def test_a_refund_for_no_statement_records_none(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()

        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        [share] = RefundAttempt.objects.filter(order=order)
        assert share.withdrawal_id is None

    def test_a_pending_refund_for_a_statement_holds_its_room(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))

        pending = _pending_refund(order, item, 2, withdrawal=withdrawal)

        assert pending.status == RefundAttemptStatus.PENDING
        assert pending.withdrawal_id == withdrawal.pk
        assert statement_refund_room(order, withdrawal) == {item.pk: 0}
        assert statement_refund_room(order, withdrawal, settled_only=True) == {
            item.pk: 2
        }


class TestARefundForAStatementIsRefused:
    """Each refusal is made before anything is claimed or sent."""

    def _refused(self, order, message, **kwargs) -> None:
        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match=message),
        ):
            RefundService.refund_order(order, **kwargs)
        assert stripe_api.calls == []
        assert RefundAttempt.objects.filter(order=order).count() == 0

    @pytest.fixture
    def order(self):
        return stripe_withdrawal_order(3, 1)

    @pytest.fixture
    def first(self, order):
        return order.items.order_by("pk")[0]

    @pytest.fixture
    def second(self, order):
        return order.items.order_by("pk")[1]

    def test_the_statement_of_another_order(self, order, first):
        other = stripe_withdrawal_order(1)
        statement = _accepted(other, (other.items.get(), 1))

        self._refused(
            order,
            "not on this order",
            lines=[(first, 1)],
            withdrawal=statement,
        )

    @pytest.mark.parametrize(
        ("status", "label"),
        [
            (OrderWithdrawalStatus.SUBMITTED, "Submitted"),
            (OrderWithdrawalStatus.REJECTED, "Rejected"),
            (OrderWithdrawalStatus.REFUNDED, "Refunded"),
        ],
    )
    def test_a_statement_that_is_not_accepted(
        self, order, first, status, label
    ):
        statement = _submit(order, (first, 1))
        OrderWithdrawal.objects.filter(pk=statement.pk).update(
            status=status,
            refunded_by=OrderWithdrawalRefundedBy.STAFF
            if status == OrderWithdrawalStatus.REFUNDED
            else "",
        )

        self._refused(
            order,
            f"Only an accepted withdrawal statement.*is {label}",
            lines=[(first, 1)],
            withdrawal=statement,
        )

    def test_a_line_that_is_not_on_the_statement(self, order, first, second):
        statement = _accepted(order, (first, 1))

        self._refused(
            order,
            "not on the withdrawal statement",
            lines=[(second, 1)],
            withdrawal=statement,
        )

    def test_more_units_than_the_statement_has_left(self, order, first):
        statement = _accepted(order, (first, 2))

        self._refused(
            order,
            "only 2 unit.* of a line left to refund, and 3 were asked",
            lines=[(first, 3)],
            withdrawal=statement,
        )

    def test_the_units_a_refund_for_it_already_took(self, order, first):
        statement = _accepted(order, (first, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=statement
            )
        shares = RefundAttempt.objects.filter(order=order).count()

        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match="only 1 unit"),
        ):
            RefundService.refund_order(
                order, lines=[(first, 2)], withdrawal=statement
            )

        assert stripe_api.calls == []
        assert RefundAttempt.objects.filter(order=order).count() == shares

    def test_a_goodwill_amount(self, order, first):
        statement = _accepted(order, (first, 1))

        self._refused(
            order,
            "made by its lines",
            amount=Money("5.00", "EUR"),
            withdrawal=statement,
        )

    def test_the_shipping_alone(self, order, first):
        statement = _accepted(order, (first, 1))

        self._refused(
            order,
            "made by its lines",
            include_shipping=True,
            withdrawal=statement,
        )

    def test_a_retry(self, order, first):
        statement = _accepted(order, (first, 1))
        pending = _pending_refund(order, first, 1)
        shares = RefundAttempt.objects.filter(order=order).count()

        with (
            FakeStripeRefunds() as stripe_api,
            pytest.raises(PaymentError, match="give no withdrawal statement"),
        ):
            RefundService.refund_order(
                order, retry_request_id=pending.request_id, withdrawal=statement
            )

        assert stripe_api.calls == []
        assert RefundAttempt.objects.filter(order=order).count() == shares


class TestUnitsOfACentMoreOrLess:
    """Three units worth 10.01 together: 3.34, 3.33 and 3.34 in the order they
    are refunded. A refund that leaves the count (declined, or reported
    failed) must not move the units of the refunds made after it (#1108)."""

    @pytest.fixture
    def order(self):
        order = stripe_withdrawal_order(3)
        order.items.update(discount_allocation=Money("19.99", "EUR"))
        type(order).objects.filter(pk=order.pk).update(
            discount_amount=Money("19.99", "EUR"),
            amount_due=Money("10.01", "EUR"),
        )
        order.payment_transactions.update(amount=Money("10.01", "EUR"))
        order.refresh_from_db()
        return order

    @pytest.fixture
    def item(self, order):
        return order.items.get()

    @staticmethod
    def _decline(attempt: RefundAttempt) -> None:
        RefundAttempt.objects.filter(pk=attempt.pk).update(
            status=RefundAttemptStatus.DECLINED
        )

    def test_a_refund_declined_before_it_leaves_the_statement_paid(
        self, order, item
    ):
        earlier = _pending_refund(order, item, 1)
        withdrawal = _accepted(order, (item, 1))
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )
        assert earlier.amount == Money("3.34", "EUR")
        assert stripe_api.amounts == [333]

        self._decline(earlier)

        assert statement_refund_room(order, withdrawal, settled_only=True) == {
            item.pk: 0
        }
        assert paid_units(order)[item.pk].by_statement == {withdrawal.pk: 1}
        assert paid_units(order)[item.pk].total == 1
        # Two units are open: the declined refund's and the third.
        assert _open(order) == {item.pk: 2}

    def test_the_units_left_are_still_worth_what_the_line_has_left(
        self, order, item
    ):
        earlier = _pending_refund(order, item, 1)
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, lines=[(item, 1)])
            self._decline(earlier)

            with pytest.raises(
                PaymentError, match="3 unit.*1 already paid back"
            ):
                RefundService.refund_order(order, lines=[(item, 3)])
            RefundService.refund_order(order, lines=[(item, 2)])

        assert stripe_api.amounts == [333, 668]
        assert paid_units(order)[item.pk].total == 3
        assert held_values(order).goods == {item.pk: Decimal("10.01")}

    def test_a_refund_for_the_statement_declined_gives_only_its_unit_back(
        self, order, item
    ):
        withdrawal = _accepted(order, (item, 1))
        own = _pending_refund(order, item, 1, withdrawal=withdrawal)
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        self._decline(own)

        assert paid_units(order)[item.pk].by_statement == {None: 1}
        assert statement_refund_room(order, withdrawal) == {item.pk: 1}


class TestARefundOfSeveralShares:
    """Ten-euro units over two charges of 15.00: a refund of two units is a
    share of 15.00 and one of 5.00, each carrying the request's two units."""

    def _two_shares(self, order, item, **kwargs):
        _pending_refund(order, item, 2, **kwargs)
        # The second charge was never called, so its share was declined; here
        # both calls are in flight.
        shares = RefundAttempt.objects.filter(order=order).order_by("pk")
        shares.update(status=RefundAttemptStatus.PENDING)
        return list(shares)

    def test_its_units_count_once(self):
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()

        self._two_shares(order, item)

        assert paid_units(order)[item.pk].by_statement == {None: 2}

    def test_a_declined_share_leaves_the_units_the_rest_pays(self):
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()
        _first, second = self._two_shares(order, item)

        RefundAttempt.objects.filter(pk=second.pk).update(
            status=RefundAttemptStatus.DECLINED
        )

        # 15.00 pays one unit and half of the next.
        assert paid_units(order)[item.pk].by_statement == {None: 1}

    def test_a_later_refund_completes_the_unit_a_share_left_half_paid(self):
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 1))
        first, second = self._two_shares(order, item)
        RefundAttempt.objects.filter(pk=first.pk).update(
            status=RefundAttemptStatus.SETTLED
        )
        RefundAttempt.objects.filter(pk=second.pk).update(
            status=RefundAttemptStatus.DECLINED
        )

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )

        # 5.00 on top of the half already paid is the statement's unit.
        assert sum(stripe_api.amounts) == 500
        assert paid_units(order)[item.pk].by_statement == {
            None: 1,
            withdrawal.pk: 1,
        }
        assert paid_units(order)[item.pk].total == 2

        # Without the half it stood on, its 5.00 pays for no unit.
        RefundAttempt.objects.filter(pk=first.pk).update(
            status=RefundAttemptStatus.DECLINED
        )
        assert paid_units(order)[item.pk].by_statement == {}
        assert statement_refund_room(order, withdrawal) == {item.pk: 1}


class TestSettlingAStatement:
    def test_it_is_refunded_once_the_refund_settled(self):
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))

        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=withdrawal
            )

        # The settled refund moved it (``refund_attempt_settled``).
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_a_refund_whose_result_arrived_later_settles_it(self):
        # The provider call was lost; the provider's webhook books it later.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        pending = _pending_refund(order, item, 2, withdrawal=withdrawal)

        RefundService.book_refund(
            order,
            charge=pending.charge,
            amount=pending.amount,
            reference="re_reported_later",
        )

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_it_stays_accepted_while_the_refund_is_pending(self):
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        _pending_refund(order, item, 2, withdrawal=withdrawal)

        assert WithdrawalService.settle_if_refunded(withdrawal) is False
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED

    def test_it_stays_accepted_while_a_unit_is_not_refunded(self):
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )

        assert WithdrawalService.settle_if_refunded(withdrawal) is False
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED

    def test_a_refund_for_no_statement_does_not_settle_it(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        assert WithdrawalService.settle_if_refunded(withdrawal) is False

    def test_a_statement_that_is_not_accepted_is_left_alone(self):
        order = stripe_withdrawal_order(1)
        item = order.items.get()
        withdrawal = _submit(order, (item, 1))

        assert WithdrawalService.settle_if_refunded(withdrawal) is False
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.SUBMITTED

    def test_a_line_refunded_in_full_without_the_link_settles_it(self):
        # A refund made for no statement still pays back every unit of the
        # line, so no unit of the statement is left unpaid: the statement
        # must not stay ACCEPTED for good.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 2)])

        assert statement_refund_room(order, withdrawal) == {item.pk: 0}
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_a_statement_room_is_never_more_than_its_line_has_left(self):
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 2)])

        # Two of three units paid back for no statement: one is left to pay.
        assert statement_refund_room(order, withdrawal) == {item.pk: 1}

    def test_a_restock_alone_does_not_settle_it(self):
        # Goods back on the shelf are not money back to the customer.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))

        WithdrawalService.record_restock(order, withdrawal.pk, {item.pk: 2})

        assert WithdrawalService.settle_if_refunded(withdrawal) is False
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED

    def test_the_goods_restocked_first_then_refunded_settle_it(self):
        # The usual order: the parcel comes back and is restocked for the
        # statement, then the money goes back for the same units.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        WithdrawalService.record_restock(order, withdrawal.pk, {item.pk: 2})

        with FakeStripeRefunds():
            result = RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=withdrawal
            )

        assert result.complete
        assert statement_refund_room(order, withdrawal) == {item.pk: 0}
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_a_part_of_its_refund_still_pending_does_not_settle_it(self):
        # The statement's refund of two units takes 15.00 of the first
        # charge and 5.00 of the second. While the first share is pending,
        # no unit of it is paid, though the second share settled and its
        # value completes the second unit.
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        _pending_refund(order, item, 2, withdrawal=withdrawal)
        first, second = RefundAttempt.objects.filter(
            withdrawal=withdrawal
        ).order_by("pk")
        RefundAttempt.objects.filter(pk=second.pk).update(
            status=RefundAttemptStatus.SETTLED
        )

        assert statement_refund_room(order, withdrawal, settled_only=True) == {
            item.pk: 2
        }
        assert statement_refund_room(order, withdrawal) == {item.pk: 0}
        assert first.status == RefundAttemptStatus.PENDING

    def test_valued_against_the_whole_order(self):
        # A statement of one line of two: the line values come from every
        # line of the order, whose snapshots add up to its discount only
        # together.
        order = stripe_withdrawal_order(1, 1)
        order.items.update(discount_allocation=Money("1.00", "EUR"))
        type(order).objects.filter(pk=order.pk).update(
            discount_amount=Money("2.00", "EUR"),
            amount_due=Money("18.00", "EUR"),
        )
        order.payment_transactions.update(amount=Money("18.00", "EUR"))
        order.refresh_from_db()
        first, _second = order.items.order_by("pk")
        withdrawal = _accepted(order, (first, 1))

        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(first, 1)], withdrawal=withdrawal
            )

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED

    def test_mark_refunded_is_the_staff_word(self):
        # Money paid back outside a refund made for the statement (a refund
        # in the provider's dashboard) cannot be tied to it: staff record it.
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))

        WithdrawalService.mark_refunded(withdrawal)

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED
        assert withdrawal.refunded_by == OrderWithdrawalRefundedBy.STAFF


class TestReopeningAStatement:
    def test_a_refund_reported_failed_reopens_it(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=withdrawal
            )
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED
        attempt = RefundAttempt.objects.get(withdrawal=withdrawal)

        RefundService.book_refund_reversal(
            order,
            charge=attempt.charge,
            amount=attempt.amount,
            reference=attempt.refund.provider_reference,
        )
        assert WithdrawalService.reopen_if_unpaid(withdrawal) is True

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED
        assert statement_refund_room(order, withdrawal) == {item.pk: 2}

    def test_a_statement_still_paid_for_stays_refunded(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 2)], withdrawal=withdrawal
            )

        assert WithdrawalService.reopen_if_unpaid(withdrawal) is False
        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REFUNDED


class TestWhatMadeItRefunded:
    """``refunded_by`` is set exactly while a statement is refunded; the
    database refuses anything else."""

    @pytest.mark.parametrize(
        ("status", "refunded_by"),
        [
            (OrderWithdrawalStatus.REFUNDED, ""),
            (OrderWithdrawalStatus.ACCEPTED, OrderWithdrawalRefundedBy.STAFF),
        ],
    )
    def test_the_two_never_disagree(self, status, refunded_by):
        order = stripe_withdrawal_order(1)
        withdrawal = _accepted(order, (order.items.get(), 1))

        with (
            pytest.raises(
                IntegrityError, match="order_withdrawal_refunded_by_status"
            ),
            transaction.atomic(),
        ):
            OrderWithdrawal.objects.filter(pk=withdrawal.pk).update(
                status=status, refunded_by=refunded_by
            )


class TestRejectingAStatement:
    def test_a_refund_made_for_it_forbids_it(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 2))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )

        with pytest.raises(WithdrawalStatusError, match="cannot be rejected"):
            WithdrawalService.reject(withdrawal, "Sent twice")

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.ACCEPTED
        assert withdrawal.staff_note == ""

    def test_a_pending_refund_made_for_it_forbids_it(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 1))
        _pending_refund(order, item, 1, withdrawal=withdrawal)

        with pytest.raises(WithdrawalStatusError, match="cannot be rejected"):
            WithdrawalService.reject(withdrawal, "Sent twice")

    def test_a_declined_refund_made_for_it_does_not(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 1))
        pending = _pending_refund(order, item, 1, withdrawal=withdrawal)
        RefundAttempt.objects.filter(pk=pending.pk).update(
            status=RefundAttemptStatus.DECLINED
        )

        WithdrawalService.reject(withdrawal, "Sent twice")

        withdrawal.refresh_from_db()
        assert withdrawal.status == OrderWithdrawalStatus.REJECTED
        assert _open(order) == {item.pk: 2}

    def test_a_restock_recorded_on_it_forbids_it(self):
        order = stripe_withdrawal_order(2)
        item = order.items.get()
        withdrawal = _accepted(order, (item, 1))
        WithdrawalService.record_restock(order, withdrawal.pk, {item.pk: 1})

        with pytest.raises(WithdrawalStatusError, match="cannot be rejected"):
            WithdrawalService.reject(withdrawal, "Sent twice")

    def test_a_refund_made_for_another_statement_does_not(self):
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        first = _accepted(order, (item, 1))
        second = _accepted(order, (item, 1))
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=first
            )

        WithdrawalService.reject(second, "Sent twice")

        second.refresh_from_db()
        assert second.status == OrderWithdrawalStatus.REJECTED


class TestRecordingARestock:
    @pytest.fixture
    def order(self):
        return stripe_withdrawal_order(3, 2)

    @pytest.fixture
    def lines(self, order):
        return list(order.items.order_by("pk"))

    def test_the_units_are_counted_on_the_line(self, order, lines):
        first, _second = lines
        withdrawal = _accepted(order, (first, 2))

        WithdrawalService.record_restock(order, withdrawal.pk, {first.pk: 1})
        WithdrawalService.record_restock(order, withdrawal.pk, {first.pk: 1})

        [line] = withdrawal.items.all()
        assert line.restocked == 2

    def test_more_than_the_line_has_is_refused_and_writes_nothing(
        self, order, lines
    ):
        first, second = lines
        withdrawal = _accepted(order, (first, 2), (second, 1))

        with pytest.raises(ValidationError, match="only 1 unit"):
            WithdrawalService.record_restock(
                order, withdrawal.pk, {first.pk: 1, second.pk: 2}
            )

        assert [line.restocked for line in withdrawal.items.all()] == [0, 0]

    def test_a_second_restock_past_the_line_is_refused(self, order, lines):
        first, _second = lines
        withdrawal = _accepted(order, (first, 2))
        WithdrawalService.record_restock(order, withdrawal.pk, {first.pk: 2})

        with pytest.raises(ValidationError, match="only 0 unit"):
            WithdrawalService.record_restock(
                order, withdrawal.pk, {first.pk: 1}
            )

    def test_a_line_that_is_not_on_the_statement_is_refused(self, order, lines):
        first, second = lines
        withdrawal = _accepted(order, (first, 1))

        with pytest.raises(ValidationError, match="not on the withdrawal"):
            WithdrawalService.record_restock(
                order, withdrawal.pk, {second.pk: 1}
            )

    def test_a_rejected_statement_takes_none(self, order, lines):
        first, _second = lines
        withdrawal = _submit(order, (first, 1))
        WithdrawalService.reject(withdrawal, "Sent twice")

        with pytest.raises(ValidationError, match="rejected statement"):
            WithdrawalService.record_restock(
                order, withdrawal.pk, {first.pk: 1}
            )

    def test_the_statement_of_another_order_is_refused(self, order, lines):
        other = stripe_withdrawal_order(1)
        withdrawal = _accepted(other, (other.items.get(), 1))

        with pytest.raises(ValidationError, match="not on this order"):
            WithdrawalService.record_restock(
                order, withdrawal.pk, {lines[0].pk: 1}
            )
