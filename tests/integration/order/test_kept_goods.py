"""An order that closed unpaid while its customer kept the goods (#1488).

Each test names the rows it holds of ``docs/order/kept-goods.md``. AADE is the
only seam faked: receipts and credits go through the platform's own tasks.
"""

from __future__ import annotations

from decimal import Decimal
from html import unescape
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from giftcard.services import GiftCardService
from loyalty.enum import TransactionType
from loyalty.factories.transaction import PointsTransactionFactory
from loyalty.services import LoyaltyService
from order.accounting.credit_documents import create_pending_credits
from order.accounting.return_documents import (
    order_marked_returned,
    orders_owing_return_receipt,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.inventory.stock import StockManager
from order.lifecycle import kept_goods
from order.lifecycle.kept_goods import (
    KeptGoodsRefused,
    customer_kept_the_goods,
)
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order, RetailCredit
from order.models.history import OrderHistory
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason
from order.models.return_receipt import ReturnCounter, ReturnReceipt
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.payments.overcharge import Overcharge
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.receipts import (
    INVOICE_EMAIL_SENT_FLAG,
    send_invoice_email,
)
from pay_way.enum.settlement import PaySettlement
from promotion.factories import PromotionFactory
from promotion.models import PromotionRedemption
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.models import AcsShipment
from shipping_boxnow.factories import (
    BoxNowLockerFactory,
    BoxNowShipmentFactory,
)
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.integration.order.test_cash_after_close import (
    GIFT,
    TOTAL,
    _collected,
    _order,
    _refund,
)
from tests.integration.order.test_return_receipt import LOCKER
from tests.integration.shipping.test_replaced_parcel import AMOUNT, Parcel
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import eur, registered_receipt_of
from tests.utils.orders import carrier_terminal_pay_way, pay_way_for
from tests.utils.receipt_movement import (
    cod_order,
    issue_receipt_of,
    paid_order,
)
from tests.utils.store_settings import set_store_setting_int
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_weasyprint")]

ZERO = Decimal(0)


def _now(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


def _shipped(order: Order, *, receipt: bool = True) -> Invoice | None:
    """*order* left the store, with its receipt registered."""
    if receipt:
        invoice = registered_receipt_of(order)
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.SHIPPED, shipped_at=timezone.now()
    )
    order.refresh_from_db()
    order._original_status = order.status
    return invoice if receipt else None


def _closes(order: Order) -> None:
    OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)


def _gives_the_card_back(order: Order, amount: Decimal = GIFT) -> None:
    _refund(order, "", str(amount))


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake:
        yield fake


@pytest.fixture
def closed(aade):
    """Returned, credited whole, and then its courier's cash arrived."""
    order = _order()
    _shipped(order)
    _closes(order)
    _collected(order)
    return order


def _receipts(order: Order) -> list[tuple[Decimal, bool, str]]:
    return [
        (row.total.amount, row.superseded_at is None, row.mydata_status)
        for row in Invoice.objects.filter(order=order).order_by("pk")
    ]


def _credits(order: Order) -> list[tuple[str, Decimal]]:
    return [
        (row.reason, row.total.amount)
        for row in RetailCredit.objects.filter(order=order).order_by("pk")
    ]


def _return_receipt(order: Order, **registration) -> ReturnReceipt:
    return ReturnReceipt.objects.create(
        order=order,
        invoice=order.invoice,
        return_number=ReturnCounter.allocate(2026),
        issue_date=timezone.localdate(),
        **registration,
    )


def _notes(order: Order) -> str:
    return "\n".join(
        str(row.new_value["note"])
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    )


CONFIRMED = MyDataStatus.CONFIRMED
SETTLED = (CreditReason.SETTLEMENT, TOTAL)


