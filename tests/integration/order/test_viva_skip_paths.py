"""A Viva 1796 that is NOT acted on must say so, and a charged order must
never be auto-cancelled.

Three separate holes, one theme: the webhook told Viva "processed" for
work it had refused to do.

- Every skip path returned ``None``, so the caller stamped the
  ``VivaWebhookEvent`` row ``processed``. The audit table claimed work
  that never happened, and the row permanently dedups the transaction.
- The amount guard refuses to mark an order paid when Viva's verified
  amount does not match the total — the usual cause being a shopper who
  pays on a stale checkout tab after the total moved. The money has still
  left the customer, and nothing recorded that.
- ``auto_cancel_stuck_pending_orders`` then closed the order a day later
  with ``refund_payment=False`` and emailed the customer that it was
  cancelled.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments.provider import alpha_currency
from order.payments.viva_settlement import (
    OUTCOME_NOT_RECORDED,
    handle_payment_created,
)
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.utils.settlement import locked_cart

pytestmark = pytest.mark.django_db


ORDER_CODE = "1234567890123456"


def _order(total="50.00"):
    order = OrderFactory(num_order_items=0)
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        # The codes this order actually issued. Viva's guidance is to
        # confirm a result with the COMBINATION of OrderCode and
        # TransactionId, so a verified transaction has to name one of
        # these for the order to be touched at all.
        metadata={"viva_order_codes": [ORDER_CODE]},
    )
    order.refresh_from_db()
    return order


def _verified(status, amount, order_code=ORDER_CODE):
    return patch(
        "order.payments.viva_settlement.verify_transaction",
        return_value=(
            status,
            {"amount": amount, "currency": "EUR", "order_code": order_code},
        ),
    )


class TestSkipsAreReportedAsSkips:
    def test_amount_mismatch_reports_a_skip(self):
        order = _order()
        expected = order.calculate_order_total_amount().amount

        with _verified(PaymentStatus.COMPLETED, str(expected - Decimal(2))):
            outcome = handle_payment_created(
                order,
                {"StatusId": "F"},
                "txn-mismatch",
                cart=locked_cart(order),
            )

        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_a_non_completed_transaction_reports_a_skip(self):
        order = _order()

        with _verified(PaymentStatus.FAILED, "50.00"):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "txn-failed", cart=locked_cart(order)
            )

        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED

    def test_a_pending_transaction_is_not_recorded(self):
        order = _order()

        with _verified(PaymentStatus.PENDING, "50.00"):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "txn-pending", cart=locked_cart(order)
            )

        assert outcome == OUTCOME_NOT_RECORDED

    def test_an_unparseable_amount_does_not_escape(self):
        """``Decimal('abc')`` raises decimal.InvalidOperation, which is an
        ArithmeticError, not a ValueError — it must not leave the view as a
        500 that Viva retries on a payload that will never parse. The amount
        is required, so the charge is refused and flagged instead."""
        order = _order()

        with _verified(PaymentStatus.COMPLETED, "not-a-number"):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "txn-garbage", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert AMOUNT_MISMATCH_FLAG in order.metadata
        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED

    @pytest.mark.parametrize("amount", ["0", "-10.00"])
    def test_an_amount_that_is_not_money_paid_in_books_nothing(self, amount):
        """A zero or negative amount is no charge: the ledger holds only
        positive rows, so it is refused and flagged like an unreadable one."""
        order = _order()

        with _verified(PaymentStatus.COMPLETED, amount):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "txn-neg", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert AMOUNT_MISMATCH_FLAG in order.metadata
        assert not order.payment_transactions.exists()
        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED


class TestChargedOrderIsNotAutoCancelled:
    def test_the_mismatch_is_recorded_on_the_order(self):
        order = _order()
        expected = order.calculate_order_total_amount().amount

        with _verified(PaymentStatus.COMPLETED, str(expected - Decimal(2))):
            handle_payment_created(
                order, {"StatusId": "F"}, "txn-1", cart=locked_cart(order)
            )

        order.refresh_from_db()
        flag = order.metadata[AMOUNT_MISMATCH_FLAG]
        assert flag["transaction_id"] == "txn-1"
        assert flag["provider"] == "viva_wallet"
        assert flag["expected_amount"] == str(
            order.calculate_order_total_amount()
        )
        assert flag["verified_amount"] == str(
            Money(expected - Decimal(2), "EUR")
        )

    def test_auto_cancel_leaves_a_charged_order_alone(self):

        pay_way = PayWayFactory(settlement=PaySettlement.ONLINE)
        order = OrderFactory(num_order_items=0, pay_way=pay_way)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={AMOUNT_MISMATCH_FLAG: {"transaction_id": "txn-1"}},
            created_at=timezone.now() - timedelta(days=3),
        )

        auto_cancel_stuck_pending_orders()

        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING, (
            "a charged order was auto-cancelled with refund_payment=False"
        )

    def test_an_ordinary_stale_order_is_still_cancelled(self):

        pay_way = PayWayFactory(settlement=PaySettlement.ONLINE)
        order = OrderFactory(num_order_items=0, pay_way=pay_way)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
            created_at=timezone.now() - timedelta(days=3),
        )

        auto_cancel_stuck_pending_orders()

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED


class TestCurrencyIsCompared:
    """Viva reports ISO 4217 in NUMERIC form ("978"); the order stores the
    alphabetic code. Until the provider normalised that, the two could not
    be compared at all, so a charge in the wrong currency was matched on
    its number alone."""

    def test_a_charge_in_another_currency_does_not_settle_the_order(self):
        order = _order()
        expected = order.calculate_order_total_amount().amount

        provider = patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.COMPLETED,
                {
                    "amount": str(expected),
                    "currency": "USD",
                    "order_code": ORDER_CODE,
                },
            ),
        )
        with provider:
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "txn-usd", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
        assert order.payment_status == PaymentStatus.PENDING
        assert AMOUNT_MISMATCH_FLAG in order.metadata

    def test_the_orders_own_currency_settles(self):
        order = _order()
        expected = order.calculate_order_total_amount()

        provider = patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.COMPLETED,
                {
                    "amount": str(expected.amount),
                    "currency": expected.currency.code,
                    "order_code": ORDER_CODE,
                },
            ),
        )
        with provider:
            handle_payment_created(
                order, {"StatusId": "F"}, "txn-eur", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED


def test_viva_numeric_currency_codes_normalise():
    """Grounded in Viva's Payment API spec
    (https://developer.viva.com/apis-for-payments/payment-api/):
    Retrieve Transaction returns ``currencyCode: "978"``."""

    assert alpha_currency("978") == "EUR"
    assert alpha_currency("840") == "USD"
    assert alpha_currency("EUR") == "EUR"
    assert alpha_currency(None) is None


class TestTransactionMustBelongToTheOrder:
    """Viva's instruction is to confirm a payment with the COMBINATION of
    OrderCode and TransactionId, then check StatusId and Amount
    (developer.viva.com/webhooks-for-payments/transaction-payment-created).

    Only the last two were checked. The webhook body is unauthenticated,
    so anyone could post their OWN real TransactionId against SOMEONE
    ELSE'S OrderCode: we resolved the victim's order, verified the
    attacker's genuinely-COMPLETED transaction, and settled the victim's
    order the moment the two amounts happened to agree — which costs an
    attacker nothing to arrange.
    """

    def test_someone_elses_transaction_cannot_settle_this_order(self):
        order = _order()
        expected = order.calculate_order_total_amount()

        with _verified(
            PaymentStatus.COMPLETED,
            str(expected.amount),
            order_code="9999999999999999",
        ):
            outcome = handle_payment_created(
                order,
                {"StatusId": "F"},
                "txn-not-ours",
                cart=locked_cart(order),
            )

        order.refresh_from_db()
        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
        assert order.payment_status == PaymentStatus.PENDING, (
            "an unrelated transaction of the same amount settled the order"
        )

    def test_the_orders_payment_id_is_not_an_order_code_it_issued(self):
        """``payment_id`` holds a Viva TransactionId once an order is paid,
        never an orderCode, and orders are never resolved by it: a
        transaction naming it has not been shown to belong here."""
        order = _order()
        Order.objects.filter(pk=order.pk).update(payment_id="txn-earlier")
        order.refresh_from_db()
        expected = order.calculate_order_total_amount()

        with _verified(
            PaymentStatus.COMPLETED,
            str(expected.amount),
            order_code="txn-earlier",
        ):
            outcome = handle_payment_created(
                order,
                {"StatusId": "F"},
                "txn-not-ours",
                cart=locked_cart(order),
            )

        order.refresh_from_db()
        assert outcome == VivaWebhookEvent.OUTCOME_SKIPPED
        assert order.payment_status == PaymentStatus.PENDING

    def test_a_response_without_an_order_code_is_retried_not_acked(self):
        """Viva documents orderCode in the Retrieve Transaction response,
        so its absence is an abnormal answer. Raising has Viva redeliver;
        acking would strand a real payment."""
        order = _order()

        with (
            patch(
                "order.payments.viva_settlement.verify_transaction",
                return_value=(PaymentStatus.COMPLETED, {"amount": "10.00"}),
            ),
            pytest.raises(RuntimeError, match="orderCode"),
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "txn-no-code", cart=locked_cart(order)
            )

    def test_an_earlier_session_code_still_settles(self):
        """A shopper may pay on a stale tab, so ANY code the order issued
        counts — not only the most recent."""
        order = _order()
        Order.objects.filter(pk=order.pk).update(
            metadata={"viva_order_codes": ["OLD-CODE", ORDER_CODE]}
        )
        order.refresh_from_db()
        expected = order.calculate_order_total_amount()

        with _verified(
            PaymentStatus.COMPLETED,
            str(expected.amount),
            order_code="OLD-CODE",
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "txn-old", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
