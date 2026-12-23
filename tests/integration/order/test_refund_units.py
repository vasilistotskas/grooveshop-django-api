"""Which units of an order line its refunds have paid for
(``order.refunds.refund_lines.paid_units``), whatever becomes of each refund's
shares: units a cent apart, refunds split over charges, shares declined, a
refund reported failed (#1108).

Only Stripe is faked (``FakeStripeRefunds``): the claim, the shares and the
credit allocations are the real ones.
"""

from __future__ import annotations

import itertools
import random
from decimal import ROUND_UP, Decimal
from uuid import uuid4

import pytest
import stripe
from django.db import connection
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.withdrawal import (
    OrderWithdrawalStatus,
)
from order.exceptions import PaymentError
from order.models import CreditAllocation, OrderWithdrawal
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.refund_lines import (
    NO_UNITS,
    paid_units,
    statement_refund_room,
)
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.withdrawals import (
    accepted_statement,
    open_units,
    pending_refund,
    stripe_withdrawal_order,
)

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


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
        earlier = pending_refund(order, item, 1)
        withdrawal = accepted_statement(order, (item, 1))
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(item, 1)], withdrawal=withdrawal
            )
        assert earlier.amount == Money("3.34", "EUR")
        assert stripe_api.amounts == [333]

        self._decline(earlier)

        assert statement_refund_room(order, withdrawal) == {item.pk: 0}
        assert paid_units(order)[item.pk].by_statement == {withdrawal.pk: 1}
        assert paid_units(order)[item.pk].total == 1
        # Two units are open: the declined refund's and the third.
        assert open_units(order) == {item.pk: 2}

    def test_the_units_left_are_still_worth_what_the_line_has_left(
        self, order, item
    ):
        earlier = pending_refund(order, item, 1)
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
        assert paid_units(order)[item.pk].held == Decimal("10.01")

    def test_a_refund_for_the_statement_declined_gives_only_its_unit_back(
        self, order, item
    ):
        withdrawal = accepted_statement(order, (item, 1))
        own = pending_refund(order, item, 1, withdrawal=withdrawal)
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])

        self._decline(own)

        assert paid_units(order)[item.pk].by_statement == {None: 1}
        assert statement_refund_room(order, withdrawal) == {item.pk: 1}


class TestARefundOfSeveralShares:
    """Ten-euro units over two charges of 15.00: a refund of two units is a
    share of 15.00 and one of 5.00, each carrying the request's two units."""

    def _two_shares(self, order, item, **kwargs):
        pending_refund(order, item, 2, **kwargs)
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

    @pytest.mark.parametrize("for_a_statement", [True, False])
    def test_a_later_refund_completes_the_unit_a_share_left_half_paid(
        self, for_a_statement
    ):
        order = stripe_withdrawal_order(3, charges=2)
        item = order.items.get()
        withdrawal = (
            accepted_statement(order, (item, 3)) if for_a_statement else None
        )
        owner = withdrawal.pk if withdrawal else None
        first, second = self._two_shares(order, item, withdrawal=withdrawal)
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

        # 5.00 on top of the half already paid is the second unit.
        assert sum(stripe_api.amounts) == 500
        assert paid_units(order)[item.pk].by_statement == {owner: 2}
        assert paid_units(order)[item.pk].total == 2

        # Without the half it stood on, its 5.00 pays for no unit.
        RefundAttempt.objects.filter(pk=first.pk).update(
            status=RefundAttemptStatus.DECLINED
        )
        assert paid_units(order)[item.pk].by_statement == {}


def _line_worth(quantity: int, *charges: str):
    """An order of one line of *quantity* units, worth what the *charges*
    that paid for it add up to."""
    worth = sum((Decimal(charge) for charge in charges), Decimal(0))
    order = stripe_withdrawal_order(quantity, charges=len(charges))
    price = (worth / quantity).to_integral_value(ROUND_UP)
    discount = Money(price * quantity - worth, "EUR")
    order.items.update(price=Money(price, "EUR"), discount_allocation=discount)
    type(order).objects.filter(pk=order.pk).update(
        discount_amount=discount, amount_due=Money(worth, "EUR")
    )
    for payment, charge in zip(
        order.payment_transactions.order_by("pk"), charges, strict=True
    ):
        payment.amount = Money(charge, "EUR")
        payment.save(update_fields=["amount"])
    order.refresh_from_db()
    return order, order.items.get()


