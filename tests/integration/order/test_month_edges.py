"""The documents myDATA has in one month and the turnover report in another.

Every case sits on the edge between February and March 2026 in the store's
timezone (Athens, UTC+2 then), where the UTC day and the local day differ.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models import (
    ChargebackDecision,
    CreditAllocation,
    Invoice,
    Order,
    PaymentTransaction,
    RefundAttempt,
    RetailCredit,
)
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import RefundAttemptKind, RefundAttemptStatus
from order.models.retail_credit import CreditReason
from order.reporting.month_edges import Edge, month_edges
from order.reporting.turnover import figures
from product.factories import ProductFactory
from tests.utils.mydata import mydata_enabled
from tests.utils.mydata_lifecycle import eur
from tests.utils.turnover import snapshot_sale
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

D = Decimal

FEBRUARY = (date(2026, 2, 1), date(2026, 2, 28))
MARCH = (date(2026, 3, 1), date(2026, 3, 31))
YEAR = (date(2026, 1, 1), date(2026, 12, 31))

#: One minute either side of midnight in Athens: both are 28 February in UTC.
LAST_OF_FEBRUARY = datetime(2026, 2, 28, 21, 59, tzinfo=UTC)
FIRST_OF_MARCH = datetime(2026, 2, 28, 22, 1, tzinfo=UTC)


def _order(
    left: datetime | None,
    gross: str = "124.00",
    document_type: str = OrderDocumentTypeEnum.RECEIPT,
) -> Order:
    """A 24% order of *gross* that left the store at *left*."""
    order = OrderFactory(
        num_order_items=0,
        document_type=document_type,
        status=OrderStatus.DELIVERED if left else OrderStatus.PENDING,
        payment_status=PaymentStatus.COMPLETED,
        shipping_price=eur("0"),
        payment_method_fee=eur("0"),
    )
    order.items.create(
        product=ProductFactory(vat=VatFactory(value=D(24))),
        price=eur(gross),
        quantity=1,
        vat_rate=D(24),
    )
    return snapshot_sale(order, left)


def _receipt(
    order: Order,
    issued: date,
    *,
    status: str = MyDataStatus.CONFIRMED,
    gross: str = "124.00",
) -> Invoice:
    """The order's receipt of *issued*; it has a MARK once myDATA answered."""
    vat = (D(gross) * 24 / 124).quantize(D("0.01"))
    answered = status in {MyDataStatus.CONFIRMED, MyDataStatus.CANCELED}
    return Invoice.objects.create(
        order=order,
        invoice_number=f"INV-2026-{order.pk:06d}",
        issue_date=issued,
        subtotal=eur(str(D(gross) - vat)),
        total_vat=eur(str(vat)),
        total=eur(gross),
        mydata_status=status,
        mydata_mark=400000000000000 + order.pk if answered else None,
    )


def _credit(receipt: Invoice, issued: date, gross: str, **source):
    vat = (D(gross) * 24 / 124).quantize(D("0.01"))
    number = RetailCredit.objects.count() + 1
    return RetailCredit.objects.create(
        order=receipt.order,
        invoice=receipt,
        credit_number=f"CRD-2026-{number:06d}",
        issue_date=issued,
        subtotal=eur(str(D(gross) - vat)),
        total_vat=eur(str(vat)),
        total=eur(gross),
        mydata_status=MyDataStatus.CONFIRMED,
        mydata_mark=500000000000000 + number,
        **source,
    )


def _ledger(order: Order, kind: str, gross: str, when: datetime):
    charge = PaymentTransactionFactory(order=order, amount=eur("500.00"))
    row = PaymentTransactionFactory(
        order=order, kind=kind, amount=eur(gross), charge=charge
    )
    PaymentTransaction.objects.filter(pk=row.pk).update(created_at=when)
    return row


def _onto_gift_card(order: Order, gross: str, when: datetime, attempt=None):
    row = GiftCardTransaction.objects.create(
        gift_card=GiftCardFactory(),
        kind=GiftCardTransactionKind.REFUND_CREDIT,
        amount=D(gross),
        order=order,
        refund_attempt=attempt,
    )
    GiftCardTransaction.objects.filter(pk=row.pk).update(created_at=when)


def _orders(days, edge: Edge) -> list[int]:
    lists = month_edges(*days)
    assert lists is not None
    [found] = [each for each in lists if each.edge == edge]
    return [entry.order_id for entry in found.entries]


