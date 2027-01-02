"""Money that never paid its order, and what a refund of it returns (#1561).

An order of 20 euros gets a card payment of another amount: booked, and no
payment of the order. Giving it back returns no goods, since none had been sold
for it, so whatever pays the order afterwards pays the whole of it. Each test
runs the real paths; AADE and the payment provider are the seams faked.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone, translation

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation.allocation import allocate_order
from order.accounting.credit_documents import create_pending_credits
from order.accounting.invoicing import generate_invoice
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.kept_goods import customer_kept_the_goods, is_offered
from order.lifecycle.service import OrderLifecycleService
from order.models import CreditAllocation, Order, RetailCredit
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus
from order.models.retail_credit import CreditReason
from order.payments.ledger_entries import LedgerEntries
from order.payments.ledger_sums import Cut
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.payments.service import PaymentSettlementService, SettleResult
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.reporting.turnover import figures
from order.tasks.email import send_refund_confirmation_email
from order.vat_snapshot import write_vat_lines
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.orders import switch_pay_way
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_weasyprint")]

ZERO = Decimal(0)
PRICE = Decimal("20.00")
NET = Decimal("16.13")
PENDING, PAID, PARTLY, REFUNDED = (
    PaymentStatus.PENDING,
    PaymentStatus.COMPLETED,
    PaymentStatus.PARTIALLY_REFUNDED,
    PaymentStatus.REFUNDED,
)

type Step = Callable[[Order], object]


def _now(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


@pytest.fixture
def order() -> Order:
    """A card order of 20 euros that waits for its payment."""
    order = paid_receipt_order(
        lines=(("24", str(PRICE)),),
        paid_online=False,
        status=OrderStatus.PENDING,
    )
    order.pay_way = PayWayFactory.create_online_payment()
    order.save(update_fields=["pay_way"])
    write_vat_lines(order)
    return _now(order)


def charge(amount: str, reference: str = "pi_1") -> Callable[[Order], object]:
    """The provider says that *amount* was paid for the order."""

    def step(order: Order) -> SettleResult:
        return PaymentSettlementService.settle_paid(
            _now(order),
            provider_code="stripe",
            payment_method="stripe",
            payment_id=reference,
            captured=eur(amount),
            cart=None,
            history_details={},
            metadata={},
        )

    return step


def _row(order: Order, reference: str) -> PaymentTransaction:
    return PaymentTransaction.objects.get(
        order=order,
        provider_reference=reference,
        kind=PaymentTransactionKind.CHARGE,
    )


def reported(amount: str, *, of: str = "pi_1", reference: str = "re_1") -> Step:
    """The provider reports a refund nobody claimed here."""
    return lambda order: RefundBooking.book_refund(
        _now(order),
        charge=_row(order, of),
        amount=eur(amount),
        reference=reference,
        match_attempt=False,
    )


def refund(amount: str, reference: str = "re_staff") -> Step:
    """Staff refund *amount* on the order's page."""

    def step(order: Order) -> None:
        with FakeStripeRefunds(id_prefix=reference):
            RefundService.refund_order(_now(order), amount=eur(amount))

    return step


def failed(amount: str, reference: str = "re_1", *, of: str = "pi_1") -> Step:
    """The provider reports that the refund failed."""
    return lambda order: RefundBooking.book_refund_reversal(
        _now(order),
        charge=_row(order, of),
        amount=eur(amount),
        reference=reference,
    )


def cash(order: Order) -> CashSettlement:
    """Staff send it for cash instead, and the courier collects the price."""
    switch_pay_way(_now(order), PaySettlement.COURIER_CASH)
    return OfflineSettlementService.settle_cod_payment(
        _now(order),
        amount=eur(str(PRICE)),
        provider="acs_cod",
        reference="9900000001",
    )


def _net() -> Decimal:
    today = timezone.localdate()
    [row] = figures(date(today.year, 1, 1), today, None)
    return row.turnover


def _goods(order: Order) -> list[Decimal]:
    return list(
        CreditAllocation.objects.filter(order=order)
        .order_by("pk")
        .values_list("goods_claimed", flat=True)
    )