class TestTheDocuments:
    def test_d1_v1_a_new_receipt_beside_the_credited_one(self, aade, closed):
        first = closed.invoice

        customer_kept_the_goods(closed)

        assert _receipts(closed) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL, True, CONFIRMED),
        ]
        assert _credits(closed) == [SETTLED]
        new = _now(closed).invoice
        assert new is not None
        assert new != first
        assert new.movement == {}
        assert new.issue_date == timezone.localdate()
        assert new.is_deliverable()
        # The new one is emailed as well, once.
        assert _now(closed).metadata[INVOICE_EMAIL_SENT_FLAG]
        assert new.invoice_number in _notes(closed)
        # Nothing more is owed: asked again, no document follows.
        create_pending_credits(closed.pk)
        assert _credits(closed) == [SETTLED]

    def test_d1_the_new_receipt_is_emailed_again(
        self, aade, closed, mailoutbox
    ):
        def receipts_sent() -> int:
            return sum(
                name.startswith("INV-")
                for mail in mailoutbox
                for name, *_rest in mail.attachments
            )

        Order.objects.filter(pk=closed.pk).update(email="customer@example.com")
        send_invoice_email(closed.pk)
        before = receipts_sent()
        assert before == 1

        customer_kept_the_goods(closed)

        assert receipts_sent() == 2
        send_invoice_email(closed.pk)
        assert receipts_sent() == 2

    def test_the_note_names_the_credit_whose_vat_period_may_be_another(
        self, closed
    ):
        credit = RetailCredit.objects.get(order=closed)

        with patch(
            "order.lifecycle.kept_goods.store_language", return_value="en"
        ):
            customer_kept_the_goods(closed)

        assert credit.credit_number in _notes(closed)
        assert credit.invoice.invoice_number in _notes(closed)
        # Both halves: one alone declares the sale twice, or not at all.
        assert (
            "the VAT is still due once: amend the return of the credit's "
            "period so that it does not take the credit off. Leave the VAT of "
            "the new receipt out of the return of its own period."
        ) in _notes(closed)

    def test_d2_v6_what_was_credited_before_the_close_stays_so(self, aade):
        order = _order(gift=GIFT)
        _shipped(order)
        _gives_the_card_back(order, Decimal(20))
        _closes(order)
        _collected(order)
        assert _credits(order) == [
            (CreditReason.REFUND, Decimal(20)),
            (CreditReason.SETTLEMENT, TOTAL - 20),
        ]

        customer_kept_the_goods(order)

        assert _receipts(order) == [
            (TOTAL, False, CONFIRMED),
            (TOTAL - 20, True, CONFIRMED),
        ]
        create_pending_credits(order.pk)
        assert len(_credits(order)) == 2

    @pytest.mark.parametrize("canceled_in_mydata", [True, False])
    def test_d3_a_receipt_no_credit_undid_stands(self, canceled_in_mydata):
        with mydata_enabled(auto_submit=canceled_in_mydata), FakeAade():
            order = _order()
            _shipped(order)
            _closes(order)
            _collected(order)
            RetailCredit.objects.filter(order=order).update(
                mydata_status=MyDataStatus.CANCELED
            )
            credits_before = _credits(order)
            assert bool(credits_before) is canceled_in_mydata

            customer_kept_the_goods(order)
            create_pending_credits(order.pk)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _credits(order) == credits_before

    def test_d3_a_refund_since_the_close_is_credited_on_it(self):
        with mydata_enabled(auto_submit=False), FakeAade():
            order = _order()
            _shipped(order)
            _closes(order)
            _collected(order)
            _refund(order, "TRX-1", "24.00")

            customer_kept_the_goods(order)
            create_pending_credits(order.pk)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _credits(order) == [(CreditReason.REFUND, Decimal(24))]

    def test_d3_a_refund_auto_credited_on_it(self, aade):
        order = _order()
        _shipped(order)
        _closes(order)
        _collected(order)
        RetailCredit.objects.filter(order=order).update(
            mydata_status=MyDataStatus.CANCELED
        )
        _refund(order, "TRX-1", "24.00")

        customer_kept_the_goods(order)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _credits(order)[1:] == [(CreditReason.REFUND, Decimal(24))]

    def test_d4_a_receipt_mydata_has_not_taken_yet_is_sent_and_stands(
        self, aade
    ):
        order = _order()
        invoice = _shipped(order)
        assert invoice is not None
        type(invoice).objects.filter(pk=invoice.pk).update(
            mydata_mark=None, mydata_status=MyDataStatus.REJECTED
        )
        _closes(order)
        _collected(order)
        customer_kept_the_goods(order)
        assert _receipts(order) == [(TOTAL, True, MyDataStatus.REJECTED)]
        sent = len(aade.receipts)

        assert send_invoice_to_mydata(order.pk) is True

        assert len(aade.receipts) == sent + 1
        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]
        assert _now(order).invoice == invoice
        create_pending_credits(order.pk)
        assert _credits(order) == []

    def test_d5_a_receipt_canceled_with_its_order_gets_a_new_one(self, aade):
        order = _order()
        invoice = registered_receipt_of(order)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.PROCESSING, shipped_at=None
        )
        order = _now(order)
        order.status = OrderStatus.CANCELED
        order.save()
        RetailCredit.objects.filter(order=order).delete()
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_status=MyDataStatus.CANCELED,
            movement={"dispatch_date": "2026-12-01"},
        )
        _collected(order)

        customer_kept_the_goods(order)

        assert _receipts(order) == [
            (TOTAL, False, MyDataStatus.CANCELED),
            (TOTAL, True, CONFIRMED),
        ]
        new = _now(order).invoice
        assert new is not None
        assert new.movement == {}
        assert _now(order).shipped_at == _now(order).sale_restored_at

    def test_d6_an_order_without_one_gets_its_receipt(self, aade):
        order = _order()
        _shipped(order, receipt=False)
        Invoice.objects.filter(order=order).delete()
        _closes(order)
        _collected(order)

        customer_kept_the_goods(order)

        assert _receipts(order) == [(TOTAL, True, CONFIRMED)]

    @pytest.mark.parametrize("why", ["outside", "invoice"])
    def test_d7_the_store_issues_its_own(self, why):
        order = _order()
        if why == "invoice":
            Order.objects.filter(pk=order.pk).update(
                document_type=OrderDocumentTypeEnum.INVOICE
            )
            order.refresh_from_db()
        _shipped(order, receipt=False)
        _closes(order)
        _collected(order)
        assert (
            kept_goods.describe(_now(order)).document
            is kept_goods.Document.BY_THE_STORE
        )

        customer_kept_the_goods(order)

        assert _receipts(order) == []
        assert _now(order).status == OrderStatus.COMPLETED


