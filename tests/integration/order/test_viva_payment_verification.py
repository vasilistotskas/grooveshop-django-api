"""Viva payment failed (1798) and payment created (1796) verification
(G0275, #135): a Retrieve Transaction error is "unavailable", never a
confirmed outcome.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.order import AMOUNT_MISMATCH_FLAG, Order
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments.viva_settlement import (
    OUTCOME_NOT_RECORDED,
    handle_payment_created,
)
from order.tasks.periodic import auto_cancel_stuck_pending_orders
from order.webhooks.viva.endpoint import _process_event_in_tenant
from order.webhooks.viva.payments import _handle_payment_failed
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.utils.settlement import locked_cart
from tests.utils.viva import (
    FakeVivaApi,
    retrieve_transaction,
)


@pytest.mark.django_db
class TestVivaPaymentFailedVerification:
    def _order(self):
        # See the note above: the order must have issued the code its
        # verified transaction reports.
        return OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            payment_id="viva_txn_2",
            pay_way=PayWayFactory.create_online_payment("viva_wallet"),
            metadata={"viva_order_codes": ["OC2"]},
        )

    def test_failed_flips_to_failed_when_verified(
        self, django_capture_on_commit_callbacks
    ):
        """A verified failure is recorded and emails no one: a card order is
        announced only once its payment goes through."""
        order = self._order()
        with (
            patch(
                "order.payments.viva_settlement.verify_transaction",
                return_value=(PaymentStatus.FAILED, {"order_code": "OC2"}),
            ),
            patch("emails.send.send_email") as sent,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _handle_payment_failed(order, {}, "viva_txn_2")

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.FAILED
        sent.assert_not_called()

    def test_failed_raises_when_verification_returns_error(self):
        """Viva failing to answer the verification is unavailable (raise),
        never a confirmed failure."""
        order = self._order()
        with (
            FakeVivaApi(retrieve=(503, "Service Unavailable")),
            pytest.raises(RuntimeError),
        ):
            _handle_payment_failed(order, {}, "viva_txn_2")

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_failed_skipped_when_transaction_still_completed(self):
        order = self._order()
        with patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(PaymentStatus.COMPLETED, {"order_code": "OC2"}),
        ):
            _handle_payment_failed(order, {}, "viva_txn_2")

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_a_failed_event_that_changes_nothing_is_recorded_as_skipped(self):
        """The dispatcher used to ignore the handler's answer and stamp
        every 1798 ``processed``, whatever the handler did."""
        retrieved = retrieve_transaction()  # Viva's documented ``F`` payment
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={"viva_order_codes": [str(retrieved["orderCode"])]},
        )

        with FakeVivaApi(retrieve=(200, retrieved)):
            response = _process_event_in_tenant(
                order_code=str(retrieved["orderCode"]),
                event_type_id=1798,
                event_data={"StatusId": "E"},
                transaction_id="failed-txn",
                status_id="E",
                txn_hash="deadbeef",
            )

        assert response.status_code == 200
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert (
            VivaWebhookEvent.objects.get(transaction_id="failed-txn").outcome
            == VivaWebhookEvent.OUTCOME_SKIPPED
        )


@pytest.mark.django_db
class TestVivaPaymentCreatedVerification:
    """The payment-created (1796) handler must treat a Retrieve-
    Transaction ERROR as "unavailable" (raise → 500 → retry), not as a
    confirmed non-completion. This is both the fix for a latent
    single-tenant bug (a transient Viva error was silently acked) and
    the mechanism that lets a webhook whose transaction is not in THIS
    tenant's Viva account fall through to the next candidate tenant.
    """

    def _order(self):
        return OrderFactory(
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            num_order_items=1,
            metadata={},
        )

    def test_raises_when_verification_reports_viva_error(self):
        """A 404 because the transaction is not in this tenant's Viva
        account must raise, not skip."""
        order = self._order()
        with (
            FakeVivaApi(retrieve=(404, "Not Found")),
            pytest.raises(RuntimeError),
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "foreign_txn", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_raises_when_verification_reports_error(self):
        order = self._order()
        with (
            FakeVivaApi(retrieve=(503, "Service Unavailable")),
            pytest.raises(RuntimeError),
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "txn", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_clean_non_completed_status_skips_without_raising(self):
        """A genuine, error-free non-COMPLETED status (a real pending
        transaction in this account) is a legitimate skip — not a
        verification failure — so it must NOT raise."""
        order = self._order()
        with patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.PENDING,
                {"order_code": "OC", "amount": None},
            ),
        ):
            # Does not raise.
            handle_payment_created(
                order, {"StatusId": "F"}, "txn", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING


@pytest.mark.django_db
class TestVivaUnfinishedPaymentCreatedDoesNotBurnIdempotency:
    """django#1119: a 1796 event that arrives while the payment is still in
    progress (StatusId != 'F', or Retrieve Transaction reporting PENDING/'A')
    leaves no ``VivaWebhookEvent`` row so a later completed 1796 or the
    ``auto_cancel_stuck_pending_orders`` sweep settles the order."""

    ORDER_CODE = "1234567890123456"
    TXN_ID = "a1b2c3d4-1119-4000-8000-000000000001"

    def _order(self):
        pay_way = PayWayFactory(
            settlement=PaySettlement.ONLINE, provider_code="viva_wallet"
        )
        return OrderFactory(
            num_order_items=1,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            pay_way=pay_way,
            metadata={"viva_order_codes": [self.ORDER_CODE]},
        )

    def _event(self, status_id: str):
        return _process_event_in_tenant(
            order_code=self.ORDER_CODE,
            event_type_id=1796,
            event_data={"StatusId": status_id},
            transaction_id=self.TXN_ID,
            status_id=status_id,
            txn_hash="1119hash",
        )

    def _retrieved(self, order: Order, status_id: str) -> dict:
        total = order.calculate_order_total_amount().amount
        return retrieve_transaction(
            statusId=status_id,
            orderCode=int(self.ORDER_CODE),
            amount=float(total),
        )

    @pytest.mark.parametrize(
        ("first_event_status", "first_retrieve_status"),
        [("A", "A"), ("F", "A")],
    )
    def test_later_completed_1796_settles_and_stays_idempotent(
        self, first_event_status, first_retrieve_status
    ):
        order = self._order()

        with FakeVivaApi(
            retrieve=(200, self._retrieved(order, first_retrieve_status))
        ):
            first = self._event(first_event_status)

        assert first.status_code == 200
        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == PaymentStatus.PENDING
        assert not VivaWebhookEvent.objects.filter(
            transaction_id=self.TXN_ID, event_type_id=1796
        ).exists()

        with FakeVivaApi(retrieve=(200, self._retrieved(order, "F"))):
            second = self._event("F")
            # Duplicate after settlement must stay idempotent.
            third = self._event("F")

        assert second.status_code == 200
        assert third.status_code == 200
        order.refresh_from_db()
        assert order.status == OrderStatus.PROCESSING
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.payment_transactions.count() == 1
        assert (
            VivaWebhookEvent.objects.get(
                transaction_id=self.TXN_ID, event_type_id=1796
            ).outcome
            == VivaWebhookEvent.OUTCOME_PROCESSED
        )

    @pytest.mark.parametrize(
        ("first_event_status", "first_retrieve_status"),
        [("A", "A"), ("F", "A")],
    )
    def test_sweep_settles_after_unfinished_1796(
        self, first_event_status, first_retrieve_status
    ):
        order = self._order()
        expired = timezone.now() - timedelta(hours=2)
        Order.objects.filter(pk=order.pk).update(
            created_at=expired, payment_hold_expires_at=expired
        )
        order.refresh_from_db()

        with FakeVivaApi(
            retrieve=(200, self._retrieved(order, first_retrieve_status))
        ):
            first = self._event(first_event_status)

        assert first.status_code == 200
        assert not VivaWebhookEvent.objects.filter(
            transaction_id=self.TXN_ID, event_type_id=1796
        ).exists()

        total = order.calculate_order_total_amount().amount
        api = FakeVivaApi(
            retrieve=(200, self._retrieved(order, "F")),
            by_order_code={
                self.ORDER_CODE: (
                    200,
                    {
                        "Transactions": [
                            {
                                "TransactionId": self.TXN_ID,
                                "StatusId": "F",
                                "Amount": float(total),
                                "OrderCode": int(self.ORDER_CODE),
                                "TransactionType": {"TransactionTypeId": 5},
                            }
                        ]
                    },
                )
            },
        )
        with api:
            result = auto_cancel_stuck_pending_orders.apply().result

        order.refresh_from_db()
        assert result["settled"] == 1
        assert result["canceled_pending"] == 0
        assert order.status == OrderStatus.PROCESSING
        assert order.payment_status == PaymentStatus.COMPLETED
        assert AMOUNT_MISMATCH_FLAG not in (order.metadata or {})
        assert (
            VivaWebhookEvent.objects.get(
                transaction_id=self.TXN_ID, event_type_id=1796
            ).outcome
            == VivaWebhookEvent.OUTCOME_PROCESSED
        )

    def test_terminal_failed_retrieve_is_still_recorded_as_skipped(self):
        order = self._order()

        with FakeVivaApi(retrieve=(200, self._retrieved(order, "E"))):
            response = self._event("F")

        assert response.status_code == 200
        order.refresh_from_db()
        assert order.status == OrderStatus.PENDING
        assert order.payment_status == PaymentStatus.PENDING
        assert (
            VivaWebhookEvent.objects.get(
                transaction_id=self.TXN_ID, event_type_id=1796
            ).outcome
            == VivaWebhookEvent.OUTCOME_SKIPPED
        )

    def test_handle_payment_created_returns_not_recorded_for_pending(self):
        order = self._order()

        with FakeVivaApi(retrieve=(200, self._retrieved(order, "A"))):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, self.TXN_ID, cart=locked_cart(order)
            )

        assert outcome == OUTCOME_NOT_RECORDED

        outcome_non_f = handle_payment_created(
            order, {"StatusId": "A"}, self.TXN_ID, cart=locked_cart(order)
        )
        assert outcome_non_f == OUTCOME_NOT_RECORDED
