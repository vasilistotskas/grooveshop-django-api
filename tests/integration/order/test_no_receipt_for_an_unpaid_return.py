"""An order that closed unpaid gets no first receipt, whoever asks (#1513): its
parcel came back and nobody paid, so there is no sale to document.

One order in each state, asked for its receipt in each way there is. The states
are the table of ``docs/order/fiscal-receipt-canceled.md`` ("An order that
closed unpaid").
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import transaction

from order.accounting import receipt_rules
from order.accounting.receipt_rules import mark_missing_receipt
from order.enum.receipt import ReceiptFlag
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle import kept_goods
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.tasks.credit_receipts import issue_pending_credits
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import (
    generate_order_invoice,
    issue_receipt_for_staff,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]

CONFIRMED = MyDataStatus.CONFIRMED


@pytest.fixture
def by_hand():
    """Nothing is issued by itself, so each way is asked alone."""
    with mydata_enabled(auto_submit=False), FakeAade() as fake:
        yield fake


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


def _now(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


def _shipped() -> Order:
    """Cash on delivery of 100, on its way, with no receipt."""
    order = paid_receipt_order(paid_online=False)
    mark_shipped(order)
    return order


def _returned(order: Order) -> Order:
    OrderLifecycleService.update_order_status(_now(order), OrderStatus.RETURNED)
    return _now(order)


def _closed_unpaid() -> Order:
    order = _returned(_shipped())
    assert (order.closed_unpaid_at is None, order.payment_status) == (
        False,
        PaymentStatus.CANCELED,
    )
    return order


def _paid_after_the_close() -> Order:
    order = _closed_unpaid()
    settled = OfflineSettlementService.settle_cod_payment(
        order, amount=eur("100.00"), provider="acs_cod", reference="V-1"
    )
    assert settled is CashSettlement.AFTER_CLOSE
    return _now(order)


def _put_back() -> Order:
    order = _paid_after_the_close()
    kept_goods.customer_kept_the_goods(order)
    return _now(order)


def _returned_and_paid() -> Order:
    order = paid_receipt_order()
    mark_shipped(order)
    return _returned(order)


#: The state, and whether the order gets its first receipt.
STATES: dict[str, tuple[Callable[[], Order], bool]] = {
    "on its way": (_shipped, True),
    "returned, paid online": (_returned_and_paid, True),
    "closed unpaid": (_closed_unpaid, False),
    "closed unpaid, its cash came after": (_paid_after_the_close, False),
    "its sale put back": (_put_back, True),
}


def _once_its_refund_is_settled(order: Order) -> None:
    mark_missing_receipt(order.pk, ReceiptFlag.DEFERRED)
    allocate_credit_sources()
    assert not Order.objects.receipt_deferred().exists()


#: Who asks. A late retry is the task that shipping or a voucher queued.
ASKED: dict[str, Callable[[Order], object]] = {
    "staff": issue_receipt_for_staff,
    "a task that shipping queued": lambda order: generate_order_invoice(
        order.pk
    ),
    "the sweep of those that waited": _once_its_refund_is_settled,
}


@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("state", STATES)
def test_the_first_receipt(by_hand, state, asked):
    make, gets_one = STATES[state]
    order = make()
    assert not Invoice.objects.exists()

    ASKED[asked](order)

    assert [
        (receipt.order_id, receipt.total.amount, receipt.mydata_status)
        for receipt in Invoice.objects.all()
    ] == ([(order.pk, Decimal("100.00"), CONFIRMED)] if gets_one else [])


def test_staff_are_told_why(by_hand):
    order = _closed_unpaid()

    assert issue_receipt_for_staff(order) == (
        f"Order #{order.pk} closed unpaid, so there is no sale to document."
    )


def test_one_that_closes_while_its_receipt_is_being_issued(by_hand):
    """The order is judged again under its lock."""
    order = _shipped()
    judge = receipt_rules.receipt_refusal

    def then_it_comes_back(*args):
        why = judge(*args)
        _returned(order)
        return why

    with patch(
        "order.accounting.invoicing.receipt_refusal", then_it_comes_back
    ):
        assert generate_order_invoice(order.pk) is False

    assert _now(order).closed_unpaid_at is not None
    assert not Invoice.objects.exists()


def test_a_parcel_that_left_and_came_back_in_one_report(aade, monkeypatch):
    """What shipping it queued runs after the commit, when it is back."""
    order = paid_receipt_order(paid_online=False)
    held: list[Callable[[], object]] = []
    with monkeypatch.context() as until_the_commit:
        until_the_commit.setattr(
            transaction, "on_commit", lambda func, **_how: held.append(func)
        )
        for status in (OrderStatus.SHIPPED, OrderStatus.RETURNED):
            OrderLifecycleService.update_order_status(order, status)

    for func in held:
        func()

    assert held
    assert _now(order).closed_unpaid_at is not None
    assert not Invoice.objects.exists()


def test_a_receipt_from_before_the_close_is_sent_and_credited(by_hand):
    """myDATA had not registered it: it has its number, so it goes on."""
    order = _shipped()
    with patch("order.tasks.receipts.mydata_tasks.send_invoice_to_mydata"):
        assert generate_order_invoice(order.pk) is True
    [receipt] = Invoice.objects.all()
    assert receipt.mydata_mark is None
    order = _returned(order)
    assert receipt_rules.receipt_refusal(order, receipt) is None

    assert issue_receipt_for_staff(order) is None
    issue_pending_credits(order.pk)

    receipt.refresh_from_db()
    assert receipt.mydata_status == CONFIRMED
    assert [
        (credit.reason, credit.total.amount) for credit in credits_of(order)
    ] == [(CreditReason.SETTLEMENT, Decimal("100.00"))]
    # Sent again, it is what it was.
    assert send_invoice_to_mydata(order.pk) is True
    assert Invoice.objects.get().mydata_mark == receipt.mydata_mark