def _listed(days) -> dict[Edge, list[int]]:
    """The orders of every list that has any."""
    lists = month_edges(*days)
    assert lists is not None
    assert [each.edge for each in lists] == list(Edge)
    return {
        each.edge: [entry.order_id for entry in each.entries]
        for each in lists
        if each.entries
    }


def test_a_receipt_and_its_parcel_in_one_month_are_in_no_list():
    _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 26))
    _receipt(_order(FIRST_OF_MARCH), date(2026, 3, 1))

    assert _listed(FEBRUARY) == {}
    assert _listed(MARCH) == {}


def test_a_parcel_that_leaves_after_its_receipts_month():
    order = _order(FIRST_OF_MARCH)
    receipt = _receipt(order, date(2026, 2, 27))

    assert _listed(FEBRUARY) == {Edge.NOT_LEFT: [order.pk]}
    assert _listed(MARCH) == {Edge.EARLIER_RECEIPT: [order.pk]}
    [not_left, *_rest] = month_edges(*FEBRUARY)
    [entry] = not_left.entries
    assert entry.document == receipt.invoice_number
    assert entry.mark == receipt.mydata_mark
    assert entry.issued == date(2026, 2, 27)
    assert entry.left == date(2026, 3, 1)
    assert (entry.net, entry.vat, entry.gross) == (
        D("100.00"),
        D("24.00"),
        D("124.00"),
    )


def test_a_parcel_that_has_not_left_at_all():
    order = _order(None)
    _receipt(order, date(2026, 2, 27))

    assert _listed(FEBRUARY) == {Edge.NOT_LEFT: [order.pk]}


def test_a_receipt_issued_after_its_parcels_month():
    order = _order(LAST_OF_FEBRUARY)
    _receipt(order, date(2026, 3, 1))

    assert _listed(MARCH) == {Edge.LATE_RECEIPT: [order.pk]}
    with mydata_enabled():
        assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}


@pytest.mark.parametrize(
    "status",
    [
        MyDataStatus.NOT_SENT,
        MyDataStatus.SUBMITTED,
        MyDataStatus.REJECTED,
    ],
)
def test_a_parcel_whose_receipt_mydata_has_not_registered_has_none(status):
    _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 28))
    order = _order(LAST_OF_FEBRUARY)
    receipt = _receipt(order, date(2026, 2, 28), status=status)

    assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}
    [entry] = month_edges(*FEBRUARY)[2].entries
    assert (entry.document, entry.mark) == (receipt.invoice_number, None)
    assert entry.gross == D("124.00")


def test_a_parcel_with_no_receipt_is_listed_beside_the_stores_own():
    _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 2))
    order = _order(LAST_OF_FEBRUARY)

    with mydata_enabled():
        assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}
        [entry] = month_edges(*FEBRUARY)[2].entries
    assert (entry.document, entry.mark, entry.issued) == ("", None, None)
    assert entry.left == date(2026, 2, 28)


def test_a_receipt_canceled_before_its_parcel_left():
    order = _order(None)
    _receipt(order, date(2026, 2, 27), status=MyDataStatus.CANCELED)

    assert _listed(FEBRUARY) == {Edge.CANCELED: [order.pk]}


def test_a_parcel_that_left_with_its_receipt_canceled_has_none():
    order = _order(LAST_OF_FEBRUARY)
    _receipt(order, date(2026, 2, 28), status=MyDataStatus.CANCELED)

    assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}
    [entry] = month_edges(*FEBRUARY)[2].entries
    assert (entry.document, entry.mark, entry.issued) == ("", None, None)


def _returned_before_a_receipt(
    order: Order, gross: str, when: datetime
) -> None:
    """A refund of *gross* booked at *when*, with its place on the receipt
    the order has not got."""
    CreditAllocation.objects.create(
        order=order,
        refund=_ledger(order, PaymentTransactionKind.REFUND, gross, when),
        rate=D(24),
        amount=eur(gross),
        goods_claimed=D(gross),
        moved_at=when,
    )


