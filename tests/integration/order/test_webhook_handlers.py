from decimal import Decimal
from unittest.mock import Mock, patch

import pytest
from djmoney.money import Money
from djstripe.models import Event

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models import Order, OrderHistory
from order.payments.service import PaymentEventOutcome
from order.webhooks.stripe.checkout import handle_stripe_checkout_completed
from order.webhooks.stripe.disputes import handle_stripe_dispute_created
from order.webhooks.stripe.payments import (
    handle_stripe_payment_failed,
    handle_stripe_payment_succeeded,
)
from pay_way.factories import PayWayFactory

# What the ``mock_djstripe_event`` fixture says Stripe collected.
STRIPE_CAPTURED = Money(Decimal(50), "USD")


def _applied(order, previous=PaymentStatus.PENDING):
    return PaymentEventOutcome(order, previous, applied=True)


@pytest.fixture
def mock_djstripe_event():
    """Create a mock dj-stripe Event object."""
    event = Mock(spec=Event)
    event.id = "evt_test_123456"
    event.type = "payment_intent.succeeded"
    event.data = {
        "object": {
            "id": "pi_test_123456",
            "amount": 5000,
            "amount_received": 5000,
            "currency": "usd",
            "status": "succeeded",
        }
    }
    return event


@pytest.fixture
def mock_failed_event():
    """Create a mock dj-stripe Event for payment failure."""
    event = Mock(spec=Event)
    event.id = "evt_test_failed_123"
    event.type = "payment_intent.payment_failed"
    event.data = {
        "object": {
            "id": "pi_test_failed_456",
            "amount": 5000,
            "currency": "usd",
            "status": "failed",
            "last_payment_error": {"message": "Card declined"},
        }
    }
    return event