def _too_much(order: Order) -> Decimal:
    """The figure of the alert, which the flag has to agree with."""
    order = _now(order)
    too_much = Overcharge.overcharge_held(order)
    assert (order.overcharged_at is not None) == (too_much > 0)
    return too_much


def _sent(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.DELIVERED, shipped_at=timezone.now()
    )


WRONG_BACK_THEN_CASH = {
    "A1 before the cash": ((charge("12.00"), refund("12.00"), cash), PAID),
    "A1 reported by the provider": (
        (charge("12.00"), reported("12.00"), cash),
        PAID,
    ),
    "A2 after the cash": ((charge("12.00"), cash, refund("12.00")), PARTLY),
    "A3 then a right card payment": (
        (charge("12.00"), refund("12.00"), charge("20.00", "pi_2")),
        PAID,
    ),
    "A4 above the price": ((charge("25.00"), refund("25.00"), cash), PAID),
    "A4 above it, after the cash": (
        (charge("25.00"), cash, refund("25.00")),
        PARTLY,
    ),
    "two wrong payments": (
        (
            charge("12.00"),
            charge("5.00", "pi_2"),
            refund("17.00"),
            cash,
        ),
        PAID,
    ),
    "the declined card of an order first": (
        (
            lambda order: Order.objects.filter(pk=order.pk).update(
                payment_status=PaymentStatus.FAILED
            ),
            charge("12.00"),
            refund("12.00"),
            cash,
        ),
        PAID,
    ),
}


@pytest.mark.parametrize(
    ("steps", "stands"),
    WRONG_BACK_THEN_CASH.values(),
    ids=WRONG_BACK_THEN_CASH,
)
def test_what_pays_the_order_pays_the_whole_of_it(order, steps, stands):
    """A1 to A4: whichever comes first, the refund or the payment."""
    for step in steps:
        step(order)
    _sent(order)

    now = _now(order)
    assert now.payment_status == stands
    assert now.paid_at is not None
    assert _too_much(order) == 0
    assert set(_goods(order)) == {ZERO}
    assert PaymentLedger.refundable(now) == PRICE
    assert Overcharge.excess_held(now) == 0
    assert _net() == NET
    # It was paid by what came last, so there is no sale to put back (B17).
    assert not is_offered(now)
    with mydata_enabled(), FakeAade():
        receipt = registered_receipt_of(now)
        create_pending_credits(order.pk)
    assert receipt.total.amount == PRICE
    assert not RetailCredit.objects.filter(order=order).exists()


@pytest.mark.parametrize(
    ("amount", "told"), [("12.00", REFUNDED), ("5.00", PARTLY)]
)
def test_the_customer_is_told_that_it_was_refunded(
    order, mailoutbox, amount, told
):
    """Their email says what became of their money, not what the order waits
    for."""
    Order.objects.filter(pk=order.pk).update(email="customer@example.com")
    charge("12.00")(order)
    reported(amount)(order)
    row = PaymentTransaction.objects.get(provider_reference="re_1")
    mailoutbox.clear()

    assert send_refund_confirmation_email(row.pk) is True

    [message] = mailoutbox
    with translation.override(_now(order).language_code):
        assert f": {told.label}" in message.body
        assert f": {PENDING.label}" not in message.body


def test_a_right_payment_after_it_confirms_the_order(order):
    """A3: nothing else would send its confirmation, nor its parcel."""
    Order.objects.filter(pk=order.pk).update(confirmed_at=None)
    charge("12.00")(order)
    refund("12.00")(order)
    assert _now(order).payment_status == PENDING

    assert charge("20.00", "pi_2")(order) is SettleResult.APPLIED

    assert OrderLifecycleService.confirm(_now(order)) is True
    assert _now(order).status == OrderStatus.PROCESSING


def test_a_part_of_it_given_back_leaves_the_rest_too_much(order):
    """A5: as with the cash first."""
    charge("12.00")(order)
    refund("5.00")(order)
    assert _now(order).payment_status == PENDING

    assert cash(order) is CashSettlement.PAID
    _sent(order)

    assert _now(order).payment_status == PAID
    assert _goods(order) == [ZERO]
    assert _too_much(order) == Decimal("7.00")
    assert _net() == NET


