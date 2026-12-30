"""The line a payment attempt leaves on its order's history: a card Stripe
refused, or a 3D Secure prompt.

Inside the hosted page of an open Checkout Session neither ends the payment:
the shopper may pay with the next card. So the line is a NOTE, which staff
read on the order and the customer is not shown, and writing it changes
nothing on the order: no ``payment_status``, no ``updated_at`` (which the
sweep of failed payments counts from), no message. It carries the event's id,
which is what makes a redelivered event leave no second line, and the facts,
which the order's page puts into words (``order.admin.payment_attempts``).
"""

from collections.abc import Mapping
from typing import Any

from order.enum.payment_attempt import NOTE_OF_ATTEMPT, PaymentAttempt
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.service import PaymentSettlementService
from order.webhooks.idempotency import already_processed


def locked_order(
    payment_intent_id: str, metadata: Mapping[str, str] | None
) -> Order | None:
    """The order the intent belongs to, by its ``payment_id`` or by the
    binding in the intent's *metadata*, locked. Call inside
    ``transaction.atomic``."""
    target = PaymentSettlementService.order_target_for_stripe_intent(
        payment_intent_id, metadata
    )
    if target is None:
        return None
    return Order.objects.select_for_update().filter(pk=target["pk"]).first()


def refusal(payment_intent: Mapping[str, Any]) -> dict[str, str | None]:
    """The line about a refused card: the payment and the refused charge, to
    find it in the Stripe dashboard, and Stripe's own code for the reason (the
    issuer's when it gave one). Nothing about the card."""
    error = payment_intent.get("last_payment_error") or {}
    charge = error.get("charge")
    reason = error.get("decline_code") or error.get("code")
    note = f"A payment attempt was refused - Payment ID: {payment_intent['id']}"
    if charge:
        note += f", charge: {charge}"
    if reason:
        note += f", reason: {reason}"
    return {
        "note": note,
        NOTE_OF_ATTEMPT: PaymentAttempt.REFUSED,
        "payment_id": payment_intent["id"],
        "charge": charge,
        "reason": reason,
    }


def prompt(payment_intent_id: str) -> dict[str, str | None]:
    """The line about a prompt the shopper has to answer."""
    return {
        "note": (
            "Payment requires additional action (3D Secure, etc.) - "
            f"Payment ID: {payment_intent_id}"
        ),
        NOTE_OF_ATTEMPT: PaymentAttempt.PROMPTED,
        "payment_id": payment_intent_id,
        "charge": None,
        "reason": None,
    }


def already_told(order: Order, event_id: str) -> bool:
    """Whether *event_id* left its line, or its mark, on the locked *order*
    before."""
    return (
        already_processed(order, event_id)
        or OrderHistory.objects.filter(
            order=order,
            change_type=OrderHistory.OrderHistoryChangeType.NOTE,
            new_value__stripe_event_id=event_id,
        ).exists()
    )


def tell(order: Order, event_id: str, line: dict[str, str | None]) -> None:
    """Write *line* on the locked *order*'s history, for *event_id*."""
    OrderHistory.log_note(order=order, stripe_event_id=event_id, **line)