class TestWhatTheNewReceiptIsFor:
    def test_v2_less_the_cash_given_back(self, aade, closed):
        _refund(closed, "TRX-1", "24.00")

        customer_kept_the_goods(closed)

        assert _receipts(closed)[1] == (Decimal(100), True, CONFIRMED)
        assert _now(closed).payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert _now(closed).status == OrderStatus.COMPLETED
        create_pending_credits(closed.pk)
        assert _credits(closed) == [SETTLED]

    @pytest.mark.parametrize("given_back", [False, True])
    def test_v3_v4_a_gift_card_part(self, aade, given_back):
        order = _order(gift=GIFT)
        _shipped(order)
        _closes(order)
        if given_back:
            _gives_the_card_back(order)
        _collected(order)
        sale = kept_goods.describe(_now(order))
        assert sale.held.amount == TOTAL - GIFT
        assert sale.gift_card_returned.amount == (GIFT if given_back else ZERO)

        customer_kept_the_goods(order)

        assert _receipts(order)[1] == (
            TOTAL - GIFT if given_back else TOTAL,
            True,
            CONFIRMED,
        )

    @pytest.mark.parametrize("returned", [GIFT, Decimal(20)])
    def test_mydata_cash_after_return(self, aade, returned):
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", 5)
        order = _order(gift=GIFT)
        _shipped(order)
        if returned < GIFT:
            _gives_the_card_back(order, returned)
        _closes(order)
        if returned == GIFT:
            _gives_the_card_back(order)
        _collected(order)
        customer_kept_the_goods(order)

        [first, second] = aade.receipts
        assert first.payments == [(5, GIFT), (3, TOTAL - GIFT)]
        assert second.payments == (
            ([] if returned == GIFT else [(5, GIFT - returned)])
            + [(3, TOTAL - GIFT)]
        )

    def test_mydata_cash_beside_an_online_payment(self, aade, closed):
        LedgerEntries.record_charge(
            closed, amount=eur("20.00"), provider="viva_wallet", reference="v"
        )

        customer_kept_the_goods(closed)

        assert [receipt.payments for receipt in aade.receipts] == [
            [(3, TOTAL)],
            [(3, TOTAL)],
        ]

    @pytest.mark.parametrize(
        ("settlement", "first"),
        [(PaySettlement.ONLINE, 7), (PaySettlement.OFFLINE_TRANSFER, 6)],
    )
    def test_mydata_cash_for_an_order_to_be_paid_another_way(
        self, aade, settlement, first
    ):
        order = _order()
        Order.objects.filter(pk=order.pk).update(
            pay_way=pay_way_for(settlement), placed_settlement=settlement
        )
        order.refresh_from_db()
        _shipped(order)
        _closes(order)
        _collected(order)

        customer_kept_the_goods(order)

        assert [receipt.payments for receipt in aade.receipts] == [
            [(first, TOTAL)],
            [(3, TOTAL)],
        ]

    @pytest.mark.parametrize(
        ("event", "after_issue"),
        [("receipt", 0), ("close", 0), ("close", 12), ("close", 30)],
    )
    def test_mydata_goodwill_before_shipping(self, aade, event, after_issue):
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", 5)
        order = _order(gift=GIFT)
        _gives_the_card_back(order, Decimal(10))
        _shipped(order)
        rows = [(5, Decimal(30)), (3, TOTAL - GIFT)]
        if event == "receipt":
            [receipt] = aade.receipts
            assert receipt.payments == rows
            return
        if after_issue:
            _gives_the_card_back(order, Decimal(after_issue))
            left = Decimal(30 - after_issue)
            rows = [(5, left)] * bool(left) + [(3, TOTAL - GIFT)]
        _closes(order)
        assert aade.credits[-1].payments == rows

    def test_v4_from_a_cancel_which_gives_the_card_back_by_itself(self, aade):
        order = _order(gift=GIFT)
        order.status = OrderStatus.CANCELED
        order.save()
        GiftCardService.credit_refund(order)
        _collected(order)

        customer_kept_the_goods(order)

        assert _receipts(order) == [(TOTAL - GIFT, True, CONFIRMED)]
        # Named as the refund it was, once.
        [attempt] = RefundAttempt.objects.filter(order=order)
        assert (attempt.kind, attempt.status, attempt.amount.amount) == (
            RefundAttemptKind.STORED_VALUE,
            RefundAttemptStatus.SETTLED,
            GIFT,
        )

    def test_t4_a_refund_after_it_is_credited_on_the_new_one(self, closed):
        customer_kept_the_goods(closed)

        _refund(closed, "TRX-1", "24.00")
        _refund(closed, "TRX-2")

        new = _now(closed).invoice
        assert [
            (credit.invoice, credit.reason, credit.total.amount)
            for credit in RetailCredit.objects.filter(order=closed).order_by(
                "pk"
            )
        ][1:] == [
            (new, CreditReason.REFUND, Decimal(24)),
            (new, CreditReason.REFUND, Decimal(100)),
        ]

    def test_t4_a_second_settlement_is_the_new_receipts(self, aade):
        """Paid back in full, with a part no refund can credit: the close was
        settled on the first receipt, this is settled on the one in force."""
        order = _order()
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=eur("5.00"), amount_due=eur("119.00")
        )
        order.refresh_from_db()
        _shipped(order)
        _closes(order)
        _collected(order)
        customer_kept_the_goods(order)

        _refund(order, "TRX-1")

        assert _now(order).payment_status == PaymentStatus.REFUNDED
        new = _now(order).invoice
        assert [
            (credit.invoice == new, credit.reason, credit.total.amount)
            for credit in RetailCredit.objects.filter(order=order).order_by(
                "pk"
            )
        ] == [
            (False, CreditReason.SETTLEMENT, TOTAL),
            (True, CreditReason.REFUND, Decimal(119)),
            (True, CreditReason.SETTLEMENT, Decimal(5)),
        ]


