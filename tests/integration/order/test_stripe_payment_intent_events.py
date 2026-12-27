"""Integration tests for Stripe ``payment_intent.payment_failed`` and
``payment_intent.requires_action`` webhooks before and after the order
knows its PaymentIntent id.

During a hosted Checkout Session, Stripe fires ``requires_action`` (3DS)
and ``payment_failed`` (refused card) before ``checkout.session.completed``
writes ``Order.payment_id``. The PaymentIntent carries the server-set
binding metadata (``order.payments.payment_binding``), so both handlers
must resolve the order by that metadata, record the attempt in
``OrderHistory``, log at INFO when the order is already in a state where
nothing follows, and keep logging ERROR when the event names no order of
this store.
"""

from __future__ import annotations

import logging
from unittest.mock import Mock
from uuid import uuid4

import pytest
from djstripe.models import Event

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models import OrderHistory
from order.payments.payment_binding import PaymentPurpose, binding_metadata
from order.webhooks.stripe.payments import (
    handle_stripe_payment_failed,
    handle_stripe_payment_requires_action,
)

pytestmark = pytest.mark.django_db


def _pi_event(
    *,
    event_id: str,
    event_type: str,
    payment_intent_id: str,
    metadata: dict[str, str] | None = None,
) -> Mock:
    event = Mock(spec=Event)
    event.id = event_id
    event.type = event_type
    event.livemode = False
    obj: dict[str, object] = {"id": payment_intent_id}
    if metadata is not None:
        obj["metadata"] = metadata
    event.data = {"object": obj}
    return event


class TestStripePaymentFailedBeforeAndAfterIntentKnown:
    def test_before_intent_known_finds_order_by_metadata_without_error(
        self, caplog
    ):
        order = OrderFactory(
            num_order_items=0,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_fail_before_1",
            event_type="payment_intent.payment_failed",
            payment_intent_id="pi_refused_before_1",
            metadata=binding_metadata(PaymentPurpose.ORDER, order.uuid),
        )

        caplog.clear()
        with caplog.at_level(logging.INFO):
            handle_stripe_payment_failed(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.FAILED
        assert order.status == OrderStatus.PENDING
        assert order.payment_id == ""
        assert order.metadata.get("webhook_processed_evt_fail_before_1") is True

        entry = OrderHistory.objects.get(order=order, change_type="PAYMENT")
        assert entry.previous_value == {
            "payment_status": PaymentStatus.PENDING.value
        }
        assert entry.new_value == {
            "payment_status": PaymentStatus.FAILED.value,
            "payment_id": "pi_refused_before_1",
        }
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_after_intent_known_finds_order_by_payment_id(self, caplog):
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_refused_after_1",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PENDING,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_fail_after_1",
            event_type="payment_intent.payment_failed",
            payment_intent_id="pi_refused_after_1",
            metadata={},
        )

        caplog.clear()
        with caplog.at_level(logging.INFO):
            handle_stripe_payment_failed(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.FAILED
        assert order.metadata.get("webhook_processed_evt_fail_after_1") is True

        entry = OrderHistory.objects.get(order=order, change_type="PAYMENT")
        assert entry.new_value == {
            "payment_status": PaymentStatus.FAILED.value,
            "payment_id": "pi_refused_after_1",
        }
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize("via_metadata", [True, False])
    def test_settled_order_logs_info_and_leaves_order_unchanged(
        self, caplog, via_metadata
    ):
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_paid_other" if via_metadata else "pi_fail_settled",
            status=OrderStatus.PROCESSING,
            payment_status=PaymentStatus.COMPLETED,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_fail_settled_1",
            event_type="payment_intent.payment_failed",
            payment_intent_id="pi_fail_settled",
            metadata=(
                binding_metadata(PaymentPurpose.ORDER, order.uuid)
                if via_metadata
                else {}
            ),
        )

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="order.payments.service"):
            handle_stripe_payment_failed(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert not OrderHistory.objects.filter(
            order=order, change_type="PAYMENT"
        ).exists()
        stale_records = [
            r
            for r in caplog.records
            if "Ignoring stale payment_failed" in r.message
        ]
        assert [r.levelno for r in stale_records] == [logging.INFO]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            {},
            binding_metadata(PaymentPurpose.ORDER, uuid4()),
            {
                **binding_metadata(PaymentPurpose.GIFT_CARD, uuid4()),
            },
        ],
    )
    def test_unknown_order_logs_error(self, caplog, metadata):
        event = _pi_event(
            event_id="evt_fail_unknown_1",
            event_type="payment_intent.payment_failed",
            payment_intent_id="pi_unknown_fail_1",
            metadata=metadata,
        )

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="order.payments.service"):
            handle_stripe_payment_failed(sender=None, event=event)

        error_records = [
            r
            for r in caplog.records
            if "Order not found for payment_intent" in r.message
        ]
        assert [r.levelno for r in error_records] == [logging.ERROR]


