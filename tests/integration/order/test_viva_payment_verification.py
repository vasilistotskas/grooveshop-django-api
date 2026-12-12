"""Viva payment failed (1798) and payment created (1796) verification
(G0275, #135): a Retrieve Transaction error is "unavailable", never a
confirmed outcome.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.viva_webhook_event import VivaWebhookEvent
from order.payments.viva_settlement import handle_payment_created
from order.webhooks.viva.endpoint import _process_event_in_tenant
from order.webhooks.viva.payments import _handle_payment_failed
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