class TestTheOrder:
    @pytest.mark.parametrize(
        "was", [OrderStatus.RETURNED, OrderStatus.CANCELED]
    )
    def test_it_is_delivered_paid_and_off_the_list(self, aade, mailoutbox, was):
        order = _order()
        order.status = was
        order.save()
        _collected(order)
        assert _now(order) in Order.objects.refund_owed()
        mailoutbox.clear()

        customer_kept_the_goods(order)

        now = _now(order)
        assert (now.status, now.payment_status, now.payment_method) == (
            OrderStatus.COMPLETED,
            PaymentStatus.COMPLETED,
            "acs_cod",
        )
        assert now.closed_unpaid_at is not None
        assert now.overcharged_at is None
        assert now not in Order.objects.refund_owed()
        assert now not in Order.objects.overcharged()
        assert OrderHistory.objects.deliveries().filter(order=now).exists()
        # The receipt alone.
        invoice = now.invoice
        assert invoice is not None
        assert [
            mail.subject for mail in mailoutbox if order.email in mail.to
        ] == [
            mail.subject
            for mail in mailoutbox
            if invoice.invoice_number in mail.subject or mail.attachments
        ]

    @pytest.mark.parametrize("loaded", ["since", "before the step"])
    def test_paid_again_by_another_parcel_it_is_overcharged(
        self, closed, loaded
    ):
        """As stored, whenever the caller read its order: a second payment of a
        sale, and no more the money of an order that is for nothing."""
        order = _now(closed)
        customer_kept_the_goods(closed)
        if loaded == "since":
            order = _now(closed)

        with patch.object(Overcharge, "_alert_overcharge") as alert:
            assert (
                OfflineSettlementService.settle_cod_payment(
                    order, amount=eur("124.00"), provider="x_cod", reference="B"
                )
                is CashSettlement.SECOND
            )

        assert alert.call_count == 1
        assert _now(closed) in Order.objects.overcharged()
        assert _now(closed) not in Order.objects.refund_owed()

    def test_units_put_back_are_taken_off_again(self, aade):
        order = _order()
        item = order.items.get()
        product = item.product
        type(product).objects.filter(pk=product.pk).update(stock=5)
        StockManager.decrement_stock(product.pk, 1, order.pk)
        _shipped(order)
        _closes(order)
        _collected(order)
        item.refund(1, performed_by=None)
        product.refresh_from_db()
        assert product.stock == 5

        customer_kept_the_goods(order, came_back={item.pk: 0})

        product.refresh_from_db()
        item.refresh_from_db()
        assert product.stock == 4
        assert (item.refunded_quantity, item.is_refunded) == (0, False)
        assert StockManager.units_held_by([order.pk]) == {product.pk: 1}