class TestASaleRefundedBeforeItsReceipt:
    """It never gets a receipt, so nothing waits for one."""

    @pytest.fixture(autouse=True)
    def _platform_issues(self):
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 2))
        with mydata_enabled():
            yield

    def test_in_full_in_the_month_it_left_is_in_no_list(self):
        _returned_before_a_receipt(
            _order(LAST_OF_FEBRUARY), "124.00", LAST_OF_FEBRUARY
        )

        assert _listed(FEBRUARY) == {}
        assert _listed(YEAR) == {}

    def test_in_full_in_another_month_is_still_a_difference(self):
        order = _order(LAST_OF_FEBRUARY)
        _returned_before_a_receipt(order, "124.00", FIRST_OF_MARCH)

        assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}
        assert _listed(YEAR) == {Edge.NO_RECEIPT: [order.pk]}

    @pytest.mark.parametrize(
        ("captured", "refunded", "listed"),
        [
            ("123.99", "123.99", False),
            ("123.99", "123.98", True),
            ("123.98", "123.98", True),
            ("60.00", "60.00", True),
        ],
    )
    def test_only_a_payment_that_settled_the_order_is_the_whole_of_it(
        self, captured, refunded, listed
    ):
        order = _order(LAST_OF_FEBRUARY)
        _returned_before_a_receipt(order, refunded, LAST_OF_FEBRUARY)
        order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        ).update(amount=eur(captured), created_at=LAST_OF_FEBRUARY)

        assert _listed(FEBRUARY) == (
            {Edge.NO_RECEIPT: [order.pk]} if listed else {}
        )

    @pytest.mark.parametrize("put_back", [False, True])
    def test_money_that_comes_later_changes_no_month_that_is_over(
        self, put_back
    ):
        """A payment a cent short, all of it back in February. In March the
        customer pays 124.00 more: February, and the year, stay as they were.
        The same for a sale that was put back in February."""
        order = _order(LAST_OF_FEBRUARY)
        if put_back:
            Order.objects.filter(pk=order.pk).update(
                closed_unpaid_at=LAST_OF_FEBRUARY - timedelta(days=2),
                sale_restored_at=LAST_OF_FEBRUARY - timedelta(days=1),
                shipped_at=LAST_OF_FEBRUARY - timedelta(days=1),
            )
        _returned_before_a_receipt(order, "123.99", LAST_OF_FEBRUARY)
        order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        ).update(amount=eur("123.99"), created_at=LAST_OF_FEBRUARY)
        assert _listed(FEBRUARY) == _listed(YEAR) == {}

        later = PaymentTransactionFactory(order=order, amount=eur("124.00"))
        PaymentTransaction.objects.filter(pk=later.pk).update(
            created_at=FIRST_OF_MARCH
        )

        assert _listed(FEBRUARY) == _listed(YEAR) == {}

    def test_nor_a_report_that_ends_before_it(self):
        """The same within one month: a report up to the 15th does not know of
        money that came on the 20th."""
        left = datetime(2026, 2, 10, 10, tzinfo=UTC)
        order = _order(left)
        _returned_before_a_receipt(order, "123.99", left)
        order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        ).update(amount=eur("123.99"), created_at=left)
        later = PaymentTransactionFactory(order=order, amount=eur("124.00"))
        PaymentTransaction.objects.filter(pk=later.pk).update(
            created_at=left + timedelta(days=10)
        )

        assert (
            _orders((date(2026, 2, 1), date(2026, 2, 15)), Edge.NO_RECEIPT)
            == []
        )

    def test_in_part_still_waits_for_its_receipt(self):
        order = _order(LAST_OF_FEBRUARY)
        _returned_before_a_receipt(order, "123.99", LAST_OF_FEBRUARY)

        assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}

    @pytest.mark.parametrize(
        ("receipt_first", "listed"), [(True, True), (False, False)]
    )
    def test_a_receipt_waiting_for_mydata_is_credited_for_what_follows_it(
        self, receipt_first, listed
    ):
        order = _order(LAST_OF_FEBRUARY)
        receipt = _receipt(
            order, date(2026, 2, 28), status=MyDataStatus.SUBMITTED
        )
        Invoice.objects.filter(pk=receipt.pk).update(
            created_at=LAST_OF_FEBRUARY
            + timedelta(minutes=-1 if receipt_first else 1)
        )
        _returned_before_a_receipt(order, "124.00", LAST_OF_FEBRUARY)

        expected = {Edge.NO_RECEIPT: [order.pk]} if listed else {}
        assert _listed(FEBRUARY) == expected