@pytest.mark.parametrize("outcome", ["made", "declined"])
def test_a_claim_still_on_its_way_when_the_cash_arrives(order, outcome):
    """A6, A7: what it returns was decided when it was made."""
    charge("12.00")(order)
    with FakeStripeRefunds(lose_answer=True):
        RefundService.refund_order(_now(order), amount=eur("12.00"))
    attempt = RefundAttempt.objects.get(order=order)
    assert attempt.status == RefundAttemptStatus.PENDING

    assert cash(order) is CashSettlement.PAID
    _sent(order)
    assert _too_much(order) == Decimal("12.00")

    if outcome == "made":
        RefundBooking.book_share(
            _now(order), attempt, attempt.amount, "re_1", ""
        )
    else:
        RefundAttempt.objects.filter(pk=attempt.pk).update(
            status=RefundAttemptStatus.DECLINED
        )

    assert _goods(order) == [ZERO]
    assert _too_much(order) == (0 if outcome == "made" else Decimal("12.00"))
    assert _net() == NET


def test_a_refund_of_it_that_failed_pays_nothing(order):
    """A8: the 12 are held again, and the order still waits for its 20."""
    charge("12.00")(order)
    reported("12.00")(order)
    failed("12.00")(order)

    assert _now(order).payment_status == PENDING
    assert _too_much(order) == 0

    assert cash(order) is CashSettlement.PAID
    assert _now(order).payment_status == PAID
    assert _too_much(order) == Decimal("12.00")


def test_a_refund_of_it_that_failed_after_the_cash(order):
    """A9."""
    for step in (charge("12.00"), reported("12.00"), cash, failed("12.00")):
        step(order)
    _sent(order)

    assert _now(order).payment_status == PAID
    assert _too_much(order) == Decimal("12.00")
    assert _net() == NET


def test_lines_are_goods_whatever_paid_for_them(order):
    """A10: a person named the units that are not sold."""
    item = order.items.get()
    type(item).objects.filter(pk=item.pk).update(price=eur("10.00"), quantity=2)
    charge("12.00")(order)
    with FakeStripeRefunds():
        RefundService.refund_order(_now(order), lines=[(item, 1)])
    assert _now(order).payment_status == PENDING

    cash(order)
    _sent(order)

    assert _goods(order) == [Decimal("10.00")]
    # 22 held for a unit of 10.
    assert _too_much(order) == Decimal("12.00")


def _disputed(order: Order) -> None:
    LedgerEntries.record_chargeback(
        _now(order),
        charge=_row(order, "pi_1"),
        amount=eur("12.00"),
        reference="dp_1",
    )


def test_a_dispute_of_it_that_staff_have_not_judged(order):
    """A11: the card network has the 12, and the cash pays the order."""
    charge("12.00")(order)
    _disputed(order)

    assert cash(order) is CashSettlement.PAID
    _sent(order)

    assert _now(order).payment_status == PAID
    assert _too_much(order) == 0
    assert _net() == NET


def test_a_dispute_of_it_judged_before_the_order_was_paid(order):
    """A12: no goods had been sold for it, whatever came back."""
    charge("12.00")(order)
    _disputed(order)
    decide_chargebacks(order.pk, goods_returned=True, user=None)

    assert cash(order) is CashSettlement.PAID
    _sent(order)

    assert _goods(order) == [ZERO]
    assert _too_much(order) == 0
    assert _net() == NET


def _kept(order: Order) -> None:
    decide_chargebacks(order.pk, goods_returned=False, user=None)


def _returned(order: Order) -> None:
    decide_chargebacks(order.pk, goods_returned=True, user=None)


