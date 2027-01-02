"""A courier's cash for an order whose payment had all gone back, and a
customer who kept the goods (#1563).

Each test names the rows it holds of ``docs/order/kept-goods.md``. AADE and the
payment provider are the seams faked.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from html import unescape

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from loyalty.models import PointsTransaction
from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation.blockers import understated_orders
from order.accounting.credit_documents import create_pending_credits
from order.accounting.receipt_rules import sales_without_receipt
from order.emails.ops import Overcharged
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    Document,
    KeptGoodsRefused,
    customer_kept_the_goods,
)
from order.lifecycle.service import OrderLifecycleService
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
    OrderItem,
    RetailCredit,
)
from order.models.history import OrderHistory
from order.models.invoice import MyDataStatus
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.reporting.month_edges import Edge, month_edges
from order.reporting.turnover import Bucket, figures
from order.tasks.receipts import issue_receipt_for_staff
from order.vat_snapshot import write_vat_lines
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_weasyprint")]

ZERO = Decimal(0)
TOTAL, GIFT = Decimal("124.00"), Decimal("40.00")
CONFIRMED = MyDataStatus.CONFIRMED
OCTOBER, NOVEMBER, DECEMBER = (
    timezone.make_aware(datetime(2026, month, 10, 12)) for month in (10, 11, 12)
)


def _now(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


def _paid(*, gift: Decimal = ZERO, receipt: bool = False, **fields) -> Order:
    """A sale of 124 euros paid by card, *gift* of it by gift card."""
    order = paid_receipt_order(
        lines=(("24", str(TOTAL)),), **{"payment_id": "pi_1", **fields}
    )
    write_vat_lines(order)
    if gift:
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=eur(str(gift)), amount_due=eur(str(TOTAL - gift))
        )
        PaymentTransaction.objects.filter(order=order).update(
            amount=eur(str(TOTAL - gift))
        )
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=eur(str(gift))),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-gift,
            order=order,
        )
    if receipt:
        registered_receipt_of(_now(order))
    return _now(order)


def _refund(
    order: Order, amount: str | None = None, prefix: str = "re", how: str = ""
) -> None:
    with FakeStripeRefunds(id_prefix=prefix):
        RefundService.refund_order(
            _now(order),
            amount=eur(amount) if amount else None,
            repayment_reference=how,
        )


def _sent(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.SHIPPED, shipped_at=timezone.now()
    )


def _cash(order: Order, number: str = "9900000001") -> CashSettlement:
    return OfflineSettlementService.settle_cod_payment(
        _now(order),
        amount=order.amount_due,
        provider="acs_cod",
        reference=number,
    )


def _receipts(order: Order) -> list[tuple[Decimal, bool, str]]:
    return [
        (row.total.amount, row.superseded_at is None, row.mydata_status)
        for row in Invoice.objects.filter(order=order).order_by("pk")
    ]


def _credits(order: Order) -> list[Decimal]:
    return [
        row.total.amount
        for row in RetailCredit.objects.filter(order=order).order_by("pk")
    ]


def _too_much(order: Order) -> Decimal:
    order = _now(order)
    too_much = Overcharge.overcharge_held(order)
    assert (order.overcharged_at is not None) == (too_much > 0)
    assert (order in Order.objects.overcharged()) == (too_much > 0)
    return too_much


def _stands(order: Order) -> tuple[str, str, str]:
    order = _now(order)
    return order.status, order.payment_status, order.payment_method


def _notes(order: Order) -> str:
    return "\n".join(
        str(row.new_value["note"])
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    )


def _net() -> dict[str, Decimal]:
    today = timezone.localdate()
    return {
        str(row.period)[:7]: row.turnover
        for row in figures(date(2026, 1, 1), today, Bucket.MONTH)
        if row.turnover
    }


def _all_net() -> Decimal:
    return sum(_net().values(), ZERO)


PAID_AGAIN = (OrderStatus.COMPLETED, PaymentStatus.COMPLETED, "acs_cod")


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


@pytest.fixture
def before_the_receipt(aade) -> Order:
    """Refunded in full, and then sent for cash, which was collected."""
    order = _paid()
    _refund(order)
    _sent(order)
    assert _cash(order) is CashSettlement.SECOND
    return _now(order)


@pytest.fixture
def credited(aade) -> Order:
    """The same, with a receipt from before the refund."""
    order = _paid(receipt=True)
    _sent(order)
    _refund(order)
    create_pending_credits(order.pk)
    _registered(order)
    assert _cash(order) is CashSettlement.SECOND
    return _now(order)


def _registered(order: Order) -> None:
    assert not RetailCredit.objects.filter(
        order=order, mydata_mark__isnull=True
    ).exists()


class TestTheSaleCountsAgain:
    def test_b1_with_its_first_receipt(self, before_the_receipt):
        order = before_the_receipt
        assert _too_much(order) == TOTAL
        assert _receipts(order) == []
        assert _all_net() == ZERO
        assert kept_goods.is_offered(order)
        assert kept_goods.describe(order).document is Document.NEW

        customer_kept_the_goods(order)

        assert _stands(order) == PAID_AGAIN
        assert _too_much(order) == ZERO
        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _credits(order) == []
        assert _all_net() == Decimal("100.00")
        assert not kept_goods.is_offered(_now(order))

    def test_b2_with_a_new_receipt_beside_the_credited_one(self, credited):
        assert _receipts(credited) == [(TOTAL, True, CONFIRMED)]
        assert _credits(credited) == [TOTAL]
        first = credited.invoice
        assert first is not None

        customer_kept_the_goods(credited)

        assert _receipts(credited) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]
        assert _stands(credited) == PAID_AGAIN
        assert _too_much(credited) == ZERO
        assert _all_net() == Decimal("100.00")
        # Nothing more is owed: asked again, no document follows.
        create_pending_credits(credited.pk)
        assert _credits(credited) == [TOTAL]
        credit = RetailCredit.objects.get(order=credited)
        assert first.invoice_number in _notes(credited)
        assert credit.credit_number in _notes(credited)

    def test_b3_less_the_cash_given_back_since(self, credited):
        _refund(credited, "24.00", how="TRX-1")
        assert _too_much(credited) == Decimal("100.00")

        customer_kept_the_goods(credited)

        assert _receipts(credited)[1] == (Decimal(100), True, CONFIRMED)
        assert _stands(credited) == (
            OrderStatus.COMPLETED,
            PaymentStatus.PARTIALLY_REFUNDED,
            "acs_cod",
        )
        assert _too_much(credited) == ZERO
        # 124 less 24, without VAT.
        assert _all_net() == Decimal("80.65")
        create_pending_credits(credited.pk)
        assert _credits(credited) == [TOTAL]

    @pytest.mark.parametrize("receipt", [True, False])
    def test_b4_less_the_gift_card_the_customer_has(self, aade, receipt):
        order = _paid(gift=GIFT, receipt=receipt)
        _sent(order)
        _refund(order)
        create_pending_credits(order.pk)
        assert _now(order).payment_status == PaymentStatus.REFUNDED
        _cash(order)
        assert kept_goods.describe(_now(order)).gift_card_returned == eur(
            str(GIFT)
        )

        customer_kept_the_goods(order)

        assert _receipts(order)[-1] == (TOTAL - GIFT, True, CONFIRMED)
        assert _too_much(order) == ZERO
        assert _all_net() == Decimal("67.74")
        assert _now(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_b7_on_a_receipt_nothing_was_credited_on(self):
        with mydata_enabled(auto_submit=False), FakeAade():
            order = _paid(receipt=True)
            _sent(order)
            _refund(order)
            _cash(order)
            assert kept_goods.describe(_now(order)).document is Document.FIRST

            customer_kept_the_goods(order)
            create_pending_credits(order.pk)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _credits(order) == []
        assert _too_much(order) == ZERO

    def test_by_hand_staff_issue_the_receipt(self):
        with mydata_enabled(auto_submit=False), FakeAade():
            order = _paid()
            _refund(order)
            _sent(order)
            _cash(order)
            customer_kept_the_goods(order)
            assert _receipts(order) == []
            assert list(sales_without_receipt()) == [order]

            assert issue_receipt_for_staff(_now(order)) is None

            assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
            assert not sales_without_receipt().exists()

    def test_b10_after_cash_that_was_paid_back(self, aade):
        order = _paid(
            paid_online=False, status=OrderStatus.DELIVERED, shipped_at=DECEMBER
        )
        _cash(order, "A")
        _refund(order, how="TRX-1")
        assert _cash(order, "B") is CashSettlement.SECOND
        assert _too_much(order) == TOTAL

        customer_kept_the_goods(order)

        assert _stands(order) == PAID_AGAIN
        assert _too_much(order) == ZERO
        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]

    def test_b15_of_an_order_canceled_before_it_left(self, aade):
        order = _paid()
        item = order.items.get()
        type(item.product).objects.filter(pk=item.product_id).update(stock=7)
        order.status = OrderStatus.CANCELED
        order.save()
        _refund(order)
        _cash(order)

        customer_kept_the_goods(order)

        now = _now(order)
        assert _stands(order) == PAID_AGAIN
        assert now.shipped_at == now.sale_restored_at
        assert _net() == {
            str(timezone.localdate())[:7]: Decimal("100.00"),
        }

    def test_b18_a_duplicate_payment_stays_too_much(self, before_the_receipt):
        order = before_the_receipt
        LedgerEntries.record_charge(
            order, amount=eur("124.00"), provider="stripe", reference="pi_2"
        )
        assert _too_much(order) == 2 * TOTAL

        customer_kept_the_goods(order)

        assert _too_much(order) == TOTAL
        _refund(order, str(TOTAL), prefix="re_dup", how="TRX-1")
        assert _too_much(order) == ZERO
        assert _credits(order) == []


class TestWhatFollows:
    def test_b13_a_refund_is_of_the_new_sale(self, credited):
        customer_kept_the_goods(credited)

        _refund(credited, how="TRX-1")

        new = _now(credited).invoice
        assert [
            (row.invoice == new, row.total.amount)
            for row in RetailCredit.objects.filter(order=credited).order_by(
                "pk"
            )
        ] == [(False, TOTAL), (True, TOTAL)]
        assert _now(credited).payment_status == PaymentStatus.REFUNDED
        assert _too_much(credited) == ZERO
        assert _all_net() == ZERO

    def test_b13_by_its_lines(self, before_the_receipt):
        """The units had been paid back once, for the sale before."""
        order = before_the_receipt
        customer_kept_the_goods(order)

        RefundService.refund_order(
            _now(order),
            lines=[(order.items.get(), 1)],
            repayment_reference="TRX-1",
        )

        assert _credits(order) == [TOTAL]

    @pytest.mark.parametrize("before", ["credited", "before_the_receipt"])
    def test_b14_the_first_refund_failed_after_all(self, request, before):
        order = request.getfixturevalue(before)
        customer_kept_the_goods(order)
        net = _all_net()

        RefundBooking.book_refund_reversal(
            _now(order),
            charge=PaymentTransaction.objects.get(
                order=order, kind=PaymentTransactionKind.CHARGE
            ),
            amount=eur(str(TOTAL)),
            reference=PaymentTransaction.objects.get(
                order=order, kind=PaymentTransactionKind.REFUND
            ).provider_reference,
        )

        # The card's 124 are held again, beside the cash.
        assert _too_much(order) == TOTAL
        assert _all_net() == net
        assert not understated_orders().exists()

    def test_it_is_judged_by_its_own_payment_from_then_on(
        self, before_the_receipt
    ):
        customer_kept_the_goods(before_the_receipt)

        assert _cash(before_the_receipt, "B") is CashSettlement.SECOND

        assert _too_much(before_the_receipt) == TOTAL
        assert not kept_goods.is_offered(_now(before_the_receipt))


class TestTheMonths:
    def test_a_past_month_never_moves(self, credited):
        """Out in the month it went back, and in again with the step."""
        first = credited.invoice
        assert first is not None
        customer_kept_the_goods(credited)
        new = _now(credited).invoice
        assert new is not None
        Order.objects.filter(pk=credited.pk).update(
            shipped_at=OCTOBER, sale_restored_at=DECEMBER
        )
        PaymentTransaction.objects.filter(
            order=credited, kind=PaymentTransactionKind.REFUND
        ).update(created_at=NOVEMBER)
        for document, moment in (
            (first, OCTOBER),
            (RetailCredit.objects.get(order=credited), NOVEMBER),
            (new, DECEMBER),
        ):
            type(document).objects.filter(pk=document.pk).update(
                issue_date=moment.date(), created_at=moment
            )

        assert _net() == {
            "2026-10": Decimal("100.00"),
            "2026-11": Decimal("-100.00"),
            "2026-12": Decimal("100.00"),
        }
        # myDATA has each of them in the same month.
        edges = month_edges(date(2026, 10, 1), date(2026, 12, 31))
        assert edges is not None
        assert [edge.edge for edge in edges if edge.entries] == []

    def test_a_receipt_later_than_the_parcel_says_whose_vat_it_is(self, aade):
        order = _paid()
        _refund(order)
        _sent(order)
        Order.objects.filter(pk=order.pk).update(shipped_at=OCTOBER)
        _cash(order)
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(kept_goods, "store_language", lambda: "en")
            customer_kept_the_goods(order)

        assert "for the period the parcel left" in _notes(order)
        edges = month_edges(date(2026, 10, 1), date(2026, 10, 31))
        assert edges is not None
        assert [
            (edge.edge, [entry.order_id for entry in edge.entries])
            for edge in edges
            if edge.entries
        ] == [(Edge.NO_RECEIPT, [order.pk])]


@pytest.mark.assert_english
class TestWhenItIsNotOffered:
    @staticmethod
    def _refused(order: Order, why: str) -> None:
        before = (_stands(order), _receipts(order), _notes(order))
        with pytest.raises(KeptGoodsRefused, match=why):
            customer_kept_the_goods(order)
        assert (_stands(order), _receipts(order), _notes(order)) == before

    @pytest.mark.parametrize("back", [None, "24.00"])
    def test_b8_b9_a_payment_that_was_still_held(self, aade, back):
        """The sale stands for it, so the cash is a second payment."""
        order = _paid()
        if back:
            _refund(order, back)
        _sent(order)
        _cash(order)
        assert _too_much(order) > 0

        assert not kept_goods.is_offered(_now(order))
        self._refused(order, "refund what is above the order")

    def test_the_cash_of_an_ordinary_order(self, aade):
        order = _paid(paid_online=False)
        _sent(order)
        OfflineSettlementService.settle_cod_payment(
            order, amount=eur("130.00"), provider="acs_cod", reference="A"
        )
        Order.objects.filter(pk=order.pk).update(paid_at=None)
        assert _too_much(order) == Decimal("6.00")

        assert not kept_goods.is_offered(_now(order))

    def test_b5_a_receipt_that_stands_for_the_gift_card(self, aade):
        order = _paid(gift=GIFT, receipt=True)
        _sent(order)
        _refund(order, str(TOTAL - GIFT))
        create_pending_credits(order.pk)
        _cash(order)

        assert kept_goods.is_offered(_now(order))
        self._refused(order, "still stands for €40.00")

    def test_b21_a_receipt_that_stands_for_disputed_goods(self, aade):
        """Only the 24 that were credited need a document: one for the whole
        cash beside the 100 would document 224."""
        order = _paid(receipt=True)
        _sent(order)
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
        decide_chargebacks(order.pk, goods_returned=False, user=None)
        _cash(order)
        assert _too_much(order) == Decimal("24.00")

        self._refused(order, "still stands for €100.00")
        why = str(kept_goods.refusal(_now(order)))
        assert "only what was credited needs a receipt: issue one" in why
        assert "for €24.00, not for the whole cash" in why
        assert "gift card" not in why

    def test_b11_a_closed_order_waits_for_the_decision_too(self, aade):
        order = _paid(paid_online=False, receipt=True)
        _sent(order)
        OrderLifecycleService.update_order_status(
            _now(order), OrderStatus.RETURNED
        )
        late, _created = LedgerEntries.record_charge(
            _now(order), amount=eur("124.00"), provider="stripe", reference="p"
        )
        LedgerEntries.record_chargeback(
            _now(order), charge=late, amount=eur("124.00"), reference="dp_1"
        )
        _cash(order)
        self._refused(order, "nobody has said yet whether its goods came back")

        decide_chargebacks(order.pk, goods_returned=True, user=None)
        create_pending_credits(order.pk)
        customer_kept_the_goods(order)

        assert _too_much(order) == ZERO
        assert _receipts(order)[-1] == (TOTAL, True, CONFIRMED)
        assert _all_net() == Decimal("100.00")

    def test_b6_a_credit_mydata_has_not_registered(self, credited):
        RetailCredit.objects.filter(order=credited).update(
            mydata_mark=None, mydata_status=MyDataStatus.REJECTED
        )
        self._refused(credited, "press “Issue credit documents")

    def test_b11_a_dispute_nobody_has_judged(self, aade):
        order = _paid()
        _refund(order, "24.00")
        LedgerEntries.record_chargeback(
            _now(order),
            charge=PaymentTransaction.objects.get(
                order=order, kind=PaymentTransactionKind.CHARGE
            ),
            amount=eur("100.00"),
            reference="dp_1",
        )
        _sent(order)
        _cash(order)
        assert _too_much(order) == Decimal("24.00")
        assert kept_goods.is_offered(_now(order))
        self._refused(order, "nobody has said yet whether its goods came back")

        decide_chargebacks(order.pk, goods_returned=True, user=None)
        assert _too_much(order) == TOTAL

        customer_kept_the_goods(order)

        assert _stands(order) == PAID_AGAIN
        assert _too_much(order) == ZERO
        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _all_net() == Decimal("100.00")
        # What is given back of it is goods, not the payment the bank took.
        _refund(order, "24.00", how="TRX-1")
        assert _credits(order) == [Decimal("24.00")]
        assert _all_net() == Decimal("80.65")

    @pytest.mark.parametrize("judged", [False, True])
    def test_b20_a_payment_lost_to_a_dispute(self, aade, judged):
        """Nothing of the sale was undone: the cash took its place."""
        order = _paid()
        LedgerEntries.record_chargeback(
            _now(order),
            charge=PaymentTransaction.objects.get(
                order=order, kind=PaymentTransactionKind.CHARGE
            ),
            amount=eur(str(TOTAL)),
            reference="dp_1",
        )
        if judged:
            decide_chargebacks(order.pk, goods_returned=False, user=None)
        _sent(order)
        _cash(order)

        assert _too_much(order) == ZERO
        assert not kept_goods.is_offered(_now(order))

    def test_b12_a_refund_without_a_result(self, before_the_receipt):
        RefundAttempt.objects.create(
            order=before_the_receipt,
            amount=eur("24.00"),
            charge=PaymentTransaction.objects.get(
                order=before_the_receipt,
                kind=PaymentTransactionKind.COD_COLLECTION,
            ),
        )
        self._refused(before_the_receipt, "no result yet")

    def test_b12_a_cancel_of_the_credit_without_an_answer(self, credited):
        RetailCredit.objects.filter(order=credited).update(
            mydata_cancel_unanswered_at=timezone.now()
        )
        self._refused(credited, "not known whether myDATA canceled")

    def test_b16_twice(self, before_the_receipt):
        customer_kept_the_goods(before_the_receipt)
        self._refused(before_the_receipt, "put back already")

    def test_all_of_the_cash_paid_back(self, before_the_receipt):
        _refund(before_the_receipt, how="TRX-1")
        assert _too_much(before_the_receipt) == ZERO
        assert not kept_goods.is_offered(_now(before_the_receipt))


class TestTheOrder:
    def test_b19_units_on_the_shelf_are_asked_about(self, aade):
        """The refund that named them was of the sale before."""
        order = _paid()
        item = order.items.get()
        product = item.product
        with FakeStripeRefunds():
            RefundService.refund_order(_now(order), lines=[(item, 1)])
        _sent(order)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.DELIVERED)
        OrderItem.objects.get(pk=item.pk).refund(1, performed_by=None)
        product.refresh_from_db()
        stock = product.stock
        _cash(order)
        sale = kept_goods.describe(_now(order))
        assert [(line.came_back, line.restocked) for line in sale.unclear] == [
            (0, 1)
        ]

        customer_kept_the_goods(order, came_back={item.pk: 0})

        product.refresh_from_db()
        assert product.stock == stock - 1
        assert OrderItem.objects.get(pk=item.pk).refunded_quantity == 0

    def test_one_completed_already_keeps_its_day(self, aade):
        order = _paid(receipt=True)
        _sent(order)
        for status in (OrderStatus.DELIVERED, OrderStatus.COMPLETED):
            OrderLifecycleService.update_order_status(_now(order), status)
        _refund(order)
        create_pending_credits(order.pk)
        _cash(order)
        moved_at = _now(order).status_updated_at
        said = OrderHistory.objects.deliveries().filter(order=order).count()

        customer_kept_the_goods(order)

        assert _stands(order) == PAID_AGAIN
        assert _now(order).status_updated_at == moved_at
        assert (
            OrderHistory.objects.deliveries().filter(order=order).count()
            == said
        )

    def test_it_earns_the_points_the_refund_withheld(
        self, aade, settings, django_capture_on_commit_callbacks, monkeypatch
    ):
        """Completed after its refund, it had earned none."""
        monkeypatch.setattr(
            "loyalty.services.LoyaltyService.is_enabled",
            classmethod(lambda cls: True),
        )
        order = _paid(user=UserAccountFactory())
        type(order.items.get().product).objects.filter(
            pk=order.items.get().product_id
        ).update(points=5)
        _refund(order)
        with django_capture_on_commit_callbacks(execute=True):
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.DELIVERED, shipped_at=timezone.now()
            )
            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.COMPLETED
            )
        earned = PointsTransaction.objects.filter(reference_order=order)
        assert not earned.exists()
        _cash(order)

        with django_capture_on_commit_callbacks(execute=True):
            customer_kept_the_goods(order)

        assert earned.exists()

    def test_the_refund_stays_in_the_books_of_the_sale_before(self, credited):
        customer_kept_the_goods(credited)

        [row] = CreditAllocation.objects.filter(order=credited)
        assert (row.goods_claimed, row.sold_again_at) == (
            TOTAL,
            _now(credited).sale_restored_at,
        )
        assert PaymentLedger.refunded(_now(credited)) == TOTAL


@pytest.fixture
def staff(client: Client):
    user = UserAccountFactory(admin=True)
    client.force_login(user, backend=PLATFORM_STAFF_BACKEND_PATH)
    return user


def _dialog(order: Order) -> str:
    return reverse("admin:order_order_put_sale_back", args=[order.pk])


@pytest.mark.assert_english
class TestWhatStaffMeet:
    def test_the_alert_names_the_step(self, aade, monkeypatch, caplog):
        told: list[Overcharged] = []
        monkeypatch.setattr(
            "order.payments.overcharge.email_send.send_email",
            lambda _key, about: told.append(about),
        )
        order = _paid()
        _refund(order)
        _cash(order)

        assert [alert.given_back for alert in told] == [eur(str(TOTAL))]
        assert "press “The customer kept the goods”" in _notes(order)
        assert "staff put the sale back" in caplog.text

    def test_the_page_offers_it_and_keeps_who_said_so(
        self, before_the_receipt, client, staff
    ):
        order = before_the_receipt
        page = client.get(reverse("admin:order_order_change", args=[order.pk]))
        assert _dialog(order) in page.content.decode()

        window = client.get(_dialog(order))
        assert "had been paid for it had gone back" in " ".join(
            unescape(window.content.decode()).split()
        )
        answer = client.post(
            _dialog(order),
            {
                "shown": window.context["form"]["shown"].value(),
                "_form_submitted": "on",
            },
        )

        said = [str(message) for message in get_messages(answer.wsgi_request)]
        assert said == [f"The sale of order {order.pk} is put back."]
        assert _stands(order) == PAID_AGAIN
        assert f"{staff}." in _notes(order)
        page = client.get(reverse("admin:order_order_change", args=[order.pk]))
        assert _dialog(order) not in page.content.decode()