@pytest.mark.assert_english
class TestWhenItIsRefused:
    @staticmethod
    def _refused(order: Order, why: str) -> None:
        before = (_now(order).status, _receipts(order), _notes(order))
        with pytest.raises(KeptGoodsRefused, match=why):
            customer_kept_the_goods(order)
        assert (_now(order).status, _receipts(order), _notes(order)) == before

    def test_r1_no_cash(self, aade):
        order = _order()
        _shipped(order)
        _closes(order)
        assert not kept_goods.is_offered(_now(order))
        self._refused(order, "holds no cash")

    def test_r1_money_that_no_courier_collected(self, aade):
        """A late online payment says nothing of the goods."""
        order = _order()
        order.status = OrderStatus.CANCELED
        order.save()
        LedgerEntries.record_charge(
            order,
            amount=order.amount_due,
            provider="viva_wallet",
            reference="viva_late",
        )
        assert _now(order) in Order.objects.refund_owed()
        self._refused(order, "holds no cash")

    def test_r1_only_the_couriers_cash_counts(self, closed, aade):
        """It was paid online as well. Once the courier's cash has gone back,
        what is left says nothing of the goods."""
        LedgerEntries.record_charge(
            closed,
            amount=closed.amount_due,
            provider="viva_wallet",
            reference="viva_late",
        )
        assert kept_goods.describe(_now(closed)).held.amount == TOTAL

        _refund(closed, "TRX-1", str(TOTAL))

        assert closed.payment_transactions.get(
            kind="REFUND"
        ).charge.provider == ("acs_cod")
        assert _now(closed) in Order.objects.refund_owed()
        assert not kept_goods.is_offered(_now(closed))
        self._refused(closed, "holds no cash")

    def test_r1_all_of_it_paid_back(self, closed):
        _refund(closed, "TRX-1")
        assert not kept_goods.is_offered(_now(closed))
        self._refused(closed, "holds no cash")

    def test_r2_a_refund_without_a_result(self, closed):
        RefundAttempt.objects.create(
            order=closed,
            amount=eur("24.00"),
            charge=closed.payment_transactions.get(),
        )
        self._refused(closed, "no result yet")

    def test_r3_a_return_receipt(self, closed):
        returned = _return_receipt(
            closed, mydata_mark=1, mydata_status=MyDataStatus.CONFIRMED
        )
        self._refused(closed, "return receipt was issued")

        returned.mydata_status = MyDataStatus.CANCELED
        returned.save()
        customer_kept_the_goods(closed)

    def test_r4_a_receipt_that_waits_to_be_canceled(self, closed):
        Invoice.objects.filter(order=closed).update(
            cancel_requested_at=timezone.now()
        )
        self._refused(closed, "waits to be canceled")

    def test_r5_twice(self, closed):
        customer_kept_the_goods(closed)
        self._refused(closed, "put back already")

    def test_its_parcel_owes_no_return_receipt(self, closed, settings):
        settings.MYDATA_RETURN_RECEIPTS_FROM = timezone.localdate()
        Invoice.objects.filter(order=closed).update(movement={"a": 1})

        customer_kept_the_goods(closed)
        order_marked_returned(_now(closed))

        assert not orders_owing_return_receipt().exists()
        assert not ReturnReceipt.objects.exists()