class TestCreditDocuments:
    """A credit document is compared with the moment the report counts the
    return it is for."""

    @staticmethod
    def _sold() -> Invoice:
        return _receipt(
            _order(datetime(2026, 1, 10, 12, tzinfo=UTC)), date(2026, 1, 10)
        )

    def _refund(self, receipt, when):
        return {
            "refund": _ledger(
                receipt.order, PaymentTransactionKind.REFUND, "24.80", when
            )
        }

    def _gift_card(self, receipt, when):
        attempt = RefundAttempt.objects.create(
            order=receipt.order,
            kind=RefundAttemptKind.STORED_VALUE,
            status=RefundAttemptStatus.SETTLED,
            amount=eur("24.80"),
        )
        _onto_gift_card(receipt.order, "24.80", when, attempt)
        # Another return of the same order is not this credit's.
        _onto_gift_card(receipt.order, "1.00", datetime(2026, 5, 1, tzinfo=UTC))
        return {"refund_attempt": attempt}

    def _chargeback(self, receipt, when):
        chargeback = _ledger(
            receipt.order,
            PaymentTransactionKind.CHARGEBACK,
            "24.80",
            datetime(2026, 1, 20, tzinfo=UTC),
        )
        ChargebackDecision.objects.create(
            chargeback=chargeback, goods_returned=True
        )
        ChargebackDecision.objects.filter(chargeback=chargeback).update(
            decided_at=when
        )
        return {"chargeback": chargeback, "reason": CreditReason.CHARGEBACK}

    def _refused_parcel(self, receipt, when):
        Order.objects.filter(pk=receipt.order_id).update(
            payment_status=PaymentStatus.CANCELED, closed_unpaid_at=when
        )
        return {"reason": CreditReason.SETTLEMENT}

    def _given_back_after_it_closed(self, receipt, when):
        """The report took the whole sale back when the parcel came back;
        the gift card, given back in May, is part of that."""
        returned = self._gift_card(receipt, datetime(2026, 5, 2, tzinfo=UTC))
        Order.objects.filter(pk=receipt.order_id).update(closed_unpaid_at=when)
        return returned

    def _closed_refunded(self, receipt, when):
        Order.objects.filter(pk=receipt.order_id).update(
            payment_status=PaymentStatus.REFUNDED
        )
        _onto_gift_card(receipt.order, "24.80", when)
        return {"reason": CreditReason.SETTLEMENT}

    SOURCES = (
        "_refund",
        "_gift_card",
        "_chargeback",
        "_refused_parcel",
        "_given_back_after_it_closed",
        "_closed_refunded",
    )

    @pytest.mark.parametrize("source", SOURCES)
    def test_one_dated_in_the_month_after_its_return(self, source):
        receipt = self._sold()
        returned = getattr(self, source)(receipt, LAST_OF_FEBRUARY)
        credit = _credit(receipt, date(2026, 3, 1), "24.80", **returned)

        assert _listed(FEBRUARY) == {Edge.RETURN: [receipt.order_id]}
        assert _listed(MARCH) == {Edge.CREDIT: [receipt.order_id]}
        [entry] = month_edges(*MARCH)[5].entries
        assert entry.document == credit.credit_number
        assert entry.mark == credit.mydata_mark
        assert entry.issued == date(2026, 3, 1)
        assert entry.returned == date(2026, 2, 28)
        assert entry.left == date(2026, 1, 10)
        assert entry.gross == D("24.80")

    @pytest.mark.parametrize("source", SOURCES)
    def test_one_dated_in_the_month_of_its_return(self, source):
        receipt = self._sold()
        returned = getattr(self, source)(receipt, FIRST_OF_MARCH)
        _credit(receipt, date(2026, 3, 31), "24.80", **returned)

        assert _listed((date(2026, 1, 1), MARCH[1])) == {}

    def test_one_of_an_order_that_never_left_has_no_return(self):
        order = _order(None)
        receipt = _receipt(order, date(2026, 2, 27))
        refund = _ledger(
            order, PaymentTransactionKind.REFUND, "124.00", LAST_OF_FEBRUARY
        )
        _credit(receipt, date(2026, 2, 28), "124.00", refund=refund)

        # It is truly in both: myDATA has its receipt and its credit, this
        # report has neither.
        assert _listed(FEBRUARY) == {
            Edge.NOT_LEFT: [order.pk],
            Edge.CREDIT: [order.pk],
        }
        [entry] = month_edges(*FEBRUARY)[5].entries
        assert entry.returned is None

    def test_one_not_registered_or_canceled_is_in_no_list(self):
        receipt = self._sold()
        for status in (MyDataStatus.REJECTED, MyDataStatus.CANCELED):
            credit = _credit(
                receipt,
                date(2026, 3, 1),
                "10.00",
                refund=_ledger(
                    receipt.order,
                    PaymentTransactionKind.REFUND,
                    "10.00",
                    LAST_OF_FEBRUARY,
                ),
            )
            RetailCredit.objects.filter(pk=credit.pk).update(
                mydata_status=status
            )

        lists = month_edges(date(2026, 1, 1), date(2026, 3, 31))
        assert [each.count for each in lists] == [0] * len(Edge)


