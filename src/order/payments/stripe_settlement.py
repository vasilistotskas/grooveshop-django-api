"""Settling a paid Stripe Checkout Session: the code its
``checkout.session.completed`` webhook runs
(``order.webhooks.stripe.checkout.handle_stripe_checkout_completed``), and the code
that settles a session read back from Stripe when that webhook did not land
(``StripePaymentProvider.settle_landed_payment``).
"""

from __future__ import annotations

import logging

import stripe
from django.db import transaction
from djmoney.money import Money

from cart.models import Cart
from order.enum.landed_payment import LandedPayment
from order.enum.status import (
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import PaymentStatusUnavailableError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments import payment_hold
from order.payments.cart_clear import (
    lock_cart_for_order_id,
)
from order.payments.payment_poll import PaymentPollService
from order.payments.payment_review import PaymentReviewService
from order.payments.provider import money_from_minor_units
from order.payments.service import PaymentSettlementService
from order.payments.stripe_provider import StripePaymentProvider

logger = logging.getLogger(__name__)


def settle_paid_checkout_session(
    order: Order,
    *,
    session_id: str,
    payment_intent_id: str,
    captured: Money | None,
    cart: Cart | None,
) -> None:
    """Settle *order*, locked by the caller, for the paid Checkout Session
    *session_id*: book the charge, then mark the order paid unless it was
    canceled, paid by another intent, already settled, or paid another
    amount. Saves the order's ``metadata`` the caller filled, and clears
    the order's lines from *cart* inside the same transaction (#839).

    Then the order is confirmed whichever way it went: a session seen
    again (a redelivery, a read-back) confirms an order paid but not yet
    confirmed, and ``OrderLifecycleService.confirm`` leaves a confirmed,
    unpaid or canceled one as it is.
    """

    _settle_paid_checkout_session(
        order,
        session_id=session_id,
        payment_intent_id=payment_intent_id,
        captured=captured,
        cart=cart,
    )
    OrderLifecycleService.confirm(order)


def _settle_paid_checkout_session(
    order: Order,
    *,
    session_id: str,
    payment_intent_id: str,
    captured: Money | None,
    cart: Cart | None,
) -> None:

    # Booked whatever state the order is in; the ``payment_intent.succeeded``
    # event that follows records the same charge under the same key and
    # changes nothing. Stripe's guidance is to fulfil hosted Checkout
    # Sessions on ``checkout.session.completed`` (not on the intent's
    # event), so the shipment is requested here too: idempotent on the
    # shipment row.
    PaymentSettlementService.settle_paid(
        order,
        provider_code=StripePaymentProvider.code,
        payment_method="stripe",
        payment_id=payment_intent_id,
        captured=captured,
        cart=cart,
        history_details={
            "payment_id": payment_intent_id,
            "checkout_session_id": session_id,
        },
        metadata={
            "stripe_checkout_session_id": session_id,
            "stripe_payment_intent_id": payment_intent_id,
        },
    )


def settle_checkout_session(
    order_id: int,
    *,
    session_id: str,
    payment_intent_id: str,
    captured: Money,
) -> None:
    """:func:`settle_paid_checkout_session` for a session read back from
    Stripe, locking the cart before the order row as checkout does."""
    with transaction.atomic():
        cart = lock_cart_for_order_id(order_id)
        order = Order.objects.select_for_update().get(pk=order_id)
        if not order.metadata:
            order.metadata = {}
        settle_paid_checkout_session(
            order,
            session_id=session_id,
            payment_intent_id=payment_intent_id,
            captured=captured,
            cart=cart,
        )


def settle_landed_payment(order: Order) -> LandedPayment:
    """Settle what Stripe took for *order* whose webhook has not landed,
    and say what Stripe holds (``LandedPayment``).

    A succeeded PaymentIntent is settled as a poll settles one
    (``PaymentPollService.settle_polled_completion``: the
    ``payment_intent.succeeded`` handler and its announcement). Otherwise
    the hosted Checkout Session the order recorded is read: opening one
    cancels the order's open intent and leaves its ``payment_id``, so a
    canceled intent does not mean nothing was paid. A paid session is
    settled by its ``checkout.session.completed`` code
    (:func:`settle_checkout_session`). A complete session whose payment is
    still in flight (a delayed method) settled nothing yet and keeps the
    order (``UNSETTLED``) for its webhook; a payment taken that settled
    nothing is flagged for the store's review (:func:`_what_settled`).

    Raises ``PaymentStatusUnavailableError`` when Stripe could not be read.
    """
    provider = StripePaymentProvider()
    payment_id = order.payment_id or ""
    if payment_id.startswith("pi_"):
        try:
            intent = stripe.PaymentIntent.retrieve(
                payment_id, api_key=provider.api_key
            )
        except stripe.StripeError as e:
            logger.warning("PaymentIntent %s could not be read", payment_id)
            raise PaymentStatusUnavailableError(payment_id) from e
        if intent.status == "succeeded":
            received = money_from_minor_units(
                intent.amount_received, intent.currency
            )
            PaymentPollService.settle_polled_completion(
                order,
                payment_id,
                {
                    "amount": received.amount,
                    "currency": str(received.currency),
                },
            )
            return _what_settled(order, payment_id, received)

    session_id = provider.recorded_checkout_session(order.metadata or {})
    if not session_id:
        return LandedPayment.NONE
    try:
        session = stripe.checkout.Session.retrieve(
            session_id, api_key=provider.api_key, expand=["payment_intent"]
        )
    except stripe.StripeError as e:
        logger.warning("Checkout Session %s could not be read", session_id)
        raise PaymentStatusUnavailableError(session_id) from e
    if session.status != "complete":
        return LandedPayment.NONE
    intent = session.payment_intent
    intent_id = intent if isinstance(intent, str) else getattr(intent, "id", "")
    if session.payment_status != "paid" or not intent_id:
        if not StripePaymentProvider.session_payment_may_land(session):
            return LandedPayment.NONE
        logger.warning(
            "Checkout Session %s of order %s is complete and its payment "
            "is still in flight: the order is kept for its webhook",
            session_id,
            order.id,
        )
        PaymentSettlementService.note_payment_submitted(
            order.pk, session_id=session_id
        )
        return LandedPayment.UNSETTLED
    if session.amount_total is None or not session.currency:
        # A paid session states what it collected; one that does not is
        # an answer that could not be read.
        logger.warning("Checkout Session %s states no amount", session_id)
        raise PaymentStatusUnavailableError(session_id)
    captured = money_from_minor_units(session.amount_total, session.currency)
    settle_checkout_session(
        order.pk,
        session_id=session_id,
        payment_intent_id=intent_id,
        captured=captured,
    )
    return _what_settled(order, intent_id, captured)


def _what_settled(
    order: Order, payment_id: str, captured: Money
) -> LandedPayment:
    """``SETTLED`` once the payment Stripe took (*payment_id*, *captured*)
    left *order* paid or waiting for the store's review. One that settled
    nothing is flagged for that review (``PaymentReviewService.flag_payment_mismatch``,
    under the order's lock), never left for the next run to repeat."""

    order.refresh_from_db()
    if order.payment_status == PaymentStatus.COMPLETED or (
        payment_hold.awaits_payment_review(order)
    ):
        return LandedPayment.SETTLED
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if (
            locked.status == OrderStatus.PENDING
            and locked.payment_status != PaymentStatus.COMPLETED
        ):
            PaymentReviewService.flag_payment_mismatch(
                locked,
                payment_id=payment_id,
                provider=StripePaymentProvider.code,
                observed=captured,
                expected=locked.calculate_order_total_amount(),
            )
    return LandedPayment.SETTLED