@pytest.mark.django_db
class TestHandleStripePaymentSucceeded:
    """
    Test suite for handle_stripe_payment_succeeded handler.
    """

    def test_successful_payment_calls_order_service(self, mock_djstripe_event):
        """
        Test that successful payment webhook calls PaymentSettlementService.handle_payment_succeeded.
        """
        # Setup
        payment_intent_id = "pi_test_123456"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # Verify
        mock_service.assert_called_once_with(
            payment_intent_id,
            captured=STRIPE_CAPTURED,
            metadata=None,
        )

    def test_successful_payment_enqueues_confirmation_email(
        self, mock_djstripe_event
    ):
        """
        Online payments defer the confirmation email until the
        payment-success webhook fires. Verify the task is enqueued.
        """
        payment_intent_id = "pi_test_123456"
        order = OrderFactory(
            num_order_items=0,
            pay_way=PayWayFactory.create_online_payment("stripe"),
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )
        # Where the (mocked) service leaves it: paid, not yet confirmed.
        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.COMPLETED, confirmed_at=None
        )

        with (
            patch(
                "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
            ) as mock_service,
            patch(
                "order.signals.handlers.send_order_confirmation_email.apply_async"
            ) as mock_email,
        ):
            mock_service.return_value = _applied(order)
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        mock_email.assert_called_once()
        assert mock_email.call_args.kwargs["args"] == [order.id]
        # Schema captured at lambda-build time so the worker enters the
        # owning tenant's schema, not public.
        assert "_schema_name" in mock_email.call_args.kwargs["headers"]

    def test_successful_payment_skips_email_when_order_missing(
        self, mock_djstripe_event
    ):
        """
        If the service returns None (order not found), no email
        task should be enqueued.
        """
        with (
            patch(
                "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
            ) as mock_service,
            patch(
                "order.signals.handlers.send_order_confirmation_email.apply_async"
            ) as mock_email,
        ):
            mock_service.return_value = None
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        mock_email.assert_not_called()

    def test_the_receiver_leaves_the_payment_history_to_the_settlement(
        self, mock_djstripe_event
    ):
        """
        The payment's history row is written by the settlement
        (``PaymentSettlementService.settle_paid``), once, whichever provider
        paid: the receiver adds none of its own.
        """
        # Setup
        payment_intent_id = "pi_test_123456"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        initial_history_count = OrderHistory.objects.filter(order=order).count()

        # Execute (patch the email task so its own OrderHistory note
        # does not count toward this test's history-entry assertion).
        with (
            patch(
                "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
            ) as mock_service,
            patch(
                "order.signals.handlers.send_order_confirmation_email.apply_async"
            ),
        ):
            mock_service.return_value = _applied(order)
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # The settlement is mocked, so nothing wrote a PAYMENT row.
        assert (
            OrderHistory.objects.filter(order=order).count()
            == initial_history_count
        )

    def test_idempotency_prevents_duplicate_processing(
        self, mock_djstripe_event
    ):
        """
        Test that duplicate webhook events are not processed twice.
        """
        # Setup
        payment_intent_id = "pi_test_123456"
        event_id = mock_djstripe_event.id

        OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={f"webhook_processed_{event_id}": True},
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # Verify CheckoutService was NOT called (idempotency check)
        mock_service.assert_not_called()

    def test_idempotency_marks_webhook_as_processed(self, mock_djstripe_event):
        """
        Test that webhook event is marked as processed in order metadata.
        """
        # Setup
        payment_intent_id = "pi_test_123456"
        event_id = mock_djstripe_event.id

        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # Verify webhook marked as processed
        order.refresh_from_db()
        assert order.metadata.get(f"webhook_processed_{event_id}") is True

    def test_handles_order_not_found_gracefully(self, mock_djstripe_event):
        """
        Test that handler gracefully handles case when order is not found.
        """
        # Setup - no order exists for this payment_intent_id
        payment_intent_id = "pi_nonexistent_123"
        mock_djstripe_event.data["object"]["id"] = payment_intent_id

        # Execute - should not raise exception
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.return_value = None
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # Verify service was called but no error raised
        mock_service.assert_called_once_with(
            payment_intent_id, captured=STRIPE_CAPTURED, metadata=None
        )

    def test_service_exception_propagates(self, mock_djstripe_event):
        """A processing error must PROPAGATE out of the receiver (G0231).

        The receiver runs inside dj-stripe's webhook atomic block; letting
        the error escape rolls back both the idempotency mark and the Event
        row so Stripe redelivers and reprocesses. Swallowing it would strand
        a charged order at PENDING with no redelivery.
        """
        # Setup — order must exist so the idempotency mark is written first,
        # exercising the strand-at-PENDING scenario the raise guards against.
        payment_intent_id = "pi_test_123456"
        OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )

        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.side_effect = Exception("Database error")

            with pytest.raises(Exception, match="Database error"):
                handle_stripe_payment_succeeded(
                    sender=None, event=mock_djstripe_event
                )

        mock_service.assert_called_once_with(
            payment_intent_id,
            captured=STRIPE_CAPTURED,
            metadata=None,
        )

    def test_extracts_payment_intent_id_correctly(self, mock_djstripe_event):
        """
        Test that payment_intent_id is correctly extracted from event data.
        """
        # Setup
        payment_intent_id = "pi_custom_789"
        mock_djstripe_event.data["object"]["id"] = payment_intent_id

        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        # Verify correct payment_intent_id was used
        mock_service.assert_called_once_with(
            payment_intent_id,
            captured=STRIPE_CAPTURED,
            metadata=None,
        )

    @pytest.mark.parametrize(
        "previous", [PaymentStatus.COMPLETED, PaymentStatus.CANCELED]
    )
    def test_an_event_that_changed_nothing_confirms_nothing(
        self, mock_djstripe_event, previous
    ):
        """A repeat, a stale event, or a charge on a canceled order: no
        history row, no "order confirmed" email, no live toast."""
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_test_123456",
            payment_status=previous,
        )
        with (
            patch(
                "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded",
                return_value=PaymentEventOutcome(
                    order, previous, applied=False
                ),
            ),
            patch(
                "order.webhooks.stripe.payments.tenant_celery.dispatch_on_commit"
            ) as dispatch,
        ):
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

        dispatch.assert_not_called()
        assert not OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        ).exists()