@pytest.mark.parametrize("judged", [None, _kept], ids=["not judged", "kept"])
@pytest.mark.parametrize(
    "amounts", [("20.00",), ("5.00", "15.00")], ids=["whole", "in two parts"]
)
def test_a_refund_of_the_sale_after_a_dispute_of_it(order, judged, amounts):
    """A32: what the dispute took had bought nothing, so it is no part of what
    the cash paid for, and all that goes back is goods."""
    charge("12.00")(order)
    _disputed(order)
    if judged:
        judged(order)
    with mydata_enabled(), FakeAade():
        cash(order)
        _sent(order)
        registered_receipt_of(_now(order))
        for number, amount in enumerate(amounts):
            RefundService.refund_order(
                _now(order),
                amount=eur(amount),
                repayment_reference=f"TRX-{number}",
            )
        create_pending_credits(order.pk)

    assert _goods(order) == [Decimal(amount) for amount in amounts]
    assert _now(order).payment_status == REFUNDED
    assert _too_much(order) == 0
    assert _net() == 0
    assert [
        credit.total.amount
        for credit in RetailCredit.objects.filter(order=order).order_by("pk")
    ] == [Decimal(amount) for amount in amounts]


def test_two_disputes_of_it_judged_after_the_sale_went_back(order):
    """Each took what had bought nothing: no goods, and no loss of the store."""
    charge("12.00")(order)
    charge("5.00", "pi_2")(order)
    _disputed(order)
    LedgerEntries.record_chargeback(
        _now(order),
        charge=_row(order, "pi_2"),
        amount=eur("5.00"),
        reference="dp_2",
    )
    cash(order)
    _sent(order)
    RefundService.refund_order(
        _now(order), amount=eur("20.00"), repayment_reference="TRX-1"
    )
    _returned(order)

    assert _goods(order) == [PRICE, ZERO, ZERO]
    assert not CreditAllocation.objects.filter(
        order=order, uncovered__gt=0
    ).exists()
    assert _net() == 0


def test_a_dispute_after_the_refund_does_not_change_it(order):
    """The card's 12 was still held above the sale when the 5 went back, and a
    refund gives that back first. The step judges it again, at its own row."""
    _canceled(order)
    charge("12.00")(order)
    cash(order)
    RefundBooking.book_cod_refund(
        _now(order),
        collection=PaymentTransaction.objects.get(
            order=order, kind=PaymentTransactionKind.COD_COLLECTION
        ),
        amount=eur("5.00"),
        reference="TRX-1",
    )
    _disputed(order)
    _kept(order)

    customer_kept_the_goods(_now(order))

    assert _goods(order) == [ZERO]


def test_a_second_payment_given_back_after_a_dispute_of_it(order):
    """A33: what the dispute took is counted once, by its judgment, and the
    second payment stays above the sale in full."""
    charge("12.00")(order)
    _disputed(order)
    _returned(order)
    cash(order)
    _sent(order)
    charge("20.00", "pi_2")(order)
    reported("20.00", of="pi_2")(order)

    assert _goods(order) == [ZERO, ZERO]
    assert _net() == NET
    assert _too_much(order) == 0


def test_a_refund_after_a_dispute_of_the_sale(order):
    """A34: the card had paid for goods that the customer kept, so the cash
    beside it was a second payment, and the sale stands."""
    charge("20.00")(order)
    LedgerEntries.record_chargeback(
        _now(order),
        charge=_row(order, "pi_1"),
        amount=eur("20.00"),
        reference="dp_1",
    )
    _kept(order)
    cash(order)
    _sent(order)
    RefundService.refund_order(
        _now(order), amount=eur("20.00"), repayment_reference="TRX-1"
    )

    assert _goods(order) == [ZERO]
    assert _net() == NET