def _cash_parcel(code: str, capture) -> Order:
    """A cash on delivery order of a courier, its receipt registered with the
    movement when the voucher was made, on its way."""
    if code == "acs":
        order = cod_order()
        AcsShipment.objects.filter(order=order).update(
            cod_amount=AMOUNT, charge_type=AcsChargeType.COD
        )
    else:
        order = paid_order("boxnow")
        BoxNowLockerFactory(
            external_id=LOCKER,
            address_line_1="ΛΕΩΦΟΡΟΣ ΚΗΦΙΣΙΑΣ 155",
            address_line_2="ΑΘΗΝΑ",
            postal_code="14661",
        )
        shipment = BoxNowShipmentFactory(
            order=order,
            with_parcel=True,
            locker_external_id=LOCKER,
            payment_mode="cod",
            amount_to_be_collected=AMOUNT,
        )
        order.items.update(quantity=1)
        Order.objects.filter(pk=order.pk).update(
            pay_way=carrier_terminal_pay_way(),
            payment_status=PaymentStatus.PENDING,
            tracking_number=shipment.parcel_id,
            shipping_carrier="boxnow",
        )
    invoice = issue_receipt_of(_now(order), capture)
    assert (invoice.total, bool(invoice.movement)) == (AMOUNT, True)
    with capture(execute=True):
        OrderLifecycleService.update_order_status(
            _now(order), OrderStatus.SHIPPED
        )
    return _now(order)


@pytest.mark.usefixtures("returns_in_force")
@pytest.mark.parametrize("code", ["acs", "boxnow"])
def test_the_whole_way_with_each_courier(
    aade, monkeypatch, django_capture_on_commit_callbacks, code
):
    """The second parcel is refused, staff press "Returned", and the courier
    of the first one pays its cash out: receipt, credit, new receipt, and a
    refund credited on the new one."""
    order = _cash_parcel(code, django_capture_on_commit_callbacks)
    first = order.invoice
    Order.objects.filter(pk=order.pk).update(
        tracking_number="EL-B", shipping_carrier="ELTA"
    )
    parcel = Parcel(code, order, monkeypatch)
    _closes(_now(order))
    parcel.pays_out()
    assert _credits(order) == [(CreditReason.SETTLEMENT, AMOUNT.amount)]

    customer_kept_the_goods(order)

    new = _now(order).invoice
    assert first is not None
    assert new is not None
    assert _receipts(order) == [
        (AMOUNT.amount, False, CONFIRMED),
        (AMOUNT.amount, True, CONFIRMED),
    ]
    first.refresh_from_db()
    assert first.movement and new.movement == {}
    assert _now(order).status == OrderStatus.COMPLETED
    assert not ReturnReceipt.objects.exists()
    _refund(order, "TRX-1", "5.00")
    assert RetailCredit.objects.latest("pk").invoice == new