class TestWhatIsCompared:
    def test_a_store_with_no_receipts_of_its_own_has_no_lists(self):
        _order(LAST_OF_FEBRUARY)

        with mydata_enabled():
            assert month_edges(*FEBRUARY) is None

    @pytest.mark.parametrize("ready", [True, False])
    def test_receipts_never_registered_are_not_the_stores_own(self, ready):
        """A store that issues outside the platform can hold rows that were
        never sent."""
        for left in (LAST_OF_FEBRUARY, FIRST_OF_MARCH):
            _receipt(
                _order(left), date(2026, 2, 28), status=MyDataStatus.NOT_SENT
            )

        with mydata_enabled(ready=ready):
            assert month_edges(*FEBRUARY) is None
            assert month_edges(*YEAR) is None

    def test_a_store_that_switched_on_later_starts_at_its_first_registered(
        self,
    ):
        january = datetime(2026, 1, 20, 12, tzinfo=UTC)
        _receipt(
            _order(january), date(2026, 1, 20), status=MyDataStatus.NOT_SENT
        )
        _order(january)
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 28))

        with mydata_enabled():
            assert month_edges(date(2026, 1, 1), date(2026, 1, 31)) is None
            assert _listed(YEAR) == {}

    def test_a_canceled_receipt_was_registered_too(self):
        order = _order(LAST_OF_FEBRUARY)
        _receipt(order, date(2026, 2, 28), status=MyDataStatus.CANCELED)

        assert _listed(FEBRUARY) == {Edge.NO_RECEIPT: [order.pk]}

    def test_a_period_with_none_of_the_stores_receipts_has_no_lists(self):
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 28))
        _order(datetime(2026, 4, 10, 12, tzinfo=UTC))

        with mydata_enabled():
            assert month_edges(date(2026, 4, 1), date(2026, 4, 30)) is None

    def test_parcels_from_before_the_first_receipt_are_not_listed(self):
        _order(datetime(2026, 2, 9, 12, tzinfo=UTC))
        same_day = _order(datetime(2026, 2, 10, 6, tzinfo=UTC))
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 10))

        with mydata_enabled():
            assert _listed(YEAR) == {Edge.NO_RECEIPT: [same_day.pk]}

    def test_a_store_that_stopped_issuing_has_no_parcels_waiting(self):
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 28))
        later = _order(FIRST_OF_MARCH)

        assert _listed(YEAR) == {}
        with mydata_enabled():
            assert _listed(YEAR) == {Edge.NO_RECEIPT: [later.pk]}

    def test_an_invoice_order_waits_for_no_receipt(self):
        _receipt(_order(LAST_OF_FEBRUARY), date(2026, 2, 1))
        _order(LAST_OF_FEBRUARY, document_type=OrderDocumentTypeEnum.INVOICE)

        with mydata_enabled():
            assert _listed(FEBRUARY) == {}

    def test_an_order_is_in_the_lists_of_both_its_months(self):
        order = _order(FIRST_OF_MARCH)
        _receipt(order, date(2026, 2, 27))

        assert _listed(YEAR) == {
            Edge.NOT_LEFT: [order.pk],
            Edge.EARLIER_RECEIPT: [order.pk],
        }

    def test_a_range_inside_a_month_is_compared_at_its_own_ends(self):
        order = _order(datetime(2026, 3, 20, 12, tzinfo=UTC))
        _receipt(order, date(2026, 3, 16))

        assert _listed((date(2026, 3, 10), date(2026, 3, 17))) == {
            Edge.NOT_LEFT: [order.pk]
        }
        assert _listed((date(2026, 3, 18), date(2026, 3, 31))) == {
            Edge.EARLIER_RECEIPT: [order.pk]
        }
        assert _listed(MARCH) == {}


def test_a_list_states_its_count_and_its_sums():
    for gross in ("124.00", "62.00"):
        order = _order(FIRST_OF_MARCH, gross)
        _receipt(order, date(2026, 2, 27), gross=gross)

    not_left, earlier, *others = month_edges(*FEBRUARY)
    assert (not_left.count, not_left.net, not_left.vat, not_left.gross) == (
        2,
        D("150.00"),
        D("36.00"),
        D("186.00"),
    )
    assert [each.count for each in (earlier, *others)] == [0] * 6
    assert month_edges(*MARCH)[1].gross == D("186.00")