@pytest.mark.django_db
class TestHandleStripePaymentFailed:
    """
    Test suite for handle_stripe_payment_failed handler.
    """

    def test_failed_payment_calls_order_service(self, mock_failed_event):
        """
        Test that failed payment webhook calls PaymentSettlementService.handle_payment_failed.
        """
        # Setup
        payment_intent_id = "pi_test_failed_456"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        # Verify
        mock_service.assert_called_once_with(payment_intent_id)

    def test_failed_payment_logs_order_history(self, mock_failed_event):
        """
        Test that failed payment creates OrderHistory entry.
        """
        # Setup
        payment_intent_id = "pi_test_failed_456"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        initial_history_count = OrderHistory.objects.filter(order=order).count()

        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        # Verify OrderHistory was created
        history_entries = OrderHistory.objects.filter(order=order).order_by(
            "-created_at"
        )
        assert history_entries.count() == initial_history_count + 1

        latest_entry = history_entries.first()
        assert latest_entry.previous_value == {
            "payment_status": PaymentStatus.PENDING
        }
        assert latest_entry.new_value["payment_status"] == PaymentStatus.FAILED

    def test_handles_order_not_found_gracefully(self, mock_failed_event):
        """
        Test that handler gracefully handles case when order is not found.
        """
        # Setup - no order exists for this payment_intent_id
        payment_intent_id = "pi_nonexistent_failed"
        mock_failed_event.data["object"]["id"] = payment_intent_id

        # Execute - should not raise exception
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed"
        ) as mock_service:
            mock_service.return_value = None
            handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        # Verify service was called but no error raised
        mock_service.assert_called_once_with(payment_intent_id)

    def test_service_exception_propagates(self, mock_failed_event):
        """A processing error must PROPAGATE out of the receiver (G0231).

        This used to assert the opposite — that the handler swallowed the
        error — which is the behaviour that loses the event. The receiver
        runs inside dj-stripe's webhook atomic block: returning normally
        after a failure commits the Event row, and Stripe's redelivery
        early-returns on the existing event id, so nothing ever retries.
        Letting it escape rolls the Event row back instead.
        """
        payment_intent_id = "pi_test_failed_456"

        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed"
        ) as mock_service:
            mock_service.side_effect = Exception("Database error")

            with pytest.raises(Exception, match="Database error"):
                handle_stripe_payment_failed(
                    sender=None, event=mock_failed_event
                )

        mock_service.assert_called_once_with(payment_intent_id)

    def test_extracts_payment_intent_id_correctly(self, mock_failed_event):
        """
        Test that payment_intent_id is correctly extracted from event data.
        """
        # Setup
        payment_intent_id = "pi_custom_failed_999"
        mock_failed_event.data["object"]["id"] = payment_intent_id

        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
        )

        # Execute
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed"
        ) as mock_service:
            mock_service.return_value = _applied(order)
            handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        # Verify correct payment_intent_id was used
        mock_service.assert_called_once_with(payment_intent_id)

    def test_a_stale_failure_on_a_settled_payment_tells_no_one(
        self, mock_failed_event
    ):
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_test_failed_456",
            payment_status=PaymentStatus.COMPLETED,
        )
        with (
            patch(
                "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_failed",
                return_value=PaymentEventOutcome(
                    order, PaymentStatus.COMPLETED, applied=False
                ),
            ),
            patch(
                "order.webhooks.stripe.payments.tenant_celery.dispatch_on_commit"
            ) as dispatch,
        ):
            handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        dispatch.assert_not_called()
        assert not OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        ).exists()


@pytest.mark.django_db
class TestWebhookHandlerErrorHandling:
    """
    Test error handling and edge cases for webhook handlers.
    """

    def test_handles_missing_event_data(self):
        """
        Test that handler handles missing event data gracefully.
        """
        # Setup - event with missing data
        event = Mock(spec=Event)
        event.id = "evt_malformed"
        event.data = {}  # Missing 'object' key

        # Execute - should not raise exception
        with patch("order.webhooks.stripe.payments.logger") as mock_logger:
            handle_stripe_payment_succeeded(sender=None, event=event)

            # The handler logs via `logger.exception`, which on a real
            # Logger delegates to `.error(..., exc_info=True)` but on a
            # Mock does not — so assert the call that is actually made,
            # and that it carries the traceback.
            assert mock_logger.exception.called

    def test_handles_malformed_payment_intent_id(self, mock_djstripe_event):
        """
        Test that handler handles malformed payment_intent_id.
        """
        # Setup - event with None payment_intent_id
        mock_djstripe_event.data["object"]["id"] = None

        # Execute - should not raise: no order matches payment_id=None, so
        # the service returns None and the handler skips post-processing.
        with patch(
            "order.webhooks.stripe.payments.PaymentSettlementService.handle_payment_succeeded"
        ) as mock_service:
            mock_service.return_value = None
            handle_stripe_payment_succeeded(
                sender=None, event=mock_djstripe_event
            )

            # Verify service was called with None
            mock_service.assert_called_once_with(
                None, captured=STRIPE_CAPTURED, metadata=None
            )