REFUNDS_OF_A_SALE = {
    "A13 two payments that make the price": (
        (charge("12.00"), charge("8.00", "pi_2"), refund("20.00")),
        [ZERO, Decimal("12.00"), Decimal("8.00")][1:],
        REFUNDED,
    ),
    "A14 the surplus went back first": (
        (
            charge("25.00"),
            refund("5.00"),
            refund("20.00", "re_staff_2"),
        ),
        [ZERO, PRICE],
        REFUNDED,
    ),
    "A20 a payment of the price, refunded before its event": (
        (
            lambda order: LedgerEntries.record_charge(
                _now(order),
                amount=eur("20.00"),
                provider="stripe",
                reference="pi_1",
            ),
            reported("20.00"),
        ),
        [PRICE],
        REFUNDED,
    ),
    "A20 the same beside a payment of another amount": (
        (
            charge("12.00"),
            lambda order: LedgerEntries.record_charge(
                _now(order),
                amount=eur("20.00"),
                provider="stripe",
                reference="pi_2",
            ),
            reported("20.00", of="pi_2"),
        ),
        # 12 of it were above the sale.
        [Decimal("8.00")],
        PARTLY,
    ),
    "A21 a payment that paid it": (
        (charge("20.00"), refund("20.00")),
        [PRICE],
        REFUNDED,
    ),
    "A21 in part": (
        (charge("20.00"), refund("5.00")),
        [Decimal("5.00")],
        PARTLY,
    ),
    "a cent short of the price": (
        (charge("19.99"), refund("19.99")),
        [Decimal("19.99")],
        REFUNDED,
    ),
}


@pytest.mark.parametrize(
    ("steps", "goods", "stands"),
    REFUNDS_OF_A_SALE.values(),
    ids=REFUNDS_OF_A_SALE,
)
def test_what_paid_the_order_returns_its_goods(order, steps, goods, stands):
    for step in steps:
        step(order)

    assert _goods(order) == goods
    assert _now(order).payment_status == stands


def _accepted(order: Order) -> None:
    """The store takes the 12 as the payment of the order."""
    _now(order).mark_as_paid(payment_id="pi_1", payment_method="stripe")


@pytest.mark.parametrize("recorded", [True, False])
def test_a_wrong_payment_the_store_accepted_is_one_of_a_sale(order, recorded):
    """A15: also of an order accepted before the moment was kept."""
    charge("12.00")(order)
    _accepted(order)
    if not recorded:
        Order.objects.filter(pk=order.pk).update(paid_at=None)

    reported("12.00")(order)

    assert _goods(order) == [Decimal("12.00")]
    assert _now(order).payment_status == REFUNDED


@pytest.mark.parametrize("kept", [True, False], ids=["A24", "A25"])
def test_a_wrong_payment_the_store_sent_the_goods_for(order, kept):
    """It keeps the order, settles the difference and moves it forward by hand:
    the goods left for that money. An order that was refunded before it left,
    or before staff sent it for cash, was not."""
    with mydata_enabled(), FakeAade():
        charge("12.00")(order)
        OrderLifecycleService.update_order_status(
            _now(order), OrderStatus.PROCESSING
        )
        if kept:
            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.SHIPPED
            )
            registered_receipt_of(_now(order))
        refund("12.00")(order)
        create_pending_credits(order.pk)

    assert _goods(order) == [Decimal("12.00") if kept else ZERO]
    assert _now(order).payment_status == (REFUNDED if kept else PENDING)
    assert sum(
        credit.total.amount
        for credit in RetailCredit.objects.filter(order=order)
    ) == (PRICE if kept else 0)


def test_a_refund_from_before_the_goods_left_was_of_no_sale(order):
    """A25, when it waited and was decided after they had."""
    charge("12.00")(order)
    reported("5.00")(order)
    CreditAllocation.objects.filter(order=order).delete()
    _sent(order)

    assert allocate_order(_now(order)) == 1

    assert _goods(order) == [ZERO]


def test_goods_that_left_before_any_money_came_were_sent_for_none(order):
    _sent(order)
    charge("12.00")(order)

    refund("12.00")(order)

    assert _goods(order) == [ZERO]


@pytest.mark.parametrize("then", [cash, _accepted], ids=["A16", "A17"])
def test_a_refund_is_judged_at_its_own_moment(order, then):
    """One that waited is decided after the order was paid, by what was known
    when its money moved."""
    charge("12.00")(order)
    reported("12.00")(order)
    CreditAllocation.objects.filter(order=order).delete()
    then(order)

    assert allocate_order(_now(order)) == 1

    assert _goods(order) == [ZERO]


def test_the_moment_an_order_was_paid_is_kept_once(order):
    charge("20.00")(order)
    paid_at = _now(order).paid_at
    row = _row(order, "pi_1")
    assert paid_at is not None
    assert paid_at > row.created_at
    assert not PaymentLedger.was_paid(order, before=Cut.at(row))

    refund("5.00")(order)

    assert _now(order).paid_at == paid_at


