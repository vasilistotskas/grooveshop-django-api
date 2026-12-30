"""The months of a sale put back (#1488): the turnover, the lists that
reconcile it with myDATA, and the cost of its goods.

Each test names the rows it holds of ``docs/order/kept-goods.md``. The moments
are moved to three months, the only thing a test cannot wait for.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from giftcard.services import GiftCardService
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.factories.payment_transaction import PaymentTransactionFactory
from order.lifecycle.kept_goods import customer_kept_the_goods
from order.models import Invoice, Order, OrderItem, RetailCredit
from order.models.chargeback_decision import ChargebackDecision
from order.models.credit_allocation import CreditAllocation
from order.models.invoice import MyDataStatus
from order.models.stock_log import StockLog
from order.reporting import profit
from order.reporting.month_edges import Edge, month_edges
from order.reporting.turnover import Bucket, figures
from order.vat_snapshot import write_vat_lines
from product.models import Product
from tests.integration.order.test_cash_after_close import (
    GIFT,
    TOTAL,
    _collected,
    _order,
    _refund,
)
from tests.integration.order.test_kept_goods import _closes, _now, _shipped
from tests.integration.order.test_month_edges import explained
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import eur

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_weasyprint")]

OCTOBER, NOVEMBER, DECEMBER = (
    timezone.make_aware(datetime(2026, month, 10, 12)) for month in (10, 11, 12)
)
YEAR = (date(2026, 1, 1), date(2026, 12, 31))


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


@pytest.fixture
def closed(aade):
    order = _order()
    write_vat_lines(order)
    _shipped(order)
    _closes(order)
    _collected(order)
    return order


def _at(order: Order, *, shipped, closed, restored) -> None:
    Order.objects.filter(pk=order.pk).update(
        shipped_at=shipped,
        closed_unpaid_at=closed,
        sale_restored_at=restored,
    )


def _dated(document, moment: datetime) -> None:
    type(document).objects.filter(pk=document.pk).update(
        issue_date=moment.date(), created_at=moment
    )


def _net(first, last) -> dict[str, Decimal]:
    return {
        str(row.period)[:7]: row.turnover
        for row in figures(first, last, Bucket.MONTH)
        if row.turnover
    }


class TestTheTurnover:
    def test_t1_out_with_the_close_and_in_again(self, closed):
        customer_kept_the_goods(closed)
        _at(
            closed,
            shipped=OCTOBER,
            closed=NOVEMBER,
            restored=DECEMBER,
        )

        assert _net(*YEAR) == {
            "2026-10": Decimal("100.00"),
            "2026-11": Decimal("-100.00"),
            "2026-12": Decimal("100.00"),
        }

    def test_t2_in_one_month_it_is_the_sale(self, closed):
        customer_kept_the_goods(closed)
        _at(
            closed,
            shipped=OCTOBER,
            closed=OCTOBER + timedelta(days=2),
            restored=OCTOBER + timedelta(days=4),
        )

        assert _net(*YEAR) == {"2026-10": Decimal("100.00")}

    def test_t1_less_what_went_back_until_then(self, closed):
        _refund(closed, "TRX-1", "24.80")
        customer_kept_the_goods(closed)
        _at(
            closed,
            shipped=OCTOBER,
            closed=NOVEMBER,
            restored=DECEMBER,
        )
        closed.payment_transactions.filter(kind="REFUND").update(
            created_at=NOVEMBER + timedelta(days=5)
        )

        assert _net(*YEAR) == {
            "2026-10": Decimal("100.00"),
            "2026-11": Decimal("-100.00"),
            "2026-12": Decimal("80.00"),
        }

        _refund(closed, "TRX-2", "12.40")
        closed.payment_transactions.filter(kind="REFUND").order_by(
            "-pk"
        ).filter(amount=Decimal("12.40")).update(
            created_at=DECEMBER + timedelta(days=5)
        )
        assert _net(*YEAR)["2026-12"] == Decimal("70.00")

    @pytest.mark.parametrize(
        "given_back",
        [OCTOBER, OCTOBER - timedelta(days=5)],
        ids=["by the cancel", "before it"],
    )
    def test_t3_a_canceled_order_counts_from_the_step(self, aade, given_back):
        order = _order(gift=GIFT)
        write_vat_lines(order)
        order.status = OrderStatus.CANCELED
        order.save()
        GiftCardService.credit_refund(order)
        _collected(order)
        customer_kept_the_goods(order)
        _at(
            order,
            shipped=DECEMBER,
            closed=OCTOBER,
            restored=DECEMBER,
        )
        GiftCardTransaction.objects.filter(
            order=order, kind=GiftCardTransactionKind.REFUND_CREDIT
        ).update(created_at=given_back)

        # 124 less 40 given back, without VAT.
        assert _net(*YEAR) == {"2026-12": Decimal("67.74")}

    def test_t3_a_dispute_lost_before_the_cancel_moves_no_past_month(
        self, aade
    ):
        order = _order()
        write_vat_lines(order)
        order.status = OrderStatus.CANCELED
        order.save()
        _collected(order)
        customer_kept_the_goods(order)
        _at(order, shipped=DECEMBER, closed=OCTOBER, restored=DECEMBER)
        ChargebackDecision.objects.create(
            chargeback=PaymentTransactionFactory(
                order=order,
                kind=PaymentTransactionKind.CHARGEBACK,
                charge=order.payment_transactions.get(),
                amount=eur("24.80"),
            ),
            goods_returned=True,
            decided_at=OCTOBER - timedelta(days=5),
        )

        assert _net(*YEAR) == {"2026-12": Decimal("80.00")}


def _month(moment: datetime) -> tuple[date, date]:
    first = moment.date().replace(day=1)
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def _lists(moment: datetime) -> dict[Edge, list[Decimal]]:
    return {
        each.edge: [entry.gross for entry in each.entries]
        for each in month_edges(*_month(moment)) or []
        if each.entries
    }


def _every_month_is_explained(*, but=()) -> None:
    for moment in (OCTOBER, NOVEMBER, DECEMBER):
        if moment in but:
            continue
        [report] = figures(*_month(moment), None)
        assert (moment, report.gross) == (moment, explained(*_month(moment)))


class TestReceiptsAndMonths:
    def test_m1_a_returned_order_names_no_difference(self, closed):
        first = closed.invoice
        customer_kept_the_goods(closed)
        _at(closed, shipped=OCTOBER, closed=NOVEMBER, restored=DECEMBER)
        _dated(first, OCTOBER)
        _dated(_now(closed).invoice, DECEMBER)
        _dated(RetailCredit.objects.get(order=closed), NOVEMBER)

        assert [_lists(m) for m in (OCTOBER, NOVEMBER, DECEMBER)] == [{}] * 3
        _every_month_is_explained()

    def test_m2_a_canceled_orders_lists_do_not_change(self, aade):
        """The courier did not stop the parcel, so the receipt of the canceled
        order was credited: nothing had left under the two."""
        order = _order()
        write_vat_lines(order)
        first = _shipped(order)
        assert first is not None
        _closes(order)
        _collected(order)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED,
            shipped_at=None,
            closed_unpaid_at=OCTOBER,
        )
        _dated(first, OCTOBER)
        credit = RetailCredit.objects.get(order=order)
        _dated(credit, OCTOBER)
        before = {Edge.NOT_LEFT: [TOTAL], Edge.CREDIT: [TOTAL]}
        assert _lists(OCTOBER) == before

        customer_kept_the_goods(order)
        _at(order, shipped=DECEMBER, closed=OCTOBER, restored=DECEMBER)
        _dated(_now(order).invoice, DECEMBER)

        assert _lists(OCTOBER) == before
        assert _lists(DECEMBER) == {}
        _every_month_is_explained()
        [not_left, *_rest] = month_edges(*_month(OCTOBER))
        assert not_left.entries[0].left is None

    def test_m2_a_receipt_canceled_in_mydata_stays_listed(self, aade):
        order = _order()
        write_vat_lines(order)
        first = _shipped(order)
        assert first is not None
        _closes(order)
        _collected(order)
        RetailCredit.objects.filter(order=order).delete()
        Invoice.objects.filter(pk=first.pk).update(
            mydata_status=MyDataStatus.CANCELED
        )
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED, shipped_at=None
        )
        customer_kept_the_goods(order)
        _at(order, shipped=DECEMBER, closed=OCTOBER, restored=DECEMBER)
        _dated(first, OCTOBER)
        _dated(_now(order).invoice, DECEMBER)

        assert _lists(OCTOBER) == {Edge.CANCELED: [TOTAL]}
        assert _lists(DECEMBER) == {}
        _every_month_is_explained()

    @pytest.mark.parametrize("credited", [None, "before it", "after it"])
    def test_m3_the_first_receipt_stands(self, credited):
        """Issued by hand, and never credited for the close. What went back
        since then is credited on it, before the step or after it."""
        with mydata_enabled(auto_submit=False), FakeAade():
            order = _order()
            write_vat_lines(order)
            first = _shipped(order)
            _closes(order)
            _collected(order)
            _refund(order, "TRX-1", "24.80")
            customer_kept_the_goods(order)
            _at(order, shipped=OCTOBER, closed=NOVEMBER, restored=DECEMBER)
            _dated(first, OCTOBER)
            order.payment_transactions.filter(kind="REFUND").update(
                created_at=NOVEMBER + timedelta(days=5)
            )
            CreditAllocation.objects.filter(order=order).update(
                moved_at=NOVEMBER + timedelta(days=5)
            )
            if credited:
                refund = order.payment_transactions.get(kind="REFUND")
                _dated(
                    RetailCredit.objects.create(
                        order=order,
                        invoice=first,
                        refund=refund,
                        credit_number="CRD-1",
                        issue_date=date(2026, 12, 12),
                        total=refund.amount,
                        total_vat=refund.amount
                        * Decimal("0.24")
                        / Decimal("1.24"),
                        mydata_mark=9,
                        mydata_status=MyDataStatus.CONFIRMED,
                    ),
                    NOVEMBER + timedelta(days=6)
                    if credited == "before it"
                    else DECEMBER + timedelta(days=2),
                )

            assert _lists(OCTOBER) == {}
            assert _lists(DECEMBER) == {
                Edge.EARLIER_RECEIPT: [
                    Decimal("99.20") if credited == "before it" else TOTAL
                ]
            }
            # The return of a closed order that no document credited is named
            # by no list, nor is one that waits for its credit.
            _every_month_is_explained(
                but=(NOVEMBER,) if credited else (NOVEMBER, DECEMBER)
            )

    @pytest.mark.parametrize("issued", [False, True])
    def test_m4_a_new_receipt_that_is_late(self, issued):
        """By hand, a month after the step, or not yet."""
        with mydata_enabled(), FakeAade():
            order = _order()
            write_vat_lines(order)
            first = _shipped(order)
            _closes(order)
            _collected(order)
            _refund(order, "TRX-1", "24.80")
            customer_kept_the_goods(order)
            _at(
                order,
                shipped=OCTOBER - timedelta(days=30),
                closed=OCTOBER,
                restored=NOVEMBER,
            )
            _dated(first, OCTOBER - timedelta(days=30))
            _dated(RetailCredit.objects.get(order=order), OCTOBER)
            order.payment_transactions.filter(kind="REFUND").update(
                created_at=OCTOBER + timedelta(days=2)
            )
            CreditAllocation.objects.filter(order=order).update(
                moved_at=OCTOBER + timedelta(days=2)
            )
            new = _now(order).invoice
            assert new is not None
            if issued:
                _dated(new, DECEMBER)
            else:
                new.delete()
            # The lists show only in a month the store issued a receipt in.
            another = _order()
            write_vat_lines(another)
            _dated(_shipped(another), NOVEMBER)
            Order.objects.filter(pk=another.pk).update(shipped_at=NOVEMBER)

            assert _lists(NOVEMBER) == {Edge.NO_RECEIPT: [Decimal("99.20")]}
            assert _lists(DECEMBER) == (
                {Edge.LATE_RECEIPT: [Decimal("99.20")]} if issued else {}
            )
            _every_month_is_explained()


class TestTheCostOfTheGoods:
    @staticmethod
    def _costs() -> dict[str, Decimal]:
        return {
            str(row.period)[:7]: row.cogs
            for row in profit.figures(*YEAR, Bucket.MONTH)
            if row.cogs
        }

    def test_a_restock_that_names_no_line_changes_no_past_month(self, aade):
        """One unit came back before ``StockLog.order_item`` was kept, and the
        other after the sale was put back."""
        order = _order()
        order.items.update(quantity=2, price=Decimal("62.00"))
        write_vat_lines(order)
        item = order.items.get()
        OrderItem.objects.filter(pk=item.pk).update(unit_cost=Decimal("30.00"))
        _shipped(order)
        _closes(order)
        _collected(order)
        item.refund(1, performed_by=None)
        StockLog.objects.filter(order=order).update(
            order_item=None, created_at=OCTOBER
        )
        customer_kept_the_goods(order, came_back={item.pk: 1})
        _at(order, shipped=OCTOBER, closed=OCTOBER, restored=NOVEMBER)
        assert self._costs() == {"2026-10": Decimal("60.00")}

        item.refund(1, performed_by=None)
        StockLog.objects.filter(order_item=item).update(created_at=DECEMBER)

        assert self._costs() == {
            "2026-10": Decimal("60.00"),
            "2026-12": Decimal("-30.00"),
        }

    @pytest.mark.parametrize("on_the_shelf", [0, 1])
    def test_it_is_charged_whatever_the_shelf_still_held(
        self, aade, on_the_shelf
    ):
        order = _order()
        write_vat_lines(order)
        item = order.items.get()
        OrderItem.objects.filter(pk=item.pk).update(unit_cost=Decimal("30.00"))
        _shipped(order)
        _closes(order)
        _collected(order)
        item.refund(1, performed_by=None)
        # Another order took the unit meanwhile, or did not.
        Product.objects.filter(pk=item.product_id).update(stock=on_the_shelf)
        customer_kept_the_goods(order, came_back={item.pk: 0})
        _at(order, shipped=OCTOBER, closed=NOVEMBER, restored=DECEMBER)
        StockLog.objects.filter(order=order).update(created_at=NOVEMBER)

        assert self._costs() == {
            "2026-10": Decimal("30.00"),
            "2026-11": Decimal("-30.00"),
            "2026-12": Decimal("30.00"),
        }

        # Really returned later: its cost goes out once more.
        item.refund(1, performed_by=None)
        StockLog.objects.filter(
            order=order, operation_type=StockLog.OPERATION_INCREMENT
        ).order_by("-pk").filter(created_at__gt=NOVEMBER).update(
            created_at=DECEMBER
        )
        assert "2026-12" not in self._costs()