def _claim(order, item, units, withdrawal=None) -> list[RefundAttempt]:
    """A refund whose every share is still in flight."""
    last = pending_refund(order, item, units, withdrawal=withdrawal)
    # A share after the one whose answer was lost was never sent, so it was
    # declined: here each has been sent and none has been answered.
    shares = RefundAttempt.objects.filter(request_id=last.request_id)
    shares.update(status=RefundAttemptStatus.PENDING)
    return list(shares.order_by("pk"))


def _settle(*shares: RefundAttempt) -> None:
    for share in shares:
        RefundBooking.book_share(
            share.order, share, share.amount, f"re_{uuid4().hex}", ""
        )


def _decline(*shares: RefundAttempt) -> None:
    for share in shares:
        refund_reconciliation._decline(share, "declined")


def _refunded(statement: OrderWithdrawal) -> bool:
    """Whether it is refunded; the only other status here is accepted."""
    statement.refresh_from_db()
    assert statement.status in {
        OrderWithdrawalStatus.ACCEPTED,
        OrderWithdrawalStatus.REFUNDED,
    }
    return statement.status == OrderWithdrawalStatus.REFUNDED


def _refund(order, item, units, withdrawal=None) -> list[int]:
    """A refund the provider makes at once: the cents of its shares."""
    # Each call is a Stripe of its own here, so it names its refunds its way:
    # two refunds of one order never have the same id.
    with FakeStripeRefunds(id_prefix=f"re_{uuid4().hex}") as stripe_api:
        RefundService.refund_order(
            order, lines=[(item, units)], withdrawal=withdrawal
        )
    return stripe_api.amounts


