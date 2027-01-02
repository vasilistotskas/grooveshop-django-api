"""Settlement sources on myDATA receipts and credits."""

from decimal import Decimal

import pytest
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from order.accounting.mydata.builder import _credit_payment_rows, _payment_rows
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.factories.payment_transaction import PaymentTransactionFactory
from order.models.invoice import Invoice
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason, RetailCredit
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.viva_provider import VivaWalletPaymentProvider
from pay_way.enum.settlement import PaySettlement
from tests.utils.orders import checkout_order, switch_pay_way
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)

pytestmark = pytest.mark.django_db


def _receipt(order):
    return Invoice(order=order, total=order.grand_total)


class TestPaymentRows:
    @pytest.mark.parametrize("settlement", list(PaySettlement))
    def test_provider_charge_wins_over_the_current_pay_way(self, settlement):
        order = checkout_order(PaySettlement.ONLINE)
        PaymentTransactionFactory(
            order=order,
            amount=order.amount_due,
            provider=VivaWalletPaymentProvider.code,
        )
        if settlement != PaySettlement.ONLINE:
            switch_pay_way(order, settlement)

        assert _payment_rows(_receipt(order)) == [(7, order.grand_total.amount)]

    @pytest.mark.parametrize(
        ("settlement", "kind", "expected"),
        [
            (
                PaySettlement.COURIER_CASH,
                PaymentTransactionKind.COD_COLLECTION,
                3,
            ),
            (
                PaySettlement.OFFLINE_TRANSFER,
                PaymentTransactionKind.OFFLINE_COLLECTION,
                6,
            ),
        ],
    )
    def test_staff_confirmation_is_no_provider_charge(
        self, settlement, kind, expected
    ):
        order = checkout_order(settlement)
        courier = ""
        if settlement == PaySettlement.COURIER_CASH:
            order.status = OrderStatus.DELIVERED
            order.save(update_fields=["status"])
            courier = "Local courier"
        OfflineSettlementService.confirm_offline_payment(
            order,
            amount=order.amount_due,
            reference="deposit",
            courier=courier,
            confirmed_by="Staff",
        )
        order.refresh_from_db()
        assert order.payment_transactions.get().kind == kind

        assert _payment_rows(_receipt(order)) == [
            (expected, order.grand_total.amount)
        ]

    def test_carrier_collection_then_a_switch_to_transfer(self):
        order = checkout_order(PaySettlement.CARRIER_TERMINAL)
        total = order.grand_total.amount
        assert _payment_rows(_receipt(order)) == [(7, total)]
        switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)
        assert _payment_rows(_receipt(order)) == [(6, total)]

    def test_deleted_pay_way_uses_the_placed_settlement(self):
        order = checkout_order(PaySettlement.OFFLINE_TRANSFER)
        order.pay_way.delete()
        order.refresh_from_db()
        assert order.pay_way is None
        assert _payment_rows(_receipt(order)) == [(6, order.grand_total.amount)]

    def test_transfer_receipt_and_credit(self):
        order = checkout_order(PaySettlement.OFFLINE_TRANSFER)
        receipt = _receipt(order)
        credit = RetailCredit(
            order=order, total=Money(2, "EUR"), reason=CreditReason.REFUND
        )
        assert _credit_payment_rows(credit) == [(6, Decimal(2))]
        assert _payment_rows(receipt) == [(6, receipt.total.amount)]

    def test_unknown_settlement_refuses_the_document(self):
        order = checkout_order(PaySettlement.COURIER_CASH)
        order.pay_way.settlement = "unknown"
        with pytest.raises(ValueError, match="unknown"):
            _payment_rows(_receipt(order))

    def _gift_order(self, value):
        switch_store_settings(GIFT_CARDS_ENABLED=True)
        card = GiftCardFactory(initial_value=Money(value, "EUR"))
        return checkout_order(
            PaySettlement.OFFLINE_TRANSFER, gift_card_codes=[card.code]
        )

    def _settlement_credit(self, order):
        return RetailCredit(
            order=order,
            invoice=_receipt(order),
            total=order.grand_total,
            reason=CreditReason.SETTLEMENT,
        )

    def test_full_gift_card_settlement_single_gc_row(self):
        order = self._gift_order(50)
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", 5)
        rows = [(5, order.grand_total.amount)]
        assert _payment_rows(_receipt(order)) == rows
        assert _credit_payment_rows(self._settlement_credit(order)) == rows

    @pytest.mark.parametrize(("setting", "expected"), [(5, 5), (99, 3)])
    def test_split_payment_two_rows_summing_to_total(self, setting, expected):
        order = self._gift_order(2)
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", setting)
        rows = _payment_rows(_receipt(order))
        assert rows == [(expected, Decimal(2)), (6, order.amount_due.amount)]
        assert sum(amount for _, amount in rows) == order.grand_total.amount
        assert _credit_payment_rows(self._settlement_credit(order)) == rows

    def test_credit_for_a_gift_card_refund_uses_its_own_type(self):
        order = self._gift_order(2)
        set_store_setting_int("MYDATA_GIFT_CARD_PAYMENT_TYPE", 5)
        invoice = _receipt(order)
        invoice.invoice_number = "INV-2027-000001"
        invoice.save()
        returned = Money(1, "EUR")
        attempt = RefundAttempt.objects.create(
            order=order,
            kind=RefundAttemptKind.STORED_VALUE,
            amount=returned,
            status=RefundAttemptStatus.SETTLED,
        )
        credit = RetailCredit.objects.create(
            order=order,
            invoice=invoice,
            credit_number="CRD-2027-000001",
            total=returned,
            refund_attempt=attempt,
            reason=CreditReason.REFUND,
        )
        assert _credit_payment_rows(credit) == [(5, Decimal(1))]

        settlement = RetailCredit(
            order=order,
            invoice=invoice,
            total=invoice.total - returned,
            reason=CreditReason.SETTLEMENT,
        )
        assert _credit_payment_rows(settlement) == [
            (5, Decimal(1)),
            (6, order.amount_due.amount),
        ]
