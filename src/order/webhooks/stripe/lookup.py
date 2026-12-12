"""Finding the order or gift card purchase a Stripe payment intent belongs to."""

from giftcard.models import GiftCardPurchase
from order.enum.payment_transaction import PaymentTransactionKind
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.stripe_provider import StripePaymentProvider


def _locked_order_for_stripe_intent(payment_intent_id: str) -> Order | None:
    """The order a Stripe PaymentIntent was paid for, locked.

    The ledger's CHARGE row (provider Stripe, reference the intent) names
    its order whichever intent ``Order.payment_id`` points at: an order
    paid twice keeps its FIRST intent there, so a refund, a failed refund or
    a dispute on the second would find nothing by ``payment_id``. An order
    whose payment has not been recorded yet (its ``payment_intent.succeeded``
    still in flight; ``payment_id`` is set when the intent is created) has no
    row, and is found by ``payment_id``, which is how the refund handler
    tells "not recorded yet, redeliver" from "not ours". Call inside
    ``transaction.atomic``.
    """
    order_id = (
        PaymentTransaction.objects.filter(
            kind=PaymentTransactionKind.CHARGE,
            provider=StripePaymentProvider.code,
            provider_reference=payment_intent_id,
        )
        .values_list("order_id", flat=True)
        .first()
    )
    orders = Order.objects.select_for_update()
    if order_id is not None:
        return orders.filter(pk=order_id).first()
    return orders.filter(payment_id=payment_intent_id).first()


def _gift_card_purchase_for_intent(payment_intent_id: str):
    """The gift-card purchase paid by this PaymentIntent (locked), or
    ``None``. A purchase is not an order: a refund or dispute of its payment
    has to reach the card, which the order lookups never find."""

    return (
        GiftCardPurchase.objects.select_for_update()
        .filter(payment_id=payment_intent_id)
        .first()
    )