class TestARefundKeepsItsUnits:
    """A refund that holds all it claimed has paid for the units it asked
    for, whatever became of the refunds around it; one that lost a share has
    not (#1108)."""

    def test_a_statement_is_not_paid_with_the_money_of_another_refund(self):
        """A refund that lost a share leaves half a unit paid, and the next
        one pays the other half. That unit is not the statement's: a share of
        its own refund that fails is still owed."""
        order, item = _line_worth(3, "15.00", "15.00")
        statement = accepted_statement(order, (item, 2))
        lost, paid = _claim(order, item, 2)
        _decline(lost)
        _settle(paid)
        assert _refund(order, item, 1) == [500]
        assert paid_units(order)[item.pk].by_statement == {None: 1}

        first, second = _claim(order, item, 2, statement)
        _settle(first)
        _decline(second)

        assert paid_units(order)[item.pk].by_statement == {
            None: 1,
            statement.pk: 1,
        }
        assert statement_refund_room(order, statement) == {item.pk: 1}
        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.ACCEPTED

    def test_a_dearer_refund_declined_before_it_leaves_it_paid(self):
        """Five units worth 50.01: the refund for the statement was priced
        9.99 beside the two before it, and it is a unit on its own."""
        order, item = _line_worth(5, "50.01")
        statement = accepted_statement(order, (item, 1))
        two = _claim(order, item, 2)
        one = _claim(order, item, 1)
        _decline(*two)

        assert _refund(order, item, 1, statement) == [999]

        statement.refresh_from_db()
        assert statement.status == OrderWithdrawalStatus.REFUNDED
        _decline(*one)
        assert statement_refund_room(order, statement) == {item.pk: 0}

    def test_refunds_declined_on_both_sides_leave_it_paid(self):
        order, item = _line_worth(4, "40.02")
        statement = accepted_statement(order, (item, 2))
        first, second, third = [_claim(order, item, 1) for _ in range(3)]
        _decline(*second)
        assert _refund(order, item, 2, statement) == [2000]
        assert statement_refund_room(order, statement) == {item.pk: 0}

        _decline(*first, *third)

        assert statement_refund_room(order, statement) == {item.pk: 0}
        assert paid_units(order)[item.pk].total == 2

    def test_the_last_cent_is_still_owed(self):
        order, item = _line_worth(3, "10.00", "0.01")
        statement = accepted_statement(order, (item, 1))
        assert _refund(order, item, 1) == [334]
        assert _refund(order, item, 1) == [333]
        most, cent = _claim(order, item, 1, statement)
        assert cent.amount == Money("0.01", "EUR")
        _settle(most)
        _decline(cent)

        assert statement_refund_room(order, statement) == {item.pk: 1}
        assert _refund(order, item, 1, statement) == [1]
        assert statement_refund_room(order, statement) == {item.pk: 0}
        assert paid_units(order)[item.pk].held == Decimal("10.01")

    def test_two_refunds_for_a_statement_that_each_lost_a_share(self):
        """15.00 of 30.00 each: one whole unit of the statement's six each,
        and two halves that pay for one more together."""
        order, item = _line_worth(7, "15.00", "15.00", "15.00", "25.00")
        statement = accepted_statement(order, (item, 6))
        kept, lost = _claim(order, item, 3, statement)
        also_kept, also_lost = _claim(order, item, 3, statement)
        _decline(lost, also_lost)
        _settle(kept, also_kept)

        assert paid_units(order)[item.pk].by_statement == {statement.pk: 3}
        assert statement_refund_room(order, statement) == {item.pk: 3}
        assert sum(_refund(order, item, 3, statement)) == 3000
        assert _refunded(statement)
        assert paid_units(order)[item.pk].held == Decimal("60.00")

    def test_a_left_over_is_not_lent_to_another_statement(self):
        """5.00 left over for one statement is nothing to the other: each is
        refunded what it is owed, in either order."""
        order, item = _line_worth(4, "15.00", "25.00")
        first = accepted_statement(order, (item, 2))
        second = accepted_statement(order, (item, 1))
        kept, lost = _claim(order, item, 2, first)
        _decline(lost)
        _settle(kept)

        assert sum(_refund(order, item, 1, second)) == 1000
        assert _refunded(second)
        assert statement_refund_room(order, first) == {item.pk: 1}
        assert sum(_refund(order, item, 1, first)) == 500
        assert _refunded(first)
        assert paid_units(order)[item.pk].held == Decimal("30.00")

    def test_the_halves_two_statements_are_owed_are_both_refunded(self):
        order, item = _line_worth(5, "15.00", "10.00", "15.00", "10.00")
        statements = [accepted_statement(order, (item, 2)) for _ in range(2)]
        lost = []
        for statement in statements:
            shares = _claim(order, item, 2, statement)
            [small] = [s for s in shares if s.amount == Money("5.00", "EUR")]
            lost.append(small)
            _settle(*(share for share in shares if share != small))
        _decline(*lost)

        first, second = statements
        assert paid_units(order)[item.pk].by_statement == {
            first.pk: 1,
            second.pk: 1,
        }
        assert paid_units(order)[item.pk].total == 2
        for statement in statements:
            assert statement_refund_room(order, statement) == {item.pk: 1}
            assert sum(_refund(order, item, 1, statement)) == 500
            assert _refunded(statement)
        assert paid_units(order)[item.pk].held == Decimal("40.00")

    def test_a_unit_paid_by_left_overs_is_not_open_to_withdraw(self):
        """Two refunds for no statement that each lost half a unit paid one of
        the four: it is no unit of a statement made later, however the
        customer splits the rest."""
        order, item = _line_worth(4, "5.00", "10.00", "25.00")
        shares = [_claim(order, item, 1) for _ in range(2)]
        _settle(*(kept for kept, _lost in shares))
        _decline(*(lost for _kept, lost in shares))

        assert paid_units(order)[item.pk].by_statement == {None: 1}
        assert open_units(order) == {item.pk: 3}

        statement = accepted_statement(order, (item, 1))
        assert open_units(order) == {item.pk: 2}
        assert statement_refund_room(order, statement) == {item.pk: 1}

    @pytest.mark.parametrize("ends", ["rejected", "refunded by hand"])
    def test_another_statement_changes_nothing_about_it(self, ends):
        """The second statement has had 10.00 of its 20.00 as two left-over
        halves. An older statement that has had nothing changes nothing about
        it, whatever becomes of that one."""
        order, item = _line_worth(4, "5.00", "10.00", "25.00")
        older = accepted_statement(order, (item, 1))
        if ends == "refunded by hand":
            WithdrawalService.mark_refunded(older)
        statement = accepted_statement(order, (item, 2))
        shares = [_claim(order, item, 1, statement) for _ in range(2)]
        _settle(*(kept for kept, _lost in shares))
        _decline(*(lost for _kept, lost in shares))

        assert statement_refund_room(order, statement) == {item.pk: 1}
        assert statement_refund_room(order, older) == {item.pk: 1}
        assert sum(_refund(order, item, 1, statement)) == 1000
        assert _refunded(statement)
        if ends == "rejected":
            WithdrawalService.reject(older, "Not returned")

        assert statement_refund_room(order, statement) == {item.pk: 0}
        assert paid_units(order)[item.pk].held == Decimal("20.00")
        assert open_units(order) == {item.pk: 2 if ends == "rejected" else 1}

    def test_the_last_units_take_what_the_line_has_left(self):
        """A refund for no statement lost half its unit, so a statement for
        the whole line gets 15.00 of its 20.00 and is closed by the line being
        paid back. When the 5.00 comes back to the store, it is owed again."""
        order, item = _line_worth(2, "5.00", "15.00")
        kept, lost = _claim(order, item, 1)
        _settle(kept)
        _decline(lost)
        statement = accepted_statement(order, (item, 2))

        assert sum(_refund(order, item, 2, statement)) == 1500
        assert paid_units(order)[item.pk].in_full
        assert _refunded(statement)

        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND, amount=Money("5.00", "EUR")
        )
        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=refund.amount,
            reference=refund.provider_reference,
        )
        WithdrawalService.recheck_statements(order.pk)

        assert not _refunded(statement)
        assert statement_refund_room(order, statement) == {item.pk: 1}
        assert sum(_refund(order, item, 1, statement)) == 500
        assert _refunded(statement)
        assert paid_units(order)[item.pk].held == Decimal("20.00")

    def test_a_line_paid_back_in_full_has_no_unit_open(self):
        """Three units at 8.51 lost their last cent, and the fourth took the
        2.84 the line had left: no request paid for one of the units, and yet
        there is nothing more to withdraw."""
        order, item = _line_worth(4, "0.01", "11.33")
        shares = _claim(order, item, 3)
        [cent] = [s for s in shares if s.amount == Money("0.01", "EUR")]
        _settle(*(share for share in shares if share != cent))
        _decline(cent)
        assert open_units(order) == {item.pk: 2}

        statement = accepted_statement(order, (item, 1))
        last = _claim(order, item, 1, statement)
        assert sum(share.amount.amount for share in last) == Decimal("2.84")

        assert paid_units(order)[item.pk].by_statement == {
            None: 2,
            statement.pk: 1,
        }
        assert open_units(order) == {}

    def test_a_cent_of_rounding_keeps_no_statement_waiting(self):
        """Six units worth 56.89. Three lost a share, and the refund after it
        left a cent over, so the line has 9.48 for the last unit and not 9.49:
        that pays for it, whatever becomes of the others."""
        order, item = _line_worth(6, "14.17", "42.72")
        statement = accepted_statement(order, (item, 1))
        kept, lost = _claim(order, item, 3)
        assert kept.amount == Money("14.17", "EUR")
        whole = [share for _ in range(3) for share in _claim(order, item, 1)]
        _decline(lost)
        [rest] = _claim(order, item, 1)
        assert rest.amount == Money("4.80", "EUR")
        assert paid_units(order)[item.pk].spare[None] == Decimal("0.01")
        _settle(kept, *whole)

        assert _refund(order, item, 1, statement) == [948]
        assert _refunded(statement)

        _decline(rest)
        assert _refunded(statement)
        assert statement_refund_room(order, statement) == {item.pk: 0}

    def test_a_unit_half_paid_at_the_dearer_price_is_completed(self):
        """Three units worth 10.01: a refund of 3.34 lost a cent, and the one
        after it took the other 3.34, so the unit left half paid stands where
        the line gives 3.33. It still takes its cent."""
        order, item = _line_worth(3, "3.33", "6.68")
        statement = accepted_statement(order, (item, 1))
        kept, lost = _claim(order, item, 1, statement)
        assert lost.amount == Money("0.01", "EUR")
        _settle(kept)
        _decline(lost)
        assert _refund(order, item, 1) == [334]

        assert statement_refund_room(order, statement) == {item.pk: 1}
        assert _refund(order, item, 1, statement) == [1]
        assert _refunded(statement)
        assert _refund(order, item, 1) == [333]
        assert paid_units(order)[item.pk].held == Decimal("10.01")

    @pytest.mark.parametrize("answer", ["settled", "declined"])
    def test_a_statement_closes_on_its_own_refunds_alone(self, answer):
        """Its refund settled while another of the line is in flight: it is
        closed then, and no answer to the other one changes that."""
        order, item = _line_worth(4, "5.00", "15.00", "20.00")
        statement = accepted_statement(order, (item, 1))
        kept, lost = _claim(order, item, 1)
        _settle(kept)
        _decline(lost)
        in_flight = _claim(order, item, 1)
        own = _claim(order, item, 1, statement)

        _settle(*own)
        assert _refunded(statement)

        (_settle if answer == "settled" else _decline)(*in_flight)
        assert _refunded(statement)
        assert statement_refund_room(order, statement) == {item.pk: 0}

    @pytest.mark.parametrize("answer", ["declined", "refused"])
    def test_a_refund_declined_has_the_statements_looked_at(self, answer):
        """A share that is a cent of rounding can be the last answer a
        statement waits for, so a decline has the order's statements compared
        too. Here one left ACCEPTED although its line had been paid back, as
        the releases before django#1115 left it."""
        order = stripe_withdrawal_order(1, 1)
        paid, other = order.items.order_by("pk")
        statement = WithdrawalService.submit(
            order,
            key=uuid4(),
            full_name="Maria Papadopoulou",
            lines=[(paid.pk, 1)],
        )
        _refund(order, paid, 1)
        OrderWithdrawal.objects.filter(pk=statement.pk).update(
            status=OrderWithdrawalStatus.ACCEPTED
        )
        assert not _refunded(statement)

        if answer == "declined":
            _decline(*_claim(order, other, 1))
        else:
            refused = stripe.InvalidRequestError("refused", "charge")
            with FakeStripeRefunds(fail_with=refused):
                result = RefundService.refund_order(order, lines=[(other, 1)])
            assert result.declined is not None

        assert _refunded(statement)

    def test_a_line_only_a_pending_refund_completes_closes_no_statement(self):
        order, item = _line_worth(2, "10.00", "10.00")
        statement = accepted_statement(order, (item, 1))
        _settle(*_claim(order, item, 1))
        last = _claim(order, item, 1)
        assert paid_units(order)[item.pk].total == 2
        WithdrawalService.recheck_statements(order.pk)
        assert not _refunded(statement)

        _settle(*last)

        assert _refunded(statement)

    def test_a_line_with_cents_to_come_has_a_unit_to_refund_them_with(self):
        """Three refunds that each lost a share round their units down by a
        part of a cent, and the units counted add up to the whole line while
        0.02 of it is still owed."""
        order, item = _line_worth(
            7, "0.01", "0.75", "2.23", "2.37", "8.22", "0.02"
        )
        other = accepted_statement(order, (item, 1))
        statement = accepted_statement(order, (item, 3))

        def without(shares, amount):
            [lost] = [s for s in shares if s.amount == Money(amount, "EUR")]
            _decline(lost)

        first = _claim(order, item, 3)
        _claim(order, item, 1, other)
        last = _claim(order, item, 3, statement)
        without(first, "0.75")
        _claim(order, item, 1)
        without(first, "0.47")
        _claim(order, item, 1)
        without(last, "0.02")
        _settle(*RefundAttempt.objects.filter(order=order, status="PENDING"))

        paid = paid_units(order)[item.pk]
        assert paid.held == Decimal("13.58")
        assert paid.total == 6
        assert statement_refund_room(order, statement) == {item.pk: 1}
        assert _refund(order, item, 1, statement) == [2]
        assert paid_units(order)[item.pk].total == 7

    def test_a_refund_reported_failed_in_part_keeps_the_units_left(self):
        order, item = _line_worth(3, "30.00")
        statement = accepted_statement(order, (item, 3))
        _refund(order, item, 3, statement)
        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND
        )

        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=Money("12.00", "EUR"),
            reference=refund.provider_reference,
        )
        assert WithdrawalService.reopen_if_unpaid(statement)

        assert statement_refund_room(order, statement) == {item.pk: 2}
        assert _refund(order, item, 2, statement) == [1200]
        assert statement_refund_room(order, statement) == {item.pk: 0}