@pytest.mark.django_db
class TestWebhookHandlerIntegration:
    """
    Integration tests for webhook handlers with real CheckoutService calls.

    These tests verify the complete flow without mocking CheckoutService.
    """

    def test_payment_succeeded_updates_order_status(self, mock_djstripe_event):
        """
        Test that successful payment updates order status to PROCESSING.
        """
        # Setup
        payment_intent_id = "pi_integration_test"
        mock_djstripe_event.data["object"]["id"] = payment_intent_id

        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )

        # Stripe collected what the order is for
        total = order.calculate_order_total_amount()
        mock_djstripe_event.data["object"]["amount_received"] = round(
            total.amount * 100
        )
        mock_djstripe_event.data["object"]["currency"] = "eur"

        # Execute
        handle_stripe_payment_succeeded(sender=None, event=mock_djstripe_event)

        # Verify
        order.refresh_from_db()
        assert order.status == OrderStatus.PROCESSING.value
        assert order.payment_status == PaymentStatus.COMPLETED.value

    def test_payment_failed_updates_payment_status(self, mock_failed_event):
        """
        Test that failed payment updates payment status to FAILED.
        """
        # Setup
        payment_intent_id = "pi_integration_failed"
        mock_failed_event.data["object"]["id"] = payment_intent_id

        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
        )

        # Execute
        handle_stripe_payment_failed(sender=None, event=mock_failed_event)

        # Verify
        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.FAILED.value
        # Status should remain PENDING (not changed on failure)
        assert order.status == OrderStatus.PENDING.value

    def test_multiple_events_for_same_order(self, mock_djstripe_event):
        """
        Test that multiple different events for same order are processed correctly.
        """
        # Setup
        payment_intent_id = "pi_multi_event_test"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )

        # First event
        event1 = Mock(spec=Event)
        event1.id = "evt_first"
        payment_intent = {
            "id": payment_intent_id,
            "amount_received": 5000,
            "currency": "eur",
        }
        event1.data = {"object": payment_intent}

        # Second event (different event_id)
        event2 = Mock(spec=Event)
        event2.id = "evt_second"
        event2.data = {"object": payment_intent}

        # Execute both events
        handle_stripe_payment_succeeded(sender=None, event=event1)
        handle_stripe_payment_succeeded(sender=None, event=event2)

        # Verify both events were processed (different event IDs)
        order.refresh_from_db()
        assert order.metadata.get("webhook_processed_evt_first") is True
        assert order.metadata.get("webhook_processed_evt_second") is True


@pytest.mark.django_db
class TestHandleStripeDisputeCreated:
    """Dispute handler must match the order by payment_intent (G0232)."""

    def _dispute_event(self, payment_intent_id):
        event = Mock(spec=Event)
        event.id = "evt_dispute_1"
        event.type = "charge.dispute.created"
        event.data = {
            "object": {
                "id": "dp_test_1",
                "charge": "ch_test_1",
                "payment_intent": payment_intent_id,
                "reason": "fraudulent",
            }
        }
        return event

    def test_dispute_flags_order_and_dispatches_email(self):
        """A dispute whose payment_intent matches an order's payment_id
        flags the order and dispatches the staff notification."""
        payment_intent_id = "pi_disputed_123"
        order = OrderFactory(
            num_order_items=0,
            payment_id=payment_intent_id,
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            metadata={},
        )

        with patch(
            "order.webhooks.stripe.disputes.send_dispute_notification_email.apply_async"
        ) as mock_email:
            handle_stripe_dispute_created(
                sender=None, event=self._dispute_event(payment_intent_id)
            )

        order.refresh_from_db()
        assert order.metadata.get("disputed") is True
        assert order.metadata.get("dispute_id") == "dp_test_1"
        mock_email.assert_called_once()
        assert mock_email.call_args.kwargs["args"] == [
            order.id,
            "dp_test_1",
            "stripe",
        ]
        assert "_schema_name" in mock_email.call_args.kwargs["headers"]

    def test_dispute_without_payment_intent_is_noop(self):
        """A dispute event carrying no payment_intent bails out — it never
        flags an order (previously it matched on charge id and always
        missed)."""
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_untouched_1",
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            metadata={},
        )
        event = self._dispute_event("")
        event.data["object"]["payment_intent"] = None

        with patch(
            "order.webhooks.stripe.disputes.send_dispute_notification_email.apply_async"
        ) as mock_email:
            handle_stripe_dispute_created(sender=None, event=event)

        order.refresh_from_db()
        assert "disputed" not in order.metadata
        mock_email.assert_not_called()


