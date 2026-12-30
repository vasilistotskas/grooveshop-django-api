"""The admin return dialog, which answers as the locked path does."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import stripe
from django import forms
from django.contrib.messages import get_messages

from order.admin.forms import ReturnOrderForm
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.exceptions import PaymentError, RefundOutstandingError
from order.factories import PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
    RefundReason,
)
from order.payments.payment_ledger import PaymentLedger
from order.refunds.refund_lines import plan_pieces
from order.refunds.resume import RefundResume
from order.refunds.service import RefundService
from tests.integration.order.refund_by_lines.support import (
    allocated_lines,
    dialog_request,
    euros,
    lines_order,
    sold_item,
)
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestTheReturnDialog:
    def test_lines_shipping_and_restock_in_one_step(self, order_admin, staff):
        order = lines_order(shipping="10.00")
        item = sold_item(order, "13")
        stock_before = item.product.stock
        request = dialog_request(
            staff,
            {
                f"quantity_{item.pk}": "1",
                "include_shipping": "on",
                "restock": "on",
                "reason": RefundReason.RETURNED,
                "note": "came back Monday",
            },
        )

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.amounts == [5000]
        messages = [str(m) for m in get_messages(request)]
        assert f"Order {order.pk} refunded €50.00." in messages
        assert any("put back in stock" in m for m in messages)
        item.refresh_from_db()
        assert item.refunded_quantity == 1
        [attempt] = order.refund_attempts.all()
        assert attempt.reason_code == RefundReason.RETURNED
        assert "came back Monday" in attempt.reason
        item.product.refresh_from_db()
        assert item.product.stock == stock_before + 1

    def test_lines_and_a_goodwill_amount_together_are_refused(
        self, order_admin, staff
    ):
        order = lines_order()
        item = sold_item(order, "13")
        request = dialog_request(
            staff,
            {
                f"quantity_{item.pk}": "1",
                "amount": "5.00",
                "reason": RefundReason.GOODWILL,
            },
        )

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.calls == []

    def test_the_reason_must_be_from_the_list(self, order_admin, staff):
        order = lines_order()
        item = sold_item(order, "13")
        request = dialog_request(
            staff, {f"quantity_{item.pk}": "1", "reason": "because"}
        )

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.calls == []

    def test_a_goodwill_amount_alone_is_still_refunded(
        self, order_admin, staff
    ):
        order = lines_order()
        request = dialog_request(
            staff, {"amount": "12.00", "reason": RefundReason.GOODWILL}
        )

        with FakeStripeRefunds() as stripe_api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert stripe_api.amounts == [1200]
        assert not allocated_lines().exists()

    def test_the_dialog_offers_only_units_still_to_refund(self, staff):
        order = lines_order(lines=(("13", "10.00", 3),))
        item = sold_item(order, "13")
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 2)])

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        field = form.fields[f"quantity_{item.pk}"]
        assert isinstance(field, forms.IntegerField)
        assert field.max_value == 1
        assert "€10.00 left to refund" in str(field.help_text)

    def test_a_declined_refund_does_not_restock(self, order_admin, staff):
        order = lines_order()
        item = sold_item(order, "13")
        request = dialog_request(
            staff,
            {
                f"quantity_{item.pk}": "1",
                "restock": "on",
                "reason": RefundReason.RETURNED,
            },
        )

        with FakeStripeRefunds(fail_with=stripe.InvalidRequestError("no", "x")):
            order_admin.refund_payment(request, object_id=order.pk)

        item.refresh_from_db()
        assert item.refunded_quantity == 0

    def test_cash_to_pay_back_asks_how(self, staff):
        order = lines_order(paid_online=False)

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert "repayment_reference" in form.fields


class TestRetryingThePendingRefundFromTheDialog:
    def _pending(self):
        order = lines_order()
        item = sold_item(order, "13")
        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(item, 1)])
        [attempt] = order.refund_attempts.all()
        return order, item, attempt

    def test_the_dialog_offers_the_retry_and_no_longer_the_held_line(
        self, staff
    ):
        order, item, _attempt = self._pending()

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert "retry_pending" in form.fields
        assert "€40.00" in str(form.fields["retry_pending"].help_text)
        assert f"quantity_{item.pk}" not in form.fields

    def test_the_retry_resumes_the_same_attempt_under_the_same_key(
        self, order_admin, staff
    ):
        order, _, attempt = self._pending()
        request = dialog_request(
            staff,
            {"retry_pending": "on", "reason": RefundReason.RETURNED},
        )

        with FakeStripeRefunds() as api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert api.keys == [f"refund-{attempt.idempotency_key}"]
        assert order.refund_attempts.count() == 1
        attempt.refresh_from_db()
        assert attempt.status == RefundAttemptStatus.SETTLED
        assert f"Order {order.pk} refunded €40.00." in [
            str(m) for m in get_messages(request)
        ]

    def test_the_retry_is_not_offered_when_nothing_is_pending(self, staff):
        order = lines_order()

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert "retry_pending" not in form.fields

    def test_the_retry_is_not_mixed_with_a_goodwill_amount(
        self, order_admin, staff
    ):
        order, _, _attempt = self._pending()
        request = dialog_request(
            staff,
            {
                "retry_pending": "on",
                "amount": "5.00",
                "reason": RefundReason.RETURNED,
            },
        )

        with FakeStripeRefunds() as api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert api.calls == []
        assert order.refund_attempts.count() == 1


class TestTheDialogAnswersAsTheLockedPathDoes:
    def test_a_lines_request_never_resumes_a_bare_pending_claim(self):
        order = lines_order()
        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, amount=euros("40.00"))

        # A bare repeat of the amount resumes the claim; the same value
        # asked by lines is planned fresh (the locked path never resumes).
        assert RefundResume.resumes_a_refund(order, euros("40.00"))
        assert not RefundResume.resumes_a_refund(
            order, euros("40.00"), by_lines=True
        )

    def _lines_attempt(self, order, **fields):
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        return RefundAttempt.objects.create(
            order=order,
            charge=charge,
            amount=fields.pop("amount", euros("40.00")),
            request_id=uuid.uuid4(),
            **fields,
        )

    def test_a_pending_share_that_holds_everything_keeps_the_dialog(
        self, order_admin, staff
    ):
        """A full return by lines timed out at the provider: its PENDING
        share holds everything that was left, so nothing is refundable,
        yet the dialog must stay on the order (its retry, or the way to
        Record refund outcome), and the order cannot close as REFUNDED
        while that money has not gone back."""

        order = lines_order(status=OrderStatus.RETURNED)
        self._lines_attempt(order, amount=euros("100.00"))
        assert PaymentLedger.refundable_value(order) == 0

        assert PaymentLedger.refund_open(order) is True
        assert order_admin.has_refund_permission(
            dialog_request(staff, {}), object_id=order.pk
        )
        with pytest.raises(RefundOutstandingError) as excinfo:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.REFUNDED
            )
        assert excinfo.value.refundable == Decimal("100.00")

    def test_the_retry_is_offered_while_the_locked_path_would_resume_it(
        self, staff
    ):
        order = lines_order()
        self._lines_attempt(order)

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert not form.fields["retry_pending"].disabled

    def test_a_viva_attempt_is_offered_for_a_retry(self, staff):
        """Viva honours the attempt's key, like Stripe."""
        order = lines_order(provider="viva_wallet")
        self._lines_attempt(order)

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert not form.fields["retry_pending"].disabled

    def test_an_overdue_attempt_is_pointed_to_the_outcome_action(self, staff):
        order = lines_order()
        attempt = self._lines_attempt(order)
        RefundAttempt.objects.filter(pk=attempt.pk).update(
            created_at=attempt.created_at - timedelta(days=2)
        )

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert form.fields["retry_pending"].disabled
        assert "Record refund outcome" in str(
            form.fields["retry_pending"].help_text
        )

    def test_cash_is_never_repeated_and_says_so(self, staff):
        order = lines_order(paid_online=False)
        collection = order.payment_transactions.get(
            kind=PaymentTransactionKind.COD_COLLECTION
        )
        RefundAttempt.objects.create(
            order=order,
            charge=collection,
            amount=euros("10.00"),
            request_id=uuid.uuid4(),
        )

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        retry = form.fields["retry_pending"]
        assert retry.disabled
        assert "paid back in cash" in str(retry.help_text)
        assert "payment provider" not in str(retry.help_text)

    @pytest.mark.parametrize(
        "cash_status",
        [RefundAttemptStatus.SETTLED, RefundAttemptStatus.DECLINED],
    )
    def test_a_resolved_cash_share_does_not_block_the_card_retry(
        self, staff, cash_status
    ):
        """A lines refund across a card charge and cash collected on
        delivery: the cash share is already booked or declined, the card
        share is PENDING. The locked path resumes the card share alone,
        so the dialog offers the retry."""
        order = lines_order()
        collection = PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference="VOUCHER-MIX",
            amount=euros("20.00"),
        )
        card = self._lines_attempt(order)
        RefundAttempt.objects.create(
            order=order,
            charge=collection,
            amount=euros("10.00"),
            request_id=card.request_id,
            status=cash_status,
        )

        form = ReturnOrderForm(dialog_request(staff, {}), order.pk)

        assert not form.fields["retry_pending"].disabled
        assert RefundResume.unresumable_reason([card]) is None

    def test_a_refund_that_lands_meanwhile_is_a_message_not_a_server_error(
        self, order_admin, staff
    ):
        order = lines_order()
        item = sold_item(order, "13")
        request = dialog_request(
            staff,
            {f"quantity_{item.pk}": "1", "reason": RefundReason.RETURNED},
        )
        real = plan_pieces
        calls = []

        def quote_then_lose_the_line(*args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                raise PaymentError("A refund landed first.")
            return real(*args, **kwargs)

        with (
            patch("order.admin.forms.plan_pieces", quote_then_lose_the_line),
            FakeStripeRefunds() as api,
        ):
            response = order_admin.refund_payment(request, object_id=order.pk)

        assert response.status_code == 200
        assert api.calls == []
        assert "A refund landed first." in [
            str(m) for m in get_messages(request)
        ]
