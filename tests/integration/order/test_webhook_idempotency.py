"""The mark that makes a Stripe event apply to an order once, and the
announcement of a refund a provider's webhook reported."""

from __future__ import annotations

import logging
from unittest.mock import Mock

import pytest
from djmoney.money import Money

from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.models import OrderHistory
from order.refunds.service import RefundService
from order.signals import order_refunded
from order.webhooks.idempotency import (
    already_processed,
    mark_processed,
    processed_key,
)
from tests.utils.payments import CAPTURED

pytestmark = pytest.mark.django_db

LOGGER = "order.webhooks.idempotency"


def _messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


class TestProcessedMark:
    def test_the_key_names_the_event(self):
        assert processed_key("evt_1") == "webhook_processed_evt_1"

    @pytest.mark.parametrize("metadata", [None, {}, {"other": True}])
    def test_an_order_without_the_mark_is_not_processed(self, metadata, caplog):
        order = OrderFactory(num_order_items=0, metadata=metadata)

        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert already_processed(order, "evt_1") is False

        assert _messages(caplog) == []

    @pytest.mark.parametrize("metadata", [None, {}])
    def test_marking_creates_the_metadata(self, metadata):
        order = OrderFactory(num_order_items=0, metadata=metadata)

        mark_processed(order, "evt_1")

        assert order.metadata == {"webhook_processed_evt_1": True}

    def test_marking_keeps_what_the_order_holds(self):
        order = OrderFactory(num_order_items=0, metadata={"disputed": True})

        mark_processed(order, "evt_1")

        assert order.metadata == {
            "disputed": True,
            "webhook_processed_evt_1": True,
        }

    def test_a_marked_order_is_processed_for_that_event_only(self, caplog):
        order = OrderFactory(num_order_items=0)
        mark_processed(order, "evt_1")

        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert already_processed(order, "evt_1") is True
            assert already_processed(order, "evt_2") is False

        assert _messages(caplog) == [
            f"Webhook evt_1 already processed for order {order.id}, skipping"
        ]

    def test_the_mark_survives_a_reload(self):
        order = OrderFactory(num_order_items=0)
        mark_processed(order, "evt_1")
        order.save(update_fields=["metadata"])

        order.refresh_from_db()

        assert already_processed(order, "evt_1") is True


class TestAnnounceReportedRefund:
    def _booked(self):
        order = OrderFactory(
            num_order_items=0,
            status=OrderStatus.DELIVERED,
            payment_status=PaymentStatus.COMPLETED,
        )
        charge = PaymentTransactionFactory(
            order=order, amount=CAPTURED, provider="stripe"
        )
        previous = order.payment_status
        row, created = RefundService.book_refund(
            order, charge=charge, amount=CAPTURED, reference="re_1"
        )
        assert created
        return order, row, previous

    def test_it_logs_the_payment_update_and_signals_once(self):
        order, row, previous = self._booked()
        received = Mock()
        order_refunded.connect(received, weak=False)
        try:
            RefundService.announce_reported_refund(
                order,
                previous_payment_status=previous,
                amount=CAPTURED,
                refund_row=row,
                details={"refund_id": "re_1", "provider": "stripe"},
            )
        finally:
            order_refunded.disconnect(received)

        received.assert_called_once()
        kwargs = received.call_args.kwargs
        assert kwargs["order"] == order
        assert kwargs["amount"] == CAPTURED
        assert kwargs["refund"] == row
        entry = OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        ).latest("id")
        assert entry.previous_value == {"payment_status": "COMPLETED"}
        assert entry.new_value == {
            "payment_status": str(order.payment_status),
            "refund_id": "re_1",
            "provider": "stripe",
        }

    def test_the_booked_refund_is_a_refund_row(self):
        _, row, _ = self._booked()

        assert row.kind == PaymentTransactionKind.REFUND
        assert row.amount == Money(CAPTURED.amount, CAPTURED.currency)