def test_v5_points_given_back_were_part_of_the_price(aade):
    """The receipt is for the cash, and the payment reads as one of which a
    part went back: the order completes, and earns no points."""
    order = _order(user=UserAccountFactory())
    order.items.update(discount_allocation=eur("10.00"))
    Order.objects.filter(pk=order.pk).update(
        loyalty_discount=eur("10.00"), amount_due=eur("114.00")
    )
    order = _now(order)
    PointsTransactionFactory(
        user=order.user,
        points=-100,
        transaction_type=TransactionType.REDEEM,
        reference_order=order,
    )
    order.status = OrderStatus.CANCELED
    order.save()
    LoyaltyService.reverse_order_points(order.pk)
    _collected(order)
    assert kept_goods.describe(_now(order)).points_returned == 100

    customer_kept_the_goods(order)

    now = _now(order)
    assert _receipts(order) == [(Decimal(114), True, CONFIRMED)]
    assert (now.status, now.payment_status) == (
        OrderStatus.COMPLETED,
        PaymentStatus.PARTIALLY_REFUNDED,
    )
    assert LoyaltyService.award_order_points(order.pk) == 0


def test_a_coupon_used_up_again_leaves_the_offers(aade):
    """The cancel had given its last use back."""
    order = _order()
    promotion = PromotionFactory(usage_limit_total=1, is_active=True)
    PromotionRedemption.objects.create(
        promotion=promotion, order=order, amount=eur("1.00")
    )
    order.status = OrderStatus.CANCELED
    order.save()
    _collected(order)
    with patch("promotion.signals.queue_limit_refresh") as refresh:
        customer_kept_the_goods(order)

    refresh.assert_called_once_with(promotion.pk)


def test_a_canceled_orders_points_are_earned(aade):
    """The cancel gave the spent points back; the sale earns like any."""
    order = _order()
    order.status = OrderStatus.CANCELED
    order.save()
    _collected(order)
    with patch("loyalty.signals.loyalty_tasks.process_order_points") as process:
        customer_kept_the_goods(order)

    assert _now(order).status == OrderStatus.COMPLETED
    assert process.mock_calls


@pytest.mark.assert_english
class TestTheButton:
    @pytest.fixture
    def staff(self):
        staff = Client()
        staff.force_login(
            UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
        )
        return staff

    @staticmethod
    def _url(order: Order) -> str:
        return reverse("admin:order_order_put_sale_back", args=[order.pk])

    def _open(self, staff, order):
        page = staff.get(self._url(order))
        form = page.context["form"]
        said = " ".join(unescape(page.content.decode()).split())
        return said, {
            "shown": form["shown"].value(),
            "_form_submitted": "on",
        }

    def test_it_says_what_it_does_and_does_it(self, aade, staff):
        order = _order(gift=GIFT)
        _shipped(order)
        _closes(order)
        _gives_the_card_back(order)
        _collected(order)

        said, answer = self._open(staff, order)
        assert "You hold €84.00 that the courier collected" in said
        assert "€40.00 went back onto the customer's gift card" in said
        assert "The sale gets a new one, which the customer is emailed" in said

        staff.post(self._url(order), answer)
        assert _now(order).sale_restored_at is not None

    def test_not_on_what_the_page_did_not_show(self, closed, staff):
        _said, answer = self._open(staff, closed)
        _refund(closed, "TRX-1", "24.00")

        answered = staff.post(self._url(closed), answer)

        [message] = get_messages(answered.wsgi_request)
        assert "is not as it was when you opened the window" in str(message)
        assert _now(closed).sale_restored_at is None

    def test_it_is_not_there_for_another_order(self, aade, staff):
        order = _order()

        page = staff.get(
            reverse("admin:order_order_change", args=[order.pk])
        ).content.decode()

        assert self._url(order) not in page
        assert staff.get(self._url(order)).status_code == 403

    def test_it_is_on_the_page_of_one_that_takes_it(self, closed, staff):
        page = staff.get(
            reverse("admin:order_order_change", args=[closed.pk])
        ).content.decode()

        assert self._url(closed) in page
