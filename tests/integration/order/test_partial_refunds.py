"""``RefundService.refund_order``: one refund after another, until nothing is
left, and never past it (#136).

Only Stripe's refund endpoint is faked (``tests/utils/stripe_refunds.py``),
with its documented idempotency behaviour, so what these tests assert is
what would have been sent to Stripe: the amount, the PaymentIntent and the
``Idempotency-Key``.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe
from django.db import connection
from django.test.utils import CaptureQueriesContext
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.payments.service import PaymentSettlementService
from order.refunds.service import RefundService
from pay_way.factories import PayWayFactory
from tests.utils.payments import CAPTURED
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

REFUND = PaymentTransactionKind.REFUND


def _eur(amount: str) -> Money:
    return Money(Decimal(amount), "EUR")


def _order(captured="100.00", **kwargs):
    """A delivered order Stripe captured *captured* for, as the ledger
    says."""
    kwargs.setdefault("pay_way", PayWayFactory.create_online_payment())
    kwargs.setdefault("status", OrderStatus.DELIVERED)
    kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
    kwargs.setdefault("payment_id", "pi_ledger")
    kwargs.setdefault("amount_due", _eur(captured))
    order = OrderFactory(num_order_items=0, **kwargs)
    PaymentTransactionFactory(
        order=order, amount=_eur(captured), provider_reference="pi_ledger"
    )
    return order


def _status(order) -> str:
    return Order.objects.values_list("payment_status", flat=True).get(
        pk=order.pk
    )


def _refund_rows(order):
    return order.payment_transactions.filter(kind=REFUND)


def _keys(order) -> list[str]:
    """The idempotency key each refund attempt of *order* sent, in order."""
    return [
        f"refund-{attempt.idempotency_key}"
        for attempt in order.refund_attempts.order_by("id")
    ]


class TestRefundingMoreThanOnce:
    def test_two_partial_refunds_then_the_rest(self, refunded_signals):
        order = _order("100.00")

        with FakeStripeRefunds() as stripe_api:
            first = RefundService.refund_order(
                order, amount=_eur("30.00"), reason="one item back"
            )
            assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
            second = RefundService.refund_order(
                order, amount=_eur("25.00"), reason="another item back"
            )
            assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
            # Nothing named: everything that is left, which is 45.
            final = RefundService.refund_order(order, reason="the rest")

        assert [r.complete for r in (first, second, final)] == [True] * 3
        assert [r.refunded for r in (first, second, final)] == [
            _eur("30.00"),
            _eur("25.00"),
            _eur("45.00"),
        ]
        assert _status(order) == PaymentStatus.REFUNDED
        assert [r.amount.amount for r in _refund_rows(order)] == [
            Decimal("30.00"),
            Decimal("25.00"),
            Decimal("45.00"),
        ]
        assert [r.description for r in _refund_rows(order)] == [
            "one item back",
            "another item back",
            "the rest",
        ]
        # What reached Stripe, in minor units, one idempotency key per
        # refund attempt claimed under the order lock.
        assert stripe_api.amounts == [3000, 2500, 4500]
        assert stripe_api.keys == _keys(order)
        assert len(set(stripe_api.keys)) == 3
        assert {c["payment_intent"] for c in stripe_api.calls} == {"pi_ledger"}
        # ``order_refunded`` says what each refund paid back.
        assert [r["amount"].amount for r in refunded_signals] == [
            Decimal("30.00"),
            Decimal("25.00"),
            Decimal("45.00"),
        ]

    def test_the_caller_sees_the_derived_status_on_its_own_object(self):
        order = _order("100.00")

        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("30.00"))

        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_the_refunds_report_which_ids_they_made(self):
        order = _order("100.00")

        with FakeStripeRefunds():
            result = RefundService.refund_order(order, amount=_eur("30.00"))

        assert result.refund_ids == ("re_1",)
        assert result.refunded == _eur("30.00")
        assert result.declined is None


class TestNeverMoreThanIsLeft:
    def test_a_refund_above_the_remainder_is_refused_before_stripe(self):
        order = _order("100.00")
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("30.00"))
            stripe_api.calls.clear()

            with pytest.raises(PaymentError) as excinfo:
                RefundService.refund_order(order, amount=_eur("70.01"))

        assert str(excinfo.value) == (
            "Refund amount (70.01) cannot exceed the refundable amount (70.00)."
        )
        assert stripe_api.calls == []
        assert _refund_rows(order).count() == 1

    def test_the_exact_remainder_is_refundable(self):
        order = _order("100.00")
        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("30.00"))
            result = RefundService.refund_order(order, amount=_eur("70.00"))

        assert result.complete is True
        assert _status(order) == PaymentStatus.REFUNDED

    def test_nothing_more_can_be_refunded_once_it_is_all_back(self):
        order = _order("100.00")
        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order)
            stripe_api.calls.clear()

            with pytest.raises(PaymentError) as excinfo:
                RefundService.refund_order(order, amount=_eur("0.01"))

        assert str(excinfo.value) == "This order has already been refunded."
        assert stripe_api.calls == []

    def test_a_partially_refunded_order_is_no_longer_refused_outright(self):
        """It used to raise "already refunded" for any refund at all."""
        order = _order("100.00")
        with FakeStripeRefunds():
            RefundService.refund_order(order, amount=_eur("10.00"))
            assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED

            result = RefundService.refund_order(order, amount=_eur("10.00"))

        assert result.complete is True


class TestIdempotency:
    def test_a_retry_after_an_unrecorded_refund_is_not_a_second_refund(self):
        """The refund was made at Stripe but its row never committed (the
        request died, the transaction rolled back): asking again is a retry
        under the SAME key, and Stripe answers with the refund it already
        made instead of making another."""
        order = _order("100.00")
        real_record = LedgerEntries.record_refund

        with FakeStripeRefunds() as stripe_api:
            with mock.patch.object(
                LedgerEntries, "record_refund", side_effect=RuntimeError("db")
            ):
                with pytest.raises(RuntimeError):
                    RefundService.refund_order(order, amount=_eur("40.00"))
            assert not _refund_rows(order).exists()
            assert len(stripe_api.created) == 1

            with mock.patch.object(
                LedgerEntries, "record_refund", side_effect=real_record
            ):
                result = RefundService.refund_order(order, amount=_eur("40.00"))

        assert result.complete is True
        [key] = _keys(order)
        assert stripe_api.keys == [key] * 2
        # Two requests, ONE attempt, ONE refund at Stripe, one row in the
        # ledger.
        assert order.refund_attempts.count() == 1
        assert len(stripe_api.created) == 1
        assert result.refund_ids == ("re_1",)
        assert [r.provider_reference for r in _refund_rows(order)] == ["re_1"]
        assert PaymentLedger.refundable(order) == Decimal("60.00")

    def test_another_amount_after_an_unrecorded_refund_is_its_own_refund(
        self,
    ):
        """After an attempt whose outcome is unknown, asking for a
        DIFFERENT amount is not a retry: it gets its own attempt and key,
        while the first attempt keeps its 40 held back."""
        order = _order("100.00")

        with FakeStripeRefunds() as stripe_api:
            with mock.patch.object(
                LedgerEntries, "record_refund", side_effect=RuntimeError("db")
            ):
                with pytest.raises(RuntimeError):
                    RefundService.refund_order(order, amount=_eur("40.00"))

            result = RefundService.refund_order(order, amount=_eur("25.00"))

        assert result.complete is True
        assert len(stripe_api.created) == 2
        assert len(set(stripe_api.keys)) == 2
        assert [r.amount.amount for r in _refund_rows(order)] == [
            Decimal("25.00")
        ]
        assert PaymentLedger.refundable(order) == Decimal("35.00")

    def test_a_recorded_refund_moves_the_next_one_to_a_new_key(self):
        order = _order("100.00")

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("10.00"))
            RefundService.refund_order(order, amount=_eur("10.00"))

        assert len(set(stripe_api.keys)) == 2
        assert len(stripe_api.created) == 2

    def test_the_order_is_locked_before_the_ledger_is_read(self):
        """The number in the key and the remainder are read under the lock:
        the ``FOR UPDATE`` on the order comes before any ledger query."""
        order = _order("100.00")

        with FakeStripeRefunds(), CaptureQueriesContext(connection) as queries:
            RefundService.refund_order(order, amount=_eur("10.00"))

        statements = [q["sql"] for q in queries.captured_queries]
        locked = next(
            i
            for i, sql in enumerate(statements)
            if "FOR UPDATE" in sql and '"order_order"' in sql
        )
        first_ledger_read = next(
            i
            for i, sql in enumerate(statements)
            if 'FROM "order_paymenttransaction"' in sql
        )
        assert locked < first_ledger_read


class TestAStripeRefundThatIsNotSettled:
    """A refund Stripe took on but has not finished is booked as refunded;
    one that waits on the customer, failed or was canceled is not. Neither
    leaves the order in PROCESSING, a status the success event that arrives
    late would write COMPLETED over."""

    def test_a_pending_refund_is_booked_in_a_settled_status(
        self, refunded_signals
    ):
        order = _order("100.00")

        with FakeStripeRefunds(status="pending"):
            result = RefundService.refund_order(order)

        assert result.complete is True
        assert result.refunded == _eur("100.00")
        assert _status(order) == PaymentStatus.REFUNDED
        assert len(refunded_signals) == 1

    def test_a_late_payment_succeeded_cannot_rewrite_a_pending_refund(self):
        order = _order("100.00")
        with FakeStripeRefunds(status="pending"):
            RefundService.refund_order(order, amount=_eur("40.00"))

        outcome = PaymentSettlementService.handle_payment_succeeded(
            "pi_ledger", captured=CAPTURED
        )

        assert outcome is not None
        assert outcome.applied is False
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED

    @pytest.mark.parametrize(
        "status", ["requires_action", "failed", "canceled"]
    )
    def test_a_refund_stripe_did_not_take_on_records_nothing(
        self, status, refunded_signals
    ):
        order = _order("100.00")

        with FakeStripeRefunds(status=status):
            result = RefundService.refund_order(order)

        assert result.complete is False
        assert result.paid_something is False
        assert result.declined["stripe_status"] == status
        assert not _refund_rows(order).exists()
        # Not PROCESSING: nothing was refunded, the payment still reads paid.
        assert _status(order) == PaymentStatus.COMPLETED
        assert refunded_signals == []

    def test_staff_find_why_in_the_order_history(self):
        order = _order("100.00")

        with FakeStripeRefunds(status="requires_action"):
            RefundService.refund_order(order)

        notes = [
            row.new_value["note"]
            for row in OrderHistory.objects.filter(
                order=order, change_type="NOTE"
            )
            if row.new_value["note"].startswith("Refund via")
        ]
        assert notes == [
            (
                "Refund via stripe was not processed: Stripe refund re_1 is "
                "requires_action, not completed."
            )
        ]

    def test_a_stripe_error_records_nothing(self, refunded_signals):
        order = _order("100.00")

        with FakeStripeRefunds(fail_with=stripe.APIError("down")):
            result = RefundService.refund_order(order)

        assert result.complete is False
        assert result.declined["stripe_error"] is True
        assert not _refund_rows(order).exists()
        assert refunded_signals == []


class TestAnOrderPaidTwice:
    def _paid_twice(self):
        order = _order("60.00")
        PaymentTransactionFactory(
            order=order, amount=_eur("40.00"), provider_reference="pi_second"
        )
        return order

    def test_everything_is_refunded_payment_by_payment(self, refunded_signals):
        order = self._paid_twice()

        with FakeStripeRefunds() as stripe_api:
            result = RefundService.refund_order(order)

        assert result.complete is True
        assert result.refunded == _eur("100.00")
        assert [
            (c["payment_intent"], c["amount"]) for c in stripe_api.calls
        ] == [("pi_ledger", 6000), ("pi_second", 4000)]
        assert stripe_api.keys == _keys(order)
        assert len(set(stripe_api.keys)) == 2
        assert _status(order) == PaymentStatus.REFUNDED
        assert result.refund_ids == ("re_1", "re_2")
        # One signal per refund the ledger took.
        assert [r["amount"].amount for r in refunded_signals] == [
            Decimal("60.00"),
            Decimal("40.00"),
        ]

    def test_a_refund_larger_than_one_payment_is_split(self):
        order = self._paid_twice()

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(order, amount=_eur("75.00"))

        assert [
            (c["payment_intent"], c["amount"]) for c in stripe_api.calls
        ] == [("pi_ledger", 6000), ("pi_second", 1500)]
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert PaymentLedger.refundable(order) == Decimal("25.00")

    def test_a_payment_that_fails_midway_keeps_what_was_already_refunded(
        self, refunded_signals
    ):
        order = self._paid_twice()
        calls = {"n": 0}

        class _Stripe(FakeStripeRefunds):
            def _create(self, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise stripe.APIError("second payment refused")
                return super()._create(**kwargs)

        with _Stripe():
            result = RefundService.refund_order(order)

        # Not "failed": the first payment's 60.00 moved, and the caller is
        # told so, along with what the second payment's refusal was.
        assert result.complete is False
        assert result.paid_something is True
        assert result.refunded == _eur("60.00")
        assert result.refund_ids == ("re_1",)
        assert result.declined["stripe_error"] is True
        # The first payment's refund was made and is on the ledger.
        assert [r.provider_reference for r in _refund_rows(order)] == ["re_1"]
        assert _status(order) == PaymentStatus.PARTIALLY_REFUNDED
        assert [r["amount"].amount for r in refunded_signals] == [
            Decimal("60.00")
        ]


class TestACaptureTheLedgerNeverRecorded:
    def _unrecorded(self):
        return OrderFactory(
            num_order_items=0,
            pay_way=PayWayFactory.create_online_payment(),
            status=OrderStatus.DELIVERED,
            payment_status=PaymentStatus.COMPLETED,
            payment_id="pi_unrecorded",
            amount_due=_eur("50.00"),
        )

    def test_it_is_read_from_stripe_once_and_recorded(self):
        order = self._unrecorded()
        intent = SimpleNamespace(
            status="succeeded",
            amount=5000,
            currency="eur",
            created=1,
            metadata={},
        )

        with (
            FakeStripeRefunds() as stripe_api,
            mock.patch(
                "order.payments.stripe_provider.stripe.PaymentIntent.retrieve",
                return_value=intent,
            ) as retrieve,
            mock.patch(
                "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
            ),
        ):
            first = RefundService.refund_order(order, amount=_eur("20.00"))
            second = RefundService.refund_order(order, amount=_eur("30.00"))

        assert (first.complete, second.complete) == (True, True)
        # Read once; from then on the ledger answers.
        assert retrieve.call_count == 1
        [charge] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        assert charge.provider_reference == "pi_unrecorded"
        assert charge.amount == _eur("50.00")
        assert stripe_api.amounts == [2000, 3000]
        assert _status(order) == PaymentStatus.REFUNDED

    def test_a_payment_stripe_cannot_confirm_is_not_refunded(self):
        order = self._unrecorded()
        intent = SimpleNamespace(
            status="requires_payment_method",
            amount=5000,
            currency="eur",
            created=1,
            metadata={},
        )

        with (
            FakeStripeRefunds() as stripe_api,
            mock.patch(
                "order.payments.stripe_provider.stripe.PaymentIntent.retrieve",
                return_value=intent,
            ),
            mock.patch(
                "order.payments.stripe_provider.PaymentIntent.sync_from_stripe_data"
            ),
        ):
            result = RefundService.refund_order(order)

        assert result.complete is False
        assert result.paid_something is False
        assert "captured" in result.declined["error"]
        assert stripe_api.calls == []
        assert not order.payment_transactions.exists()