class TestAShareDeclinedWhileTheNextRefundIsPlanned:
    """A share is declined without the order's lock, so it can happen between
    any two reads of the plan (#1108)."""

    @staticmethod
    def _refund_two_declining_after(read: int) -> tuple[int, bool]:
        """What a refund of two units sends while the share of the one before
        it is declined after the *read*-th read of the order's allocations;
        and whether there was such a read."""
        order = stripe_withdrawal_order(3)
        item = order.items.get()
        before = pending_refund(order, item, 1)
        reads = 0

        def decline_between(execute, sql, params, many, context):
            nonlocal reads
            result = execute(sql, params, many, context)
            if sql.startswith("SELECT") and (
                f'FROM "{CreditAllocation._meta.db_table}"' in sql
            ):
                reads += 1
                if reads == read:
                    RefundAttempt.objects.filter(pk=before.pk).update(
                        status=RefundAttemptStatus.DECLINED
                    )
            return result

        with connection.execute_wrapper(decline_between):
            sent = _refund(order, item, 2)
        return sum(sent), reads >= read

    def test_two_units_are_worth_two_units(self):
        read, sent = 1, []
        while True:
            amount, happened = self._refund_two_declining_after(read)
            if not happened:
                break
            sent.append(amount)
            read += 1

        assert sent
        assert set(sent) == {2000}