class TestAnOrderThatCloses:
    def test_a_canceled_one_says_what_became_of_the_money(self, order):
        """A18."""
        charge("12.00")(order)
        canceled = _now(order)
        canceled.status = OrderStatus.CANCELED
        canceled.save()

        refund("12.00")(order)

        now = _now(order)
        assert (now.payment_status, _goods(order)) == (REFUNDED, [ZERO])
        assert _too_much(order) == 0

    def test_a_parcel_that_comes_back_closes_it_unpaid(self, order):
        """A19, A22: the whole sale goes out, and not a cent more."""
        with mydata_enabled(), FakeAade():
            charge("12.00")(order)
            switch_pay_way(_now(order), PaySettlement.COURIER_CASH)
            registered_receipt_of(_now(order))
            Order.objects.filter(pk=order.pk).update(shipped_at=timezone.now())
            refund("12.00")(order)
            create_pending_credits(order.pk)
            # Its 20 are still to come.
            assert not RetailCredit.objects.filter(order=order).exists()
            assert _net() == NET

            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.RETURNED
            )
            create_pending_credits(order.pk)

        now = _now(order)
        assert now.payment_status == PaymentStatus.CANCELED
        assert now.closed_unpaid_at is not None
        assert list(
            RetailCredit.objects.filter(order=order).values_list(
                "reason", "total"
            )
        ) == [(CreditReason.SETTLEMENT, PRICE)]
        assert _net() == 0

    def test_lines_given_back_before_it_closes_are_taken_off_once(self, order):
        item = order.items.get()
        type(item).objects.filter(pk=item.pk).update(
            price=eur("10.00"), quantity=2
        )
        charge("12.00")(order)
        switch_pay_way(_now(order), PaySettlement.COURIER_CASH)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.SHIPPED, shipped_at=timezone.now()
        )
        with FakeStripeRefunds():
            RefundService.refund_order(_now(order), lines=[(item, 1)])

        OrderLifecycleService.update_order_status(
            _now(order), OrderStatus.RETURNED
        )

        assert _net() == 0

    def test_put_back_later_it_is_for_the_whole_sale(self, order):
        """A23: the 12 had paid for nothing before the close and after it."""
        with mydata_enabled(), FakeAade():
            charge("12.00")(order)
            canceled = _now(order)
            canceled.status = OrderStatus.CANCELED
            canceled.save()
            refund("12.00")(order)
            assert cash(order) is CashSettlement.AFTER_CLOSE

            customer_kept_the_goods(_now(order))

        now = _now(order)
        assert now.invoice is not None
        assert now.invoice.total.amount == PRICE
        assert set(_goods(order)) == {ZERO}
        assert _too_much(order) == 0


def test_more_cash_than_the_price_is_too_much_and_no_sale_to_put_back(order):
    """B17: it paid the order, which nobody had."""
    charge("12.00")(order)
    refund("12.00")(order)
    switch_pay_way(_now(order), PaySettlement.COURIER_CASH)

    assert (
        OfflineSettlementService.settle_cod_payment(
            _now(order),
            amount=eur("25.00"),
            provider="acs_cod",
            reference="9900000001",
        )
        is CashSettlement.PAID
    )

    assert _too_much(order) == Decimal("5.00")
    assert not is_offered(_now(order))


def test_cash_of_any_amount_pays_for_the_goods_it_was_collected_with(order):
    """What goes back of it is of a sale, once the sale is put back."""
    canceled = _now(order)
    canceled.status = OrderStatus.CANCELED
    canceled.save()
    OfflineSettlementService.settle_cod_payment(
        _now(order),
        amount=eur("15.00"),
        provider="acs_cod",
        reference="9900000001",
    )
    RefundService.refund_order(
        _now(order), amount=eur("5.00"), repayment_reference="TRX-1"
    )

    customer_kept_the_goods(_now(order))

    assert _goods(order) == [Decimal("5.00")]


