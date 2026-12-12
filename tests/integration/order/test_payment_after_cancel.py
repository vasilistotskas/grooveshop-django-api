"""A confirmed charge on a CANCELED order is booked and escalated.

Since 2026-09-18 ``Order.save`` settles an unpaid order's payment to
CANCELED on the cancel transition, so a canceled order ALWAYS carries a
settled ``payment_status``. Every payment-success handler checked that
settled state first and dropped the event with a WARNING — which made
their "payment after cancel" branches unreachable for exactly the orders
they exist for: the shopper who pays on a stale tab after the 24-hour
auto-cancel. The money was taken, the order stayed dead and nobody was
told.

The fixtures below are the REAL shape (CANCELED / CANCELED), which the
older tests never used (they built CANCELED / PENDING, a combination
``save`` no longer produces).
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from djmoney.money import Money
from djstripe.models import Event

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.history import OrderHistory
from order.payments.payment_review import PaymentReviewService
from order.payments.service import PaymentSettlementService
from order.payments.viva_settlement import handle_payment_created
from order.tasks.email import alert_payment_after_cancel_task
from order.webhooks.stripe.checkout import handle_stripe_checkout_completed
from product.factories.product import ProductFactory
from tests.utils.payments import CAPTURED
from tests.utils.settlement import locked_cart
from tests.utils.viva import verified_payment

pytestmark = pytest.mark.django_db


def _canceled_order(**extra):
    return OrderFactory(
        status=OrderStatus.CANCELED,
        payment_status=PaymentStatus.CANCELED,
        num_order_items=0,
        **extra,
    )


def _priced_for_the_capture(order):
    """An order whose total is what the provider captures (``CAPTURED``): a
    capture above the total is an overcharge, a separate alert."""
    order.items.create(
        product=ProductFactory(stock=5, num_images=0, num_reviews=0),
        price=CAPTURED,
        quantity=1,
    )
    type(order).objects.filter(pk=order.pk).update(
        shipping_price=Money(0, "EUR"),
        payment_method_fee=Money(0, "EUR"),
        discount_amount=Money(0, "EUR"),
        loyalty_discount=Money(0, "EUR"),
        gift_card_amount=Money(0, "EUR"),
    )
    order.refresh_from_db()
    return order


def _notes(order):
    return [
        h.new_value["note"]
        for h in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


class TestVivaChargeOnACanceledOrder:
    @staticmethod
    def _verified(order):
        return patch(
            "order.payments.viva_settlement.verify_transaction",
            return_value=(
                PaymentStatus.COMPLETED,
                verified_payment(order, "OC9"),
            ),
        )

    def test_books_the_money_alerts_and_ships_nothing(self):
        order = _canceled_order(metadata={"viva_order_codes": ["OC9"]})

        with (
            self._verified(order),
            patch(
                "shipping.services.ShippingService.dispatch_create_shipment_task"
            ) as dispatch,
            patch("order.signals.handlers.dispatch_on_commit") as queued,
        ):
            outcome = handle_payment_created(
                order, {"StatusId": "F"}, "viva_txn_9", cart=locked_cart(order)
            )

        assert outcome is None  # processed, not skipped
        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.payment_id == "viva_txn_9"
        assert order.payment_method == "viva_wallet"
        [record] = order.metadata["payments_after_cancel"]
        assert record["payment_id"] == "viva_txn_9"
        assert record["payment_method"] == "viva_wallet"
        assert order.metadata["viva_transaction_id"] == "viva_txn_9"
        # The ops alert is queued for after the commit; no "we received your
        # order" email goes for a canceled order.
        queued.assert_called_once_with(
            alert_payment_after_cancel_task,
            kwargs={
                "order_id": order.id,
                "payment_id": "viva_txn_9",
                "payment_method": "viva_wallet",
            },
        )
        assert any("after the order was canceled" in n for n in _notes(order))
        dispatch.assert_not_called()

    def test_a_redelivered_event_does_not_alert_twice(self):
        order = _canceled_order(metadata={"viva_order_codes": ["OC9"]})

        with (
            self._verified(order),
            patch("emails.send.send_email") as alert,
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "viva_txn_9", cart=locked_cart(order)
            )
            order.refresh_from_db()
            handle_payment_created(
                order, {"StatusId": "F"}, "viva_txn_9", cart=locked_cart(order)
            )

        alert.assert_called_once()

    def test_an_earlier_charge_redelivered_after_a_later_one_is_not_booked_again(
        self,
    ):
        """Two charges on one canceled order (a second payment link, a retry):
        the first one's redelivery, after the second, books nothing, notes
        nothing and pages nobody, and the order keeps the latest payment
        and what the caller stamped."""
        order = _canceled_order(metadata={})

        with patch("order.signals.handlers.dispatch_on_commit") as queued:
            for delivery, payment_id in enumerate(("txn_a", "txn_b", "txn_a")):
                order.refresh_from_db()
                # A caller stamps its own mark, one per delivery, before it
                # settles.
                order.metadata[f"webhook_processed_{delivery}"] = True
                PaymentReviewService.record_payment_after_cancel(
                    order, payment_id=payment_id, payment_method="viva_wallet"
                )

        order.refresh_from_db()
        # The redelivery's own mark, stamped on the early-return path.
        assert order.metadata["webhook_processed_2"] is True
        assert order.payment_id == "txn_b"
        assert [
            entry["payment_id"]
            for entry in order.metadata["payments_after_cancel"]
        ] == ["txn_a", "txn_b"]
        assert sorted(
            n.split()[1]
            for n in _notes(order)
            if "after the order was canceled" in n
        ) == ["txn_a", "txn_b"]
        assert [
            c.kwargs["kwargs"]["payment_id"] for c in queued.call_args_list
        ] == [
            "txn_a",
            "txn_b",
        ]

    def test_a_refunded_canceled_order_still_ignores_a_stale_success(self):
        """The money already went back: a late success event is stale and
        must not flip the order to paid or page anybody."""
        order = OrderFactory(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.REFUNDED,
            num_order_items=0,
            metadata={"viva_order_codes": ["OC9"]},
        )

        with (
            self._verified(order),
            patch("emails.send.send_email") as alert,
        ):
            handle_payment_created(
                order, {"StatusId": "F"}, "viva_txn_9", cart=locked_cart(order)
            )

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.REFUNDED
        assert "payments_after_cancel" not in order.metadata
        alert.assert_not_called()


class TestStripeChargeOnACanceledOrder:
    def test_payment_intent_success_is_booked_and_alerted(self):
        order = _priced_for_the_capture(
            _canceled_order(payment_id="pi_after_cancel")
        )

        with (
            patch("emails.send.send_email") as alert,
            patch(
                "shipping.services.ShippingService.dispatch_create_shipment_task"
            ) as dispatch,
        ):
            PaymentSettlementService.handle_payment_succeeded(
                "pi_after_cancel", captured=CAPTURED
            )

        order.refresh_from_db()
        assert order.status == OrderStatus.CANCELED
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.metadata["payments_after_cancel"][-1]["payment_id"] == (
            "pi_after_cancel"
        )
        alert.assert_called_once()
        dispatch.assert_not_called()

    def test_checkout_session_is_booked_and_alerted(self):
        order = _priced_for_the_capture(_canceled_order(metadata={}))
        event = Mock(spec=Event)
        event.id = f"evt_cs_{order.id}"
        event.type = "checkout.session.completed"
        event.data = {
            "object": {
                "id": "cs_after_cancel",
                "payment_intent": "pi_cs_after_cancel",
                "payment_status": "paid",
                "amount_total": 5000,
                "currency": "eur",
                "metadata": {"order_id": str(order.id)},
            }
        }

        with (
            patch("emails.send.send_email") as alert,
            patch(
                "shipping.services.ShippingService.dispatch_create_shipment_task"
            ) as dispatch,
        ):
            handle_stripe_checkout_completed(sender=None, event=event)

        order.refresh_from_db()
        assert order.payment_status == PaymentStatus.COMPLETED
        assert order.metadata["payments_after_cancel"][-1]["payment_id"] == (
            "pi_cs_after_cancel"
        )
        assert order.metadata[f"webhook_processed_evt_cs_{order.id}"] is True
        alert.assert_called_once()
        dispatch.assert_not_called()
