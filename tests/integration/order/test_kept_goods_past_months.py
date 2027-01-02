"""The step "The customer kept the goods" never changes a month that is over.

Each test runs the real sequence, every act in its own month, and reads each
month of the turnover, and of what reconciles it with myDATA, before the step
and after it. A sale of 124 euros, 100 without VAT. Rows of
``docs/order/kept-goods.md``.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from giftcard.services import GiftCardService
from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.lifecycle.kept_goods import customer_kept_the_goods
from order.lifecycle.service import OrderLifecycleService
from order.models import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.refunds.booking import RefundBooking
from order.reporting.month_edges import Edge, month_edges
from order.reporting.turnover import Bucket, figures
from order.tasks.credit_receipts import issue_pending_credits
from tests.integration.order.test_kept_goods_after_a_refund import (
    GIFT,
    TOTAL,
    _cash,
    _credits,
    _now,
    _paid,
    _refund,
    _sent,
    _too_much,
)
from tests.integration.order.test_month_edges import explained
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import eur

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_weasyprint")]

SEP, OCT, NOV, DEC = 9, 10, 11, 12
#: A whole sale, one less 24 euros, and one less the 40 of a gift card.
WHOLE, LESS_24, LESS_40 = Decimal("100.00"), Decimal("80.65"), Decimal("67.74")


class Calendar:
    """The clock of the test: it is set to a month, and ticks with every look,
    so that no two acts share a moment."""

    def __init__(self) -> None:
        self.now = datetime(2026, SEP, 10, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now

    def turn_to(self, month: int) -> None:
        self.now = datetime(2026, month, 10, 12, tzinfo=UTC)


@pytest.fixture
def calendar() -> Iterator[Calendar]:
    calendar = Calendar()
    with (
        patch("django.utils.timezone.now", calendar),
        mydata_enabled(),
        FakeAade(),
    ):
        yield calendar


def _span(month: int) -> tuple[date, date]:
    return date(2026, month, 1), date(2026, month, monthrange(2026, month)[1])


def _net() -> dict[int, Decimal]:
    return {
        row.period.month: row.turnover
        for row in figures(date(2026, 1, 1), date(2026, 12, 31), Bucket.MONTH)
        if row.period and row.turnover
    }


def _lists(month: int) -> dict[Edge, list[Decimal]]:
    return {
        each.edge: [entry.gross for entry in each.entries]
        for each in month_edges(*_span(month)) or []
        if each.entries
    }


def _unexplained() -> dict[int, Decimal]:
    """Each month whose difference from myDATA the lists do not name."""
    out = {}
    for month in (SEP, OCT, NOV, DEC):
        [report] = figures(*_span(month), None)
        if (gap := report.gross - explained(*_span(month))) != 0:
            out[month] = gap
    return out


def _is_canceled(order: Order) -> None:
    canceled = _now(order)
    canceled.status = OrderStatus.CANCELED
    canceled.save()


def _card_takes(order: Order, amount: Decimal, reference: str) -> None:
    LedgerEntries.record_charge(
        _now(order),
        amount=eur(str(amount)),
        provider="stripe",
        reference=reference,
    )


def _card_gives_back(order: Order, amount: str, of: str) -> None:
    """The provider reports it, so that the cash is not paid back first."""
    RefundBooking.book_refund(
        _now(order),
        charge=PaymentTransaction.objects.get(
            order=order,
            provider_reference=of,
            kind=PaymentTransactionKind.CHARGE,
        ),
        amount=eur(amount),
        reference=f"re_{of}",
        match_attempt=False,
    )
    create_pending_credits(order.pk)


def _back_whole_in_october(calendar: Calendar, *, gift=Decimal(0)) -> Order:
    """It left in September with its receipt, and all of it went back in
    October, credited."""
    order = _paid(gift=gift, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    _refund(order)
    create_pending_credits(order.pk)
    return order


def b3_part_of_the_cash_back(calendar: Calendar) -> Order:
    order = _back_whole_in_october(calendar)
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def b4_a_gift_card_part(calendar: Calendar) -> Order:
    order = _back_whole_in_october(calendar, gift=GIFT)
    calendar.turn_to(NOV)
    _cash(order)
    return order


def b11_a_dispute_judged_in_its_month(calendar: Calendar) -> Order:
    order = _paid(receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    _refund(order, "24.00")
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(
            order=order, kind=PaymentTransactionKind.CHARGE
        ),
        amount=eur("100.00"),
        reference="dp_1",
    )
    decide_chargebacks(order.pk, goods_returned=True, user=None)
    create_pending_credits(order.pk)
    calendar.turn_to(NOV)
    _cash(order)
    return order


def b11_judged_after_part_of_the_cash_went_back(calendar: Calendar) -> Order:
    order = _paid(receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    _refund(order, "24.00")
    create_pending_credits(order.pk)
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(
            order=order, kind=PaymentTransactionKind.CHARGE
        ),
        amount=eur("100.00"),
        reference="dp_1",
    )
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    decide_chargebacks(order.pk, goods_returned=True, user=None)
    create_pending_credits(order.pk)
    return order


def b18_a_duplicate_given_back_in_part(calendar: Calendar) -> Order:
    order = _back_whole_in_october(calendar)
    calendar.turn_to(NOV)
    _cash(order)
    _card_takes(order, TOTAL, "pi_2")
    _card_gives_back(order, "24.00", "pi_2")
    return order


def b15_part_of_the_cash_back(calendar: Calendar) -> Order:
    order = _paid()
    _is_canceled(order)
    calendar.turn_to(OCT)
    _refund(order)
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def b15_a_gift_card_part(calendar: Calendar) -> Order:
    order = _paid(gift=GIFT)
    calendar.turn_to(OCT)
    _is_canceled(order)
    _refund(order, str(TOTAL - GIFT))
    calendar.turn_to(NOV)
    GiftCardService.credit_refund(_now(order))
    _cash(order)
    return order


def t1_closed_unpaid(calendar: Calendar) -> Order:
    order = _paid(paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def v4_closed_unpaid_with_a_gift_card_part(calendar: Calendar) -> Order:
    order = _paid(gift=GIFT, paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    _refund(order, str(GIFT))
    calendar.turn_to(NOV)
    _cash(order)
    return order


def v7_closed_unpaid_and_a_late_card_payment(calendar: Calendar) -> Order:
    order = _paid(paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    _card_takes(order, TOTAL, "pi_late")
    _card_gives_back(order, str(TOTAL), "pi_late")
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def v7_closed_unpaid_and_cash_collected_twice(calendar: Calendar) -> Order:
    """The cash of the first parcel was paid back before a second one went."""
    order = _paid(paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, how="TRX-1")
    _cash(order, "9900000002")
    return order


def v7_closed_unpaid_and_a_late_payment_lost_twice(calendar: Calendar) -> Order:
    """The bank took the late card payment back, and so did a refund."""
    order = _paid(paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    _card_takes(order, TOTAL, "pi_late")
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(provider_reference="pi_late"),
        amount=eur(str(TOTAL)),
        reference="dp_1",
    )
    decide_chargebacks(order.pk, goods_returned=False, user=None)
    _card_gives_back(order, str(TOTAL), "pi_late")
    calendar.turn_to(NOV)
    _cash(order)
    return order


def v7_closed_unpaid_and_a_late_payment_disputed(calendar: Calendar) -> Order:
    """Staff said that the customer kept the goods, which the cash paid for."""
    order = _paid(paid_online=False, receipt=True)
    _sent(order)
    calendar.turn_to(OCT)
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    create_pending_credits(order.pk)
    _card_takes(order, TOTAL, "pi_late")
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(provider_reference="pi_late"),
        amount=eur(str(TOTAL)),
        reference="dp_1",
    )
    decide_chargebacks(order.pk, goods_returned=False, user=None)
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def t3_canceled_unpaid_and_a_late_card_payment(calendar: Calendar) -> Order:
    order = _paid(paid_online=False)
    _is_canceled(order)
    calendar.turn_to(OCT)
    _card_takes(order, TOTAL, "pi_late")
    _card_gives_back(order, str(TOTAL), "pi_late")
    calendar.turn_to(NOV)
    _cash(order)
    _refund(order, "24.00", how="TRX-1")
    return order


def _first_refund_failed(order: Order) -> None:
    refund = PaymentTransaction.objects.get(
        order=order, kind=PaymentTransactionKind.REFUND
    )
    assert refund.charge is not None
    RefundBooking.book_refund_reversal(
        _now(order),
        charge=refund.charge,
        amount=refund.amount,
        reference=refund.provider_reference,
    )


OUT_AND_IN = {SEP: WHOLE, OCT: -WHOLE}


@pytest.mark.parametrize(
    ("sequence", "until_then", "the_step", "too_much"),
    [
        (b3_part_of_the_cash_back, OUT_AND_IN, LESS_24, 0),
        (b4_a_gift_card_part, OUT_AND_IN, LESS_40, 0),
        (b11_a_dispute_judged_in_its_month, OUT_AND_IN, WHOLE, 0),
        (
            b11_judged_after_part_of_the_cash_went_back,
            {SEP: WHOLE, OCT: LESS_24 - WHOLE, NOV: -LESS_24},
            LESS_24,
            0,
        ),
        (b18_a_duplicate_given_back_in_part, OUT_AND_IN, WHOLE, 100),
        (b15_part_of_the_cash_back, {}, LESS_24, 0),
        (b15_a_gift_card_part, {}, LESS_40, 0),
        (t1_closed_unpaid, OUT_AND_IN, LESS_24, 0),
        (v4_closed_unpaid_with_a_gift_card_part, OUT_AND_IN, LESS_40, 0),
        (v7_closed_unpaid_and_a_late_card_payment, OUT_AND_IN, LESS_24, 0),
        (v7_closed_unpaid_and_cash_collected_twice, OUT_AND_IN, WHOLE, 0),
        (v7_closed_unpaid_and_a_late_payment_lost_twice, OUT_AND_IN, WHOLE, 0),
        (v7_closed_unpaid_and_a_late_payment_disputed, OUT_AND_IN, LESS_24, 0),
        (t3_canceled_unpaid_and_a_late_card_payment, {}, LESS_24, 0),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_every_month_before_the_step_stays(
    calendar: Calendar,
    sequence: Callable[[Calendar], Order],
    until_then: dict[int, Decimal],
    the_step: Decimal,
    too_much: int,
):
    order = sequence(calendar)
    assert _net() == until_then
    lists = {month: _lists(month) for month in (SEP, OCT, NOV)}
    assert _unexplained() == {}
    calendar.turn_to(DEC)

    customer_kept_the_goods(_now(order))

    assert _net() == {**until_then, DEC: the_step}
    assert {month: _lists(month) for month in (SEP, OCT, NOV)} == lists
    assert _lists(DEC) == {}
    assert _unexplained() == {}
    assert _too_much(order) == too_much


@pytest.mark.parametrize(
    ("back", "sale"), [("124.00", Decimal(0)), ("24.00", LESS_24)]
)
def test_b22_the_cash_paid_back_after_a_dispute_of_the_first_payment(
    calendar: Calendar, back: str, sale: Decimal
):
    """Staff had said that the customer kept the goods of the dispute, and the
    order had no receipt: the new one is for the whole sale, and a refund of the
    cash is credited on it."""
    order = _paid()
    _sent(order)
    calendar.turn_to(OCT)
    _refund(order, "24.00")
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(
            order=order, kind=PaymentTransactionKind.CHARGE
        ),
        amount=eur("100.00"),
        reference="dp_1",
    )
    decide_chargebacks(order.pk, goods_returned=False, user=None)
    calendar.turn_to(NOV)
    _cash(order)
    calendar.turn_to(DEC)
    customer_kept_the_goods(_now(order))
    assert sum(_net().values()) == WHOLE

    _refund(order, back, how="TRX-1")
    issue_pending_credits(order.pk)

    assert _credits(order) == [Decimal(back)]
    assert sum(_net().values()) == sale
    assert _too_much(order) == 0


def test_b18_the_duplicate_is_lost_to_a_dispute_after_the_step(
    calendar: Calendar,
):
    """It had paid for nothing, so a refund of the cash still gives the sale
    back, and is credited."""
    order = _back_whole_in_october(calendar)
    calendar.turn_to(NOV)
    _cash(order)
    _card_takes(order, TOTAL, "pi_2")
    calendar.turn_to(DEC)
    customer_kept_the_goods(_now(order))
    assert _too_much(order) == TOTAL
    LedgerEntries.record_chargeback(
        _now(order),
        charge=PaymentTransaction.objects.get(provider_reference="pi_2"),
        amount=eur(str(TOTAL)),
        reference="dp_2",
    )
    decide_chargebacks(order.pk, goods_returned=False, user=None)
    assert _too_much(order) == 0

    _refund(order, "24.00", how="TRX-1")
    issue_pending_credits(order.pk)

    assert _credits(order)[-1] == Decimal("24.00")
    assert _net() == {**OUT_AND_IN, DEC: LESS_24}


def test_b1_a_parcel_that_left_after_its_refund_names_no_difference(calendar):
    """Refunded and sent in one month, which counts nothing for it, and has no
    receipt to name."""
    order = _paid()
    _refund(order)
    _sent(order)
    # The lists show only in a month the store has a receipt of its own.
    another = _paid(receipt=True, payment_id="pi_9")
    _sent(another)
    calendar.turn_to(NOV)
    _cash(order)
    assert (_net(), _lists(SEP)) == ({SEP: WHOLE}, {})
    calendar.turn_to(DEC)

    customer_kept_the_goods(_now(order))

    assert (_net(), _lists(SEP)) == ({SEP: WHOLE, DEC: WHOLE}, {})
    assert (_lists(DEC), _unexplained()) == ({}, {})

    # Nor does September move when the provider reports that refund failed.
    _first_refund_failed(order)

    assert (_net(), _lists(SEP)) == ({SEP: WHOLE, DEC: WHOLE}, {})
    assert (_lists(DEC), _unexplained()) == ({}, {})


def test_b14_a_refund_that_failed_after_the_step_moves_no_month(calendar):
    order = _back_whole_in_october(calendar)
    calendar.turn_to(NOV)
    _cash(order)
    calendar.turn_to(DEC)
    customer_kept_the_goods(_now(order))
    assert _net() == {**OUT_AND_IN, DEC: WHOLE}

    _first_refund_failed(order)

    assert _net() == {**OUT_AND_IN, DEC: WHOLE}
    assert _too_much(order) == TOTAL


def test_by_hand_the_sale_waits_for_its_receipt_by_what_it_is_worth(calendar):
    order = b3_part_of_the_cash_back(calendar)
    calendar.turn_to(DEC)
    another = _paid(receipt=True, payment_id="pi_9")
    _sent(another)
    with mydata_enabled(auto_submit=False):
        customer_kept_the_goods(_now(order))

        assert _net()[DEC] == WHOLE + LESS_24
        assert _lists(DEC) == {Edge.NO_RECEIPT: [Decimal("100.00")]}
        assert _unexplained() == {}


def test_b7_a_first_receipt_that_stands(calendar):
    """A store that issues by hand credits what went back since on it, after
    the step: in the same month as the report."""
    with mydata_enabled(auto_submit=False):
        order = _paid(receipt=True)
        _sent(order)
        calendar.turn_to(OCT)
        _refund(order)
        calendar.turn_to(NOV)
        _cash(order)
        _refund(order, "24.00", how="TRX-1")
        calendar.turn_to(DEC)
        customer_kept_the_goods(_now(order))
        issue_pending_credits(order.pk)

        assert _net() == {**OUT_AND_IN, DEC: LESS_24}
        assert _lists(DEC) == {Edge.EARLIER_RECEIPT: [TOTAL]}
        # The return that no document credited is named by no list.
        assert _unexplained() == {OCT: -TOTAL}