def _canceled(order: Order) -> None:
    canceled = _now(order)
    canceled.status = OrderStatus.CANCELED
    canceled.save()


def _came_back(order: Order) -> None:
    """Sent for cash, which was never collected."""
    switch_pay_way(_now(order), PaySettlement.COURIER_CASH)
    for status in (
        OrderStatus.PROCESSING,
        OrderStatus.SHIPPED,
        OrderStatus.RETURNED,
    ):
        OrderLifecycleService.update_order_status(_now(order), status)


GIVEN_BACK_AFTER_THE_CLOSE = {
    "A26 in two parts": (
        charge("12.00"),
        _canceled,
        refund("5.00"),
        refund("7.00", "re_staff_2"),
    ),
    "A26 in two parts, of a parcel that came back": (
        charge("12.00"),
        _came_back,
        refund("5.00"),
        refund("7.00", "re_staff_2"),
    ),
    "A27 two payments by one refund": (
        charge("12.00"),
        charge("5.00", "pi_2"),
        _canceled,
        refund("17.00"),
    ),
    "A28 a wrong payment that came after the close": (
        _canceled,
        charge("12.00"),
        refund("12.00"),
    ),
    "A29 a right one that came after it": (
        _canceled,
        charge("20.00"),
        refund("20.00"),
    ),
    "A29 a right one in two parts": (
        _canceled,
        charge("20.00"),
        refund("5.00"),
        refund("15.00", "re_staff_2"),
    ),
}


@pytest.mark.parametrize(
    "steps",
    GIVEN_BACK_AFTER_THE_CLOSE.values(),
    ids=GIVEN_BACK_AFTER_THE_CLOSE,
)
def test_what_a_closed_order_gave_back_is_of_no_sale_put_back(order, steps):
    """A26 to A29: the cash alone is what the customer paid for the goods."""
    with mydata_enabled(), FakeAade():
        for step in steps:
            step(order)
        closed = _now(order)
        assert closed.closed_unpaid_at is not None
        # All of the money went back, and nobody had paid the order.
        assert closed.payment_status == REFUNDED
        assert closed.paid_at is None
        assert cash(order) is CashSettlement.AFTER_CLOSE

        customer_kept_the_goods(_now(order))

    now = _now(order)
    assert now.invoice is not None
    assert now.invoice.total.amount == PRICE
    assert set(_goods(order)) == {ZERO}
    assert now.payment_status == PAID
    assert _too_much(order) == 0
    assert _net() == NET


def test_a_wrong_payment_pays_no_closed_order_by_its_status(order):
    _canceled(order)
    charge("12.00")(order)

    # Recorded as received, which lets staff give it back.
    assert _now(order).payment_status == PAID
    assert _now(order).paid_at is None
    assert not PaymentLedger.was_paid(order)


def test_cash_given_back_without_a_claim_is_of_the_sale(order):
    """Its claim had been marked as not made, and the money moved anyway."""
    _canceled(order)
    cash(order)
    RefundBooking.book_cod_refund(
        _now(order),
        collection=PaymentTransaction.objects.get(
            order=order, kind=PaymentTransactionKind.COD_COLLECTION
        ),
        amount=eur("5.00"),
        reference="TRX-1",
    )

    customer_kept_the_goods(_now(order))

    assert _goods(order) == [Decimal("5.00")]


def test_a_late_payment_given_back_after_the_cash_is_too_much(order):
    """A30: the cash came first, so the card was a second payment."""
    _canceled(order)
    charge("20.00")(order)
    cash(order)
    reported("5.00")(order)

    customer_kept_the_goods(_now(order))

    assert set(_goods(order)) == {ZERO}
    assert _too_much(order) == Decimal("15.00")


def test_a_receipt_is_issued_while_the_money_is_to_come(order):
    """Nothing went back of the sale, so a receipt is owed for all of it."""
    charge("12.00")(order)
    refund("12.00")(order)
    switch_pay_way(_now(order), PaySettlement.COURIER_CASH)
    _sent(order)
    with mydata_enabled(), FakeAade():
        assert generate_invoice(_now(order)).total.amount == PRICE
