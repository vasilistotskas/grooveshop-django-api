"""Settlement sources on myDATA receipts and credits."""

from decimal import Decimal

import pytest
from django.utils import translation
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from order.accounting.mydata.builder import _credit_payment_rows, _payment_rows
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.payment_transaction import (
    PaymentTransactionFactory,
    RefundTransactionFactory,
)
from order.models.invoice import Invoice
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason, RetailCredit
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import OfflineSettlementService
from pay_way.enum.settlement import PaySettlement
from tests.utils.orders import checkout_order, pay_by_card, switch_pay_way
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)

pytestmark = pytest.mark.django_db


CHARGE = PaymentTransactionKind.CHARGE
COD = PaymentTransactionKind.COD_COLLECTION
TRANSFER = PaymentTransactionKind.OFFLINE_COLLECTION

#: Where a charge and the pay way give different types.
OFFLINE = pytest.mark.parametrize(
    ("settlement", "expected"),
    [(PaySettlement.COURIER_CASH, 3), (PaySettlement.OFFLINE_TRANSFER, 6)],
)


def _receipt(order):
    return Invoice(order=order, total=order.grand_total)


def _given_back(charge, amount):
    LedgerEntries.record_refund(
        charge.order, charge=charge, amount=amount, reference="refund"
    )


def _pay_way_deleted(order):
    order.pay_way.delete()
    order.refresh_from_db()
    assert order.pay_way is None