def _in_mydata(start: date, end: date) -> Decimal:
    """What myDATA holds for these days: receipts less credits."""

    def total(model):
        return sum(
            (
                row.total.amount
                for row in model.objects.filter(
                    mydata_status=MyDataStatus.CONFIRMED,
                    issue_date__range=(start, end),
                )
            ),
            D(0),
        )

    return total(Invoice) - total(RetailCredit)


def explained(start: date, end: date) -> Decimal:
    """myDATA's total of these days, less what only it counts, plus what only
    the report counts: the report's total, when the lists name every
    difference."""
    mydata_only = {Edge.NOT_LEFT: 1, Edge.LATE_RECEIPT: 1, Edge.CREDIT: -1}
    report_only = {
        Edge.EARLIER_RECEIPT: 1,
        Edge.NO_RECEIPT: 1,
        Edge.RETURN: -1,
    }
    total = _in_mydata(start, end)
    for each in month_edges(start, end) or []:
        total -= mydata_only.get(each.edge, 0) * each.gross
        total += report_only.get(each.edge, 0) * each.gross
    return total


def test_the_lists_account_for_the_whole_difference_of_every_month():
    """myDATA's month, less what only it counts, plus what only the report
    counts, is the report's month."""
    refund = PaymentTransactionKind.REFUND
    january = datetime(2026, 1, 20, 12, tzinfo=UTC)
    april = datetime(2026, 4, 2, 12, tzinfo=UTC)
    _receipt(_order(january), date(2026, 1, 20))
    _receipt(_order(FIRST_OF_MARCH, "62.00"), date(2026, 2, 26), gross="62.00")
    _receipt(_order(LAST_OF_FEBRUARY, "31.00"), date(2026, 3, 1), gross="31.00")
    _order(LAST_OF_FEBRUARY, "12.40")
    _receipt(
        _order(None, "15.50"),
        date(2026, 2, 27),
        gross="15.50",
        status=MyDataStatus.CANCELED,
    )
    returned = _receipt(
        _order(january, "248.00"), date(2026, 1, 20), gross="248.00"
    )
    _credit(
        returned,
        date(2026, 3, 2),
        "24.80",
        refund=_ledger(returned.order, refund, "24.80", LAST_OF_FEBRUARY),
    )
    _credit(
        returned,
        date(2026, 4, 2),
        "37.20",
        refund=_ledger(returned.order, refund, "37.20", april),
    )
    unsent = _receipt(_order(None, "49.60"), date(2026, 2, 28), gross="49.60")
    _credit(
        unsent,
        date(2026, 3, 3),
        "49.60",
        refund=_ledger(unsent.order, refund, "49.60", FIRST_OF_MARCH),
    )
    _returned_before_a_receipt(
        _order(LAST_OF_FEBRUARY, "37.20"), "37.20", LAST_OF_FEBRUARY
    )

    spans = [
        (date(2026, 1, 1), date(2026, 1, 31)),
        FEBRUARY,
        MARCH,
        (date(2026, 4, 1), date(2026, 4, 30)),
        (date(2026, 2, 27), date(2026, 3, 2)),
        YEAR,
    ]
    with mydata_enabled():
        for start, end in spans:
            [report] = figures(start, end, None)
            assert (start, end, report.gross) == (
                start,
                end,
                explained(start, end),
            )


def test_the_query_count_does_not_grow_with_the_orders(
    django_assert_num_queries,
):
    def one_of_each():
        _receipt(_order(FIRST_OF_MARCH), date(2026, 2, 27))
        receipt = _receipt(_order(LAST_OF_FEBRUARY), date(2026, 3, 1))
        _credit(
            receipt,
            date(2026, 3, 1),
            "10.00",
            refund=_ledger(
                receipt.order,
                PaymentTransactionKind.REFUND,
                "10.00",
                LAST_OF_FEBRUARY,
            ),
        )

    with mydata_enabled():
        one_of_each()
        with django_assert_num_queries(5):
            month_edges(*YEAR)
        for _ in range(4):
            one_of_each()
        with django_assert_num_queries(5):
            lists = month_edges(*YEAR)

    assert [each.count for each in lists] == [5, 5, 5, 5, 0, 5, 5]
