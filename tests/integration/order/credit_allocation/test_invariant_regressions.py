"""The sequences the random runs found, and the rules next to them, one test
each.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import stripe

from admin.dashboard.store import alerts
from order.accounting.chargebacks import (
    decide_chargebacks,
)
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.exceptions import PaymentError
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
    OrderHistory,
    RetailCredit,
)
from order.models.refund_attempt import (
    RefundAttempt,
)
from order.payments.ledger_entries import LedgerEntries
from order.payments.overcharge import Overcharge
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from tests.integration.order.credit_allocation.support import ZERO
from tests.unit.admin.dashboard.test_store_widgets import _context, _superuser
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


# ---------------------------------------------------------------------------
# Regression tests: each sequence below was found by this test's random
# events (PR #530, round 5) and reproduced on 7bfee69ad before its fix.
# ---------------------------------------------------------------------------


def _paid_order():
    order = paid_receipt_order(lines=(("24", "100.00"),))
    return order, order.payment_transactions.get(
        kind=PaymentTransactionKind.CHARGE
    )


def _credited_total(order) -> Decimal:
    return sum(
        (
            Decimal(r["gross"])
            for c in RetailCredit.objects.filter(order=order)
            for r in c.vat_breakdown
        ),
        ZERO,
    )


def test_a_goods_refund_before_a_duplicate_is_not_credited_again():
    """Sale 100, receipt 100, a dashboard refund of 30 (goods, credited).
    The customer then pays 100 again and that 100 is given back. The ledger
    holds 170 against an order that is still for 70: the whole 100 is the
    duplicate, so nothing more is credited (it used to read 70 as excess and
    credit the other 30 again)."""
    order, charge = _paid_order()
    with mydata_enabled(auto_submit=False), FakeAade():
        registered_receipt_of(order)
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("30.00"), reference="re_goods"
        )
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d2"
        )
        order.refresh_from_db()
        assert Overcharge.excess_held(order) == Decimal("100.00")
        assert order.overcharged_at is not None

        RefundBooking.book_refund(
            order, charge=dup, amount=eur("100.00"), reference="re_dup"
        )
        order.refresh_from_db()
        create_pending_credits(order.id)

    assert order.overcharged_at is None
    assert _credited_total(order) == Decimal("30.00")


def test_a_claim_waits_while_an_older_claim_holds_the_duplicate():
    """Sale 100 plus a duplicate 100, receipt 100. Claim C (100) times out
    and holds the excess. A refund of 99 would be decided as goods (C holds
    the excess) and stay credited if C were then declined: it is refused
    before any provider is called. Resuming C itself is allowed, and once C
    is declined the 99 is the duplicate and owes no credit."""
    order, _charge = _paid_order()
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as f,
    ):
        registered_receipt_of(order)
        LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d3"
        )
        f.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(order, amount=eur("100.00"))
        f.fail_with = None
        claim = RefundAttempt.objects.live().get(order=order)

        with pytest.raises(PaymentError, match="waiting for the payment pro"):
            RefundService.refund_order(order, amount=eur("99.00"))
        assert RefundAttempt.objects.filter(order=order).count() == 1

        refund_reconciliation._decline(claim, "declined")
        result = RefundService.refund_order(order, amount=eur("99.00"))
        allocate_credit_sources()
        create_pending_credits(order.id)

    assert result.refunded.amount == Decimal("99.00")
    assert _credited_total(order) == ZERO
    assert not credit_allocation.undecided(order)


def test_resuming_the_claim_that_holds_the_duplicate_is_allowed():
    order, _charge = _paid_order()
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as f,
    ):
        LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d4"
        )
        f.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(order, amount=eur("100.00"))
        f.fail_with = None
        result = RefundService.refund_order(order, amount=eur("100.00"))

    assert result.refunded.amount == Decimal("100.00")
    assert RefundAttempt.objects.filter(order=order).count() == 1


def _receipt_netted_then_reversed():
    """Sale 100, a refund of 40 before the receipt, the receipt issued net
    (60), then the provider reports the 40 failed: the customer kept the
    goods and the receipt is 40 short."""

    order, charge = _paid_order()
    with mydata_enabled(auto_submit=False), FakeAade():
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("40.00"), reference="re_40"
        )
        registered_receipt_of(order)
        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("40.00"), reference="re_40"
        )
        allocate_credit_sources()
        create_pending_credits(order.id)
    return order


def test_a_refund_reversed_after_the_receipt_netted_it_is_flagged():

    order = _receipt_netted_then_reversed()

    assert Invoice.objects.get(order=order).total.amount == Decimal("60.00")
    assert _credited_total(order) == ZERO
    [row] = credit_blockers.understated_orders()
    assert row.understated == Decimal("40.00")
    assert OrderHistory.objects.filter(
        order=order, new_value__note__icontains="short of the goods"
    ).exists()
    titles = [
        str(a["title"])
        for a in _context(alerts.StoreAlerts, _superuser())["alerts"]
    ]
    assert "Receipts short of goods the customer kept" in titles
    assert "Refunded money beyond the receipt" not in titles


def test_staff_acknowledge_a_receipt_left_short():

    order = _receipt_netted_then_reversed()
    staff = UserAccountFactory(is_staff=True, is_superuser=True)

    assert credit_blockers.acknowledge_uncovered(order, user=staff) == 1

    assert not credit_blockers.uncovered_orders().exists()
    assert (
        OrderHistory.objects.filter(
            order=order, new_value__note__icontains="short of"
        ).count()
        == 2
    )


def test_a_reversal_inside_the_duplicate_leaves_the_receipt_alone():
    """The reversed refund was the duplicate: no goods were netted from the
    receipt, so nothing about it is understated."""

    order, _charge = _paid_order()
    with mydata_enabled(auto_submit=False), FakeAade():
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d5"
        )
        RefundBooking.book_refund(
            order, charge=dup, amount=eur("100.00"), reference="re_d5"
        )
        registered_receipt_of(order)
        RefundBooking.book_refund_reversal(
            order, charge=dup, amount=eur("100.00"), reference="re_d5"
        )

    assert not credit_blockers.uncovered_orders().exists()
    assert Invoice.objects.get(order=order).total.amount == Decimal("100.00")


def test_a_claim_made_before_the_duplicate_leaves_the_duplicate_whole():
    """Sale 100. A claim of 40 times out; it was made before the duplicate
    payment existed, so the claim-time rule judges it as goods 40. The
    customer then pays 100 again and 80 of it is refunded from the
    dashboard, and the provider reverses 70 of that 80. Whether the claim
    settles (held 160, still for 60) or is declined (held 200, still for
    100) the excess is 100: the 80 refund is all duplicate, the reversal
    comes off its duplicate part, and the 10 that stands is duplicate too.
    It owes nothing and is decided at once, with no wait for the claim."""
    order, charge = _paid_order()
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as f,
    ):
        f.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(order, amount=eur("40.00"))
        f.fail_with = None
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d6"
        )
        RefundBooking.book_refund(
            order, charge=dup, amount=eur("80.00"), reference="re_dash"
        )
        RefundBooking.book_refund_reversal(
            order, charge=dup, amount=eur("70.00"), reference="re_dash"
        )
        assert not credit_allocation.undecided(order)
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("40.00"), reference="re_claim"
        )

    dash = order.payment_transactions.get(
        provider_reference="re_dash", kind=PaymentTransactionKind.REFUND
    )
    assert not credit_allocation.undecided(order)
    assert credit_records.allocation_of(refund=dash) == {}
    assert CreditAllocation.objects.filter(refund=dash).count() == 1


def test_a_reversal_comes_off_the_duplicate_part_of_a_refund_first():
    """Sale 100 and a duplicate payment of 100 (it exists before the claim).
    A claim of 40 times out: it takes 40 of the excess. A dashboard refund
    of 80 on the duplicate therefore waits (the excess it can take depends
    on the claim), the provider reverses 70 of it, then the claim settles.
    The 80 is 60 duplicate and 20 goods; the reversal comes off the
    duplicate part first (60) and then the goods (10), so the 10 that
    stands is goods, exactly as for a refund decided before its reversal."""
    order, _charge = _paid_order()
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as f,
    ):
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d6b"
        )
        f.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(order, amount=eur("40.00"))
        f.fail_with = None
        claim = RefundAttempt.objects.live().get(order=order)
        RefundBooking.book_refund(
            order, charge=dup, amount=eur("80.00"), reference="re_dash"
        )
        RefundBooking.book_refund_reversal(
            order, charge=dup, amount=eur("70.00"), reference="re_dash"
        )
        assert credit_allocation.undecided(order)
        RefundBooking.book_refund(
            order,
            charge=claim.charge,
            amount=eur("40.00"),
            reference="re_claim",
        )

    dash = order.payment_transactions.get(
        provider_reference="re_dash", kind=PaymentTransactionKind.REFUND
    )
    assert not credit_allocation.undecided(order)
    assert credit_records.allocation_of(refund=dash) == {
        Decimal(24): Decimal("10.00")
    }


def test_the_excess_is_at_most_what_the_provider_still_holds():
    """Sale 100 refunded in full, a duplicate payment of 40 and a lost
    dispute of 30 on it: the ledger holds 40 but the provider only 10, so
    no refund can pay back more than 10 of the duplicate."""
    order, charge = _paid_order()
    with mydata_enabled(auto_submit=False), FakeAade():
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("100.00"), reference="re_all"
        )
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("40.00"), provider="stripe", reference="pi_d9"
        )
        LedgerEntries.record_chargeback(
            order, charge=dup, amount=eur("30.00"), reference="dp_9"
        )

    assert Overcharge.excess_held(order) == Decimal("10.00")


def test_a_kept_chargeback_on_the_sale_leaves_the_whole_duplicate_refundable():
    """The cap is money, not a rule: sale 100, a lost dispute of 30 on it
    and a duplicate payment of 100 still give an excess of 100 (the
    provider holds 170)."""
    order, charge = _paid_order()
    with mydata_enabled(auto_submit=False), FakeAade():
        LedgerEntries.record_chargeback(
            order, charge=charge, amount=eur("30.00"), reference="dp_k"
        )
        LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_dk"
        )
        order.refresh_from_db()

    assert Overcharge.excess_held(order) == Decimal("100.00")


@pytest.mark.parametrize("decision", [None, True, False])
def test_the_settlement_never_credits_a_chargeback_staff_did_not_decide(
    decision,
):
    """A lost dispute is credited only through staff's decision on its goods.
    Order of 219.62, a chargeback of 107.63, everything else refunded (the
    order is REFUNDED), the receipt issued net of that refund (107.63):
    with no decision the settlement waits (and the order is on the
    chargeback worklist), goods returned credits the 107.63 once, goods kept
    credits nothing, ever."""

    order = paid_receipt_order(lines=(("24", "100.00"), ("13", "119.62")))
    charge = order.payment_transactions.get(kind=PaymentTransactionKind.CHARGE)
    staff = UserAccountFactory(is_staff=True, is_superuser=True)
    with mydata_enabled(auto_submit=False), FakeAade(), FakeStripeRefunds():
        LedgerEntries.record_chargeback(
            order,
            charge=charge,
            amount=eur("107.63"),
            reference="dp_settle",
        )
        RefundService.refund_order(order)
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        invoice = registered_receipt_of(order)
        assert invoice.total.amount == Decimal("107.63")

        create_pending_credits(order.id)
        assert _credited_total(order) == ZERO
        assert (
            Order.objects.awaiting_chargeback_decision()
            .filter(pk=order.pk)
            .exists()
        )

        if decision is not None:
            decide_chargebacks(order.id, goods_returned=decision, user=staff)
            create_pending_credits(order.id)
            create_pending_credits(order.id)

    assert _credited_total(order) == (Decimal("107.63") if decision else ZERO)
    assert not RetailCredit.objects.filter(
        order=order, reason="SETTLEMENT"
    ).exists()


# ---------------------------------------------------------------------------
# The two shapes the oracle found on the round-6 code (round 7).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("receipt_first", [True, False])
@pytest.mark.parametrize("returned", [True, False])
def test_an_open_or_late_chargeback_never_eats_the_duplicate_payment(
    receipt_first, returned
):
    """Sale 100, a lost dispute of 30, the customer pays 100 again and gets
    that 100 back, and staff decide the dispute's goods afterwards. The 100
    is the duplicate whichever way staff decide (owner rule), so the receipt
    stays 100 and 30 is credited only when the goods came back."""

    order, charge = _paid_order()
    staff = UserAccountFactory(is_staff=True, is_superuser=True)
    with mydata_enabled(auto_submit=False), FakeAade(), FakeStripeRefunds():
        if receipt_first:
            registered_receipt_of(order)
        LedgerEntries.record_chargeback(
            order, charge=charge, amount=eur("30.00"), reference="dp_open"
        )
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("100.00"), provider="stripe", reference="pi_d7"
        )
        RefundBooking.book_refund(
            order, charge=dup, amount=eur("100.00"), reference="re_d7"
        )
        decide_chargebacks(order.id, goods_returned=returned, user=staff)
        if not receipt_first:
            registered_receipt_of(order)
        allocate_credit_sources()
        create_pending_credits(order.id)

    assert Invoice.objects.get(order=order).total.amount == (
        Decimal("100.00")
        if receipt_first
        else Decimal("70.00")
        if returned
        else Decimal("100.00")
    )
    assert _credited_total(order) == (
        Decimal("30.00") if receipt_first and returned else ZERO
    )


def test_a_refund_nobody_claimed_is_judged_without_netting_a_claim_in_flight():
    """Sale 100. A claim of 40 times out (it stays PENDING and will be goods).
    The customer pays 20 again and that 20 is refunded from the dashboard.
    The ledger holds 120 against an order that is still for 100, so the whole
    20 is the duplicate; the 40 in flight is neither held back from the
    ledger nor owed twice. The receipt, issued once the claim settles, is
    net of the 40 only."""

    order, _charge = _paid_order()
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as f,
    ):
        f.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(order, amount=eur("40.00"))
        f.fail_with = None
        claim = RefundAttempt.objects.live().get(order=order)
        dup, _created = LedgerEntries.record_charge(
            order, amount=eur("20.00"), provider="stripe", reference="pi_d8"
        )
        RefundBooking.book_refund(
            order, charge=dup, amount=eur("20.00"), reference="re_d8"
        )
        RefundBooking.book_share(
            order, claim, claim.amount, "re_c8", claim.reason
        )
        allocate_credit_sources()
        invoice = registered_receipt_of(order)

    assert invoice.total.amount == Decimal("60.00")