class TestStripePaymentRequiresActionBeforeAndAfterIntentKnown:
    def test_before_intent_known_finds_order_by_metadata_without_error(
        self, caplog
    ):
        order = OrderFactory(
            num_order_items=0,
            payment_id="",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PROCESSING,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_3ds_before_1",
            event_type="payment_intent.requires_action",
            payment_intent_id="pi_3ds_before_1",
            metadata=binding_metadata(PaymentPurpose.ORDER, order.uuid),
        )

        note_count_before = OrderHistory.objects.filter(
            order=order, change_type="NOTE"
        ).count()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            handle_stripe_payment_requires_action(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert order.payment_id == ""
        assert order.metadata.get("webhook_processed_evt_3ds_before_1") is True

        notes = OrderHistory.objects.filter(
            order=order, change_type="NOTE"
        ).order_by("-id")
        assert notes.count() == note_count_before + 1
        assert "pi_3ds_before_1" in notes.first().new_value["note"]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_after_intent_known_finds_order_by_payment_id(self, caplog):
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_3ds_after_1",
            status=OrderStatus.PENDING,
            payment_status=PaymentStatus.PROCESSING,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_3ds_after_1",
            event_type="payment_intent.requires_action",
            payment_intent_id="pi_3ds_after_1",
            metadata={},
        )

        note_count_before = OrderHistory.objects.filter(
            order=order, change_type="NOTE"
        ).count()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            handle_stripe_payment_requires_action(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.PENDING
        assert order.metadata.get("webhook_processed_evt_3ds_after_1") is True

        notes = OrderHistory.objects.filter(
            order=order, change_type="NOTE"
        ).order_by("-id")
        assert notes.count() == note_count_before + 1
        assert "pi_3ds_after_1" in notes.first().new_value["note"]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize(
        "payment_status",
        [
            PaymentStatus.COMPLETED,
            PaymentStatus.FAILED,
            PaymentStatus.REFUNDED,
            PaymentStatus.CANCELED,
        ],
    )
    @pytest.mark.parametrize("via_metadata", [True, False])
    def test_order_in_non_actionable_state_logs_info_and_leaves_unchanged(
        self, caplog, payment_status, via_metadata
    ):
        order = OrderFactory(
            num_order_items=0,
            payment_id="pi_other_3ds" if via_metadata else "pi_3ds_ignored",
            status=OrderStatus.PROCESSING,
            payment_status=payment_status,
            metadata={},
        )
        event = _pi_event(
            event_id="evt_3ds_ignored_1",
            event_type="payment_intent.requires_action",
            payment_intent_id="pi_3ds_ignored",
            metadata=(
                binding_metadata(PaymentPurpose.ORDER, order.uuid)
                if via_metadata
                else {}
            ),
        )

        note_count_before = OrderHistory.objects.filter(
            order=order, change_type="NOTE"
        ).count()
        caplog.clear()
        with caplog.at_level(
            logging.INFO, logger="order.webhooks.stripe.payments"
        ):
            handle_stripe_payment_requires_action(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == payment_status
        assert (
            OrderHistory.objects.filter(order=order, change_type="NOTE").count()
            == note_count_before
        )
        ignored_records = [
            r for r in caplog.records if "requires_action ignored" in r.message
        ]
        assert [r.levelno for r in ignored_records] == [logging.INFO]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            {},
            binding_metadata(PaymentPurpose.ORDER, uuid4()),
            {
                **binding_metadata(PaymentPurpose.GIFT_CARD, uuid4()),
            },
        ],
    )
    def test_unknown_order_logs_error(self, caplog, metadata):
        event = _pi_event(
            event_id="evt_3ds_unknown_1",
            event_type="payment_intent.requires_action",
            payment_intent_id="pi_unknown_3ds_1",
            metadata=metadata,
        )

        caplog.clear()
        with caplog.at_level(
            logging.INFO, logger="order.webhooks.stripe.payments"
        ):
            handle_stripe_payment_requires_action(sender=None, event=event)

        error_records = [
            r
            for r in caplog.records
            if "Order not found for payment_intent" in r.message
        ]
        assert [r.levelno for r in error_records] == [logging.ERROR]