@pytest.mark.django_db
class TestHandleStripeCheckoutCompleted:
    """Tests for the hosted-Checkout fulfilment handler.

    Stripe's guidance is to fulfil hosted Checkout Sessions on
    ``checkout.session.completed`` (not ``payment_intent.succeeded``),
    so this handler must dispatch shipment creation itself and must not
    regress an already-settled order.
    """

    def _checkout_event(self, order_id, *, payment_status="paid"):
        # What Stripe collected must be what the order is for.
        collected = Order.objects.get(
            id=order_id
        ).calculate_order_total_amount()
        event = Mock(spec=Event)
        event.id = f"evt_cs_{order_id}"
        event.type = "checkout.session.completed"
        event.data = {
            "object": {
                "id": "cs_test_1",
                "payment_intent": "pi_cs_test_1",
                "payment_status": payment_status,
                "amount_total": round(collected.amount * 100),
                "currency": "eur",
                "metadata": {"order_id": str(order_id)},
            }
        }
        return event

    def test_unpaid_does_not_regress_a_settled_order(self):
        """Stripe retries a failed delivery for up to three days, long
        enough for auto_cancel_stuck_pending_orders to cancel the order
        first. A late "unpaid" must not put it back to awaiting payment,
        which would let the checkout endpoints open a fresh session for a
        cancelled order."""
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
            metadata={},
        )

        handle_stripe_checkout_completed(
            sender=None,
            event=self._checkout_event(order.id, payment_status="unpaid"),
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.CANCELED

    def test_unpaid_still_moves_an_unsettled_order_to_pending(self):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PROCESSING,
            pay_way=PayWayFactory.create_online_payment("stripe"),
            metadata={"stripe_checkout_session_id": "cs_test_1"},
        )

        handle_stripe_checkout_completed(
            sender=None,
            event=self._checkout_event(order.id, payment_status="unpaid"),
        )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING

    def test_processing_error_propagates(self):
        """A processing error must PROPAGATE out of this receiver (G0231).

        It runs inside dj-stripe's webhook atomic block. Swallowing the
        error let dj-stripe commit the Event row for a session the
        customer had already paid: the mutations roll back to their
        savepoint, Stripe's redelivery early-returns on the existing
        event id, and the charged order sits at PENDING until
        auto_cancel_stuck_pending_orders cancels it with no refund.
        """
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )

        with (
            patch(
                "shipping.services.ShippingService."
                "dispatch_create_shipment_task",
                side_effect=Exception("carrier adapter missing"),
            ),
            patch(
                "order.signals.handlers.send_order_confirmation_email.apply_async"
            ),
            pytest.raises(Exception, match="carrier adapter missing"),
        ):
            handle_stripe_checkout_completed(
                sender=None, event=self._checkout_event(order.id)
            )

    def test_malformed_payload_is_dropped_not_retried(self):
        """A redelivery carries the same bad body, so spinning on it is
        pointless — this one case is logged and dropped."""
        event = Mock(spec=Event)
        event.id = "evt_cs_bad"
        event.type = "checkout.session.completed"
        event.data = {}

        handle_stripe_checkout_completed(sender=None, event=event)

    def test_paid_checkout_dispatches_shipment(self):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )
        with (
            patch(
                "shipping.services.ShippingService."
                "dispatch_create_shipment_task"
            ) as mock_dispatch,
            patch(
                "order.signals.handlers.send_order_confirmation_email.apply_async"
            ),
        ):
            handle_stripe_checkout_completed(
                sender=None, event=self._checkout_event(order.id)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.status == OrderStatus.PROCESSING
        # The whole point of the fix: fulfilment happens on this event.
        mock_dispatch.assert_called_once()

    def test_settled_state_not_regressed_and_no_dispatch(self):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.REFUNDED,
            metadata={},
        )
        with patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ) as mock_dispatch:
            handle_stripe_checkout_completed(
                sender=None, event=self._checkout_event(order.id)
            )

        order.refresh_from_db()
        # A late checkout.session.completed must not un-refund the order
        # nor mint a shipment for it.
        assert order.payment_status == PaymentStatus.REFUNDED
        mock_dispatch.assert_not_called()
        # The idempotency flag is persisted even on the settled-guard
        # path, so a Stripe redelivery short-circuits at the top of the
        # handler instead of re-running the guard.
        assert (
            order.metadata.get(f"webhook_processed_evt_cs_{order.id}") is True
        )

    def test_canceled_order_records_payment_but_no_dispatch(self):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )
        with patch(
            "shipping.services.ShippingService.dispatch_create_shipment_task"
        ) as mock_dispatch:
            handle_stripe_checkout_completed(
                sender=None, event=self._checkout_event(order.id)
            )

        order.refresh_from_db()
        # Money is recorded for reconciliation, but a cancelled order is
        # never shipped.
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.status == OrderStatus.CANCELED
        assert "payments_after_cancel" in order.metadata
        mock_dispatch.assert_not_called()