class TestRefundsInAnyOrder:
    """Refunds of one line, for statements and for none, over several
    charges, settled and declined share by share in a random order. What must
    hold is said here without the code's own counts."""

    @pytest.mark.parametrize("seed", range(20))
    def test_the_units_follow_the_money(self, seed):
        rng = random.Random(seed)
        quantity = rng.randint(2, 7)
        worth = rng.randint(quantity * 100, quantity * 1000)
        cuts = sorted(rng.sample(range(1, worth), rng.randint(0, 3)))
        charges = [
            f"{(end - start) / 100:.2f}"
            for start, end in itertools.pairwise([0, *cuts, worth])
        ]
        order, item = _line_worth(quantity, *charges)
        statements: list[OrderWithdrawal] = []
        # Each refund: its statement, the units asked, its shares, and
        # whether it took less than its units are worth: one before it for the
        # same statement had left something over (it had lost a part, or
        # leaned itself on one that has since), or the line had less to give.
        refunds: list[tuple[OrderWithdrawal | None, int, list, bool]] = []

        def live(shares):
            return [
                share
                for share in RefundAttempt.objects.filter(
                    pk__in=[s.pk for s in shares]
                )
                if share.status != RefundAttemptStatus.DECLINED
            ]

        def lost_a_part(shares):
            return 0 < len(live(shares)) < len(shares)

        def check():
            paid = paid_units(order).get(item.pk, NO_UNITS)
            held = sum(
                Decimal(share.amount.amount)
                for _s, _u, shares, _l in refunds
                for share in live(shares)
            )
            assert paid.held == held
            assert held * 100 <= worth
            # No unit without its money, but for a cent of rounding each.
            assert paid.total * worth // quantity <= held * 100 + len(refunds)
            for statement in [None, *statements]:
                own = [
                    (units, shares, leaned)
                    for made_for, units, shares, leaned in refunds
                    if made_for == statement
                ]
                whole = sum(
                    units
                    for units, shares, leaned in own
                    if not leaned and len(live(shares)) == len(shares)
                )
                possible = sum(
                    units for units, shares, _leaned in own if live(shares)
                )
                counted = paid.by_statement.get(
                    statement.pk if statement else None, 0
                )
                assert whole <= counted <= possible
                if statement and _refunded(statement):
                    # Closed for good: no answer to another refund takes back
                    # what it was closed on.
                    assert counted == statement.items.get().quantity or (
                        held * 100 == worth
                    )
                if not any(
                    leaned or lost_a_part(shares)
                    for _units, shares, leaned in own
                ):
                    assert counted == whole

        def claim():
            left = quantity - paid_units(order).get(item.pk, NO_UNITS).total
            if not left:
                return
            options: list[tuple[OrderWithdrawal | None, int]] = [(None, left)]
            unclaimed = open_units(order).get(item.pk, 0)
            if unclaimed:
                new = accepted_statement(
                    order, (item, rng.randint(1, unclaimed))
                )
                statements.append(new)
            for statement in statements:
                room = statement_refund_room(order, statement)[item.pk]
                if room:
                    options.append((statement, room))
            statement, room = rng.choice(options)
            units = rng.randint(1, room)
            leaned = any(
                before or lost_a_part(shares)
                for made_for, _u, shares, before in refunds
                if made_for == statement and live(shares)
            )
            shares = _claim(order, item, units, statement)
            took = sum(share.amount.amount * 100 for share in shares)
            less = took < units * worth // quantity
            refunds.append((statement, units, shares, leaned or less))

        def pending():
            return list(
                RefundAttempt.objects.filter(
                    order=order, status=RefundAttemptStatus.PENDING
                ).order_by("pk")
            )

        for _ in range(12):
            waiting = pending()
            if not waiting or rng.random() < 0.45:
                claim()
            else:
                rng.choice([_settle, _decline])(rng.choice(waiting))
            check()
        for share in pending():
            rng.choice([_settle, _decline])(share)
            check()
        paid = paid_units(order).get(item.pk, NO_UNITS)
        assert paid.settled == paid.by_statement

        for statement in statements:
            room = statement_refund_room(order, statement)[item.pk]
            if room:
                assert not _refunded(statement)
                shares = _claim(order, item, room, statement)
                _settle(*shares)
                refunds.append((statement, room, shares, True))
            assert _refunded(statement)
            assert statement_refund_room(order, statement)[item.pk] == 0
            # It has had the worth of its units, not a unit more or less.
            own = sum(
                Decimal(share.amount.amount) * 100
                for made_for, _u, shares, _l in refunds
                if made_for == statement
                for share in live(shares)
            )
            owed = statement.items.get().quantity * worth / quantity
            assert float(own) <= owed + len(refunds)
            assert float(own) >= owed - len(refunds) or (
                paid_units(order)[item.pk].held * 100 == worth
            )
        left = quantity - paid_units(order).get(item.pk, NO_UNITS).total
        if left:
            _refund(order, item, left)
        assert paid_units(order)[item.pk].total == quantity
        assert paid_units(order)[item.pk].held * 100 == worth