class TestPaymentRows:
    @pytest.mark.parametrize("settlement", list(PaySettlement))
    def test_the_charge_that_paid_wins_over_the_current_pay_way(
        self, settlement
    ):
        order = checkout_order(PaySettlement.ONLINE)
        pay_by_card(order)
        if settlement != PaySettlement.ONLINE:
            switch_pay_way(order, settlement)

        assert _payment_rows(_receipt(order)) == [(7, order.grand_total.amount)]

    @OFFLINE
    def test_a_charge_given_back_in_part_still_paid(self, settlement, expected):
        order = checkout_order(PaySettlement.ONLINE)
        _given_back(pay_by_card(order), Money(1, "EUR"))
        switch_pay_way(order, settlement)
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED

        assert _payment_rows(_receipt(order)) == [(7, order.grand_total.amount)]

    @OFFLINE
    def test_a_charge_given_back_whole_did_not_pay(self, settlement, expected):
        order = checkout_order(PaySettlement.ONLINE)
        charge = pay_by_card(order)
        _given_back(charge, charge.amount)
        switch_pay_way(order, settlement)
        assert order.payment_status == PaymentStatus.REFUNDED

        assert _payment_rows(_receipt(order)) == [
            (expected, order.grand_total.amount)
        ]

    @OFFLINE
    def test_a_charge_of_another_amount_did_not_pay(self, settlement, expected):
        order = checkout_order(PaySettlement.ONLINE)
        PaymentTransactionFactory(order=order, amount=Money(1, "EUR"))
        switch_pay_way(order, settlement)
        assert order.payment_status == PaymentStatus.PENDING

        assert _payment_rows(_receipt(order)) == [
            (expected, order.grand_total.amount)
        ]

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

    @OFFLINE
    def test_a_charge_beside_the_collection_that_paid(
        self, settlement, expected
    ):
        order = checkout_order(settlement)
        kind = COD if settlement == PaySettlement.COURIER_CASH else TRANSFER
        PaymentTransactionFactory(
            order=order, kind=kind, amount=order.amount_due
        )
        LedgerEntries.mark_paid(order, payment_method="collected")
        PaymentTransactionFactory(order=order, amount=Money(1, "EUR"))
        assert order.payment_status == PaymentStatus.COMPLETED

        assert _payment_rows(_receipt(order)) == [
            (expected, order.grand_total.amount)
        ]

    def test_carrier_collection_then_a_switch_to_transfer(self):
        order = checkout_order(PaySettlement.CARRIER_TERMINAL)
        total = order.grand_total.amount
        assert _payment_rows(_receipt(order)) == [(7, total)]
        switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)
        assert _payment_rows(_receipt(order)) == [(6, total)]

    @pytest.mark.parametrize(
        ("placed", "received", "expected"),
        [
            # The ledger says it, whatever ``online`` stands for.
            (PaySettlement.ONLINE, CHARGE, 7),
            (PaySettlement.ONLINE, COD, 3),
            (PaySettlement.ONLINE, TRANSFER, 6),
            # The order knows more of a collection than its kind does.
            (PaySettlement.CARRIER_TERMINAL, COD, 7),
            # No payment yet: as the order was placed.
            (PaySettlement.COURIER_CASH, None, 3),
            (PaySettlement.CARRIER_TERMINAL, None, 7),
            (PaySettlement.OFFLINE_TRANSFER, None, 6),
            (PaySettlement.COURIER_CASH, CHARGE, 7),
        ],
    )
    def test_a_deleted_pay_way(self, placed, received, expected):
        order = checkout_order(placed)
        _pay_way_deleted(order)
        if received:
            PaymentTransactionFactory(
                order=order, kind=received, amount=order.amount_due
            )

        assert _payment_rows(_receipt(order)) == [
            (expected, order.grand_total.amount)
        ]

    def test_a_deleted_pay_way_with_a_charge_beside_a_collection(self):
        order = checkout_order(PaySettlement.ONLINE)
        _pay_way_deleted(order)
        for kind in (CHARGE, TRANSFER):
            PaymentTransactionFactory(order=order, kind=kind)

        assert _payment_rows(_receipt(order)) == [(6, order.grand_total.amount)]

    @pytest.mark.parametrize(
        ("language", "said"),
        [
            ("en", "Nothing on this order says how it was paid."),
            ("el", "Τίποτα στην παραγγελία δεν δείχνει πώς πληρώθηκε."),
        ],
    )
    @pytest.mark.parametrize("deleted", [True, False])
    def test_an_order_that_says_nothing_is_refused_in_the_stores_language(
        self, settings, language, said, deleted
    ):
        settings.LANGUAGE_CODE = language
        order = checkout_order(PaySettlement.ONLINE)
        if deleted:
            _pay_way_deleted(order)
        else:
            order.pay_way.settlement = "unknown"

        with (
            translation.override("el" if language == "en" else "en"),
            pytest.raises(ValueError, match=said),
        ):
            _payment_rows(_receipt(order))

    @pytest.mark.parametrize(
        ("settlement", "kind", "expected"),
        [
            (PaySettlement.OFFLINE_TRANSFER, TRANSFER, 6),
            (PaySettlement.COURIER_CASH, COD, 3),
            (PaySettlement.CARRIER_TERMINAL, COD, 7),
            (PaySettlement.COURIER_CASH, CHARGE, 7),
            # The pay way was deleted.
            (None, TRANSFER, 6),
            (None, COD, 3),
            (None, CHARGE, 7),
        ],
    )
    def test_a_credit_follows_the_payment_that_was_given_back(
        self, settlement, kind, expected
    ):
        order = checkout_order(settlement or PaySettlement.ONLINE)
        if settlement is None:
            _pay_way_deleted(order)
        # The one that was not given back.
        PaymentTransactionFactory(
            order=order, kind=COD if kind == CHARGE else CHARGE
        )
        payment = PaymentTransactionFactory(order=order, kind=kind)
        credit = RetailCredit(
            order=order,
            total=Money(2, "EUR"),
            reason=CreditReason.REFUND,
            refund=RefundTransactionFactory(order=order, charge=payment),
        )
        assert _credit_payment_rows(credit) == [(expected, Decimal(2))]

    def test_a_credit_for_a_chargeback_is_of_the_card(self):
        order = checkout_order(PaySettlement.COURIER_CASH)
        credit = RetailCredit(
            order=order,
            total=Money(2, "EUR"),
            reason=CreditReason.CHARGEBACK,
            chargeback=RefundTransactionFactory(
                order=order, kind=PaymentTransactionKind.CHARGEBACK
            ),
        )
        assert _credit_payment_rows(credit) == [(7, Decimal(2))]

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
