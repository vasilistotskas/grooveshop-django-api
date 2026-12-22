"""The unpaid online orders of a cart, and which of them the cart's next
checkout replaces (#694).

A shopper has at most one order they can still pay. The next checkout of
its cart resumes it or replaces it (``order.checkout.supersede``), so the
cart is priced as if it did not exist: the coupon it used, the gift card
money and the points it holds and the stock it took are the cart's again
(:class:`ReplaceableOrders`).

An order whose payment only time or a person can decide is left alone
(:func:`left_alone`): it is never canceled, everything it used stays used,
and the next checkout places its order beside it.
"""

from __future__ import annotations

from datetime import datetime
from functools import cached_property

from django.db.models import QuerySet

from cart.models import Cart
from order.enum.attribution import OrderSourceType
from order.enum.status import PaymentStatus
from order.inventory.stock import StockManager
from order.models.order import (
    AMOUNT_MISMATCH_FLAG,
    PAYMENT_SUBMITTED_KEY,
    Order,
)
from order.payments import payment_hold
from pay_way.models import PayWay

#: ``Order.metadata`` key of what recognises a repeat of the checkout an
#: online order was made by (``order.checkout.resume``).
FINGERPRINT_KEY = "checkout_fingerprint"


def unpaid_orders_of_cart(
    cart: Cart, *, pay_way: PayWay | None = None
) -> QuerySet[Order]:
    """The cart's orders that hold their stock for an online payment and
    are not an agent's. With ``pay_way``, those made with it.

    An agent's order is the gateway's: a repeat of it is answered by its
    agent checkout, a second one refused (#692), never handed to another
    caller of the same cart.
    """

    orders = (
        Order.objects.holding_stock_for_online_payment()
        .filter(
            metadata__contains={"cart_snapshot": {"cart_uuid": str(cart.uuid)}},
            metadata__has_key=FINGERPRINT_KEY,
        )
        .exclude(attribution__source_type=OrderSourceType.AGENT)
    )
    if pay_way is not None:
        orders = orders.filter(pay_way=pay_way)
    return orders


def payment_undecided(order: Order) -> bool:
    """Whether nothing was taken for the order yet: its payment is pending
    or failed, and no other amount arrived for it."""

    return (
        order.payment_status in {PaymentStatus.PENDING, PaymentStatus.FAILED}
        and AMOUNT_MISMATCH_FLAG not in order.metadata
    )


def left_alone(order: Order, now: datetime | None = None) -> bool:
    """Whether the next checkout of the cart leaves this unpaid *order* as
    it is, and places its own beside it.

    At once when a charge of another amount waits for the store's review,
    or the buyer submitted a payment that takes days (a bank debit). For
    any other, once the answer is overdue
    (``payment_hold.answer_overdue``): it can no longer be paid and the
    sweep did not decide it, or none runs, so no answer is due soon and
    waiting would block the cart with no end. The creation runs again when it judges an order
    otherwise than its quote did.
    """
    return (
        AMOUNT_MISMATCH_FLAG in order.metadata
        or PAYMENT_SUBMITTED_KEY in order.metadata
        or payment_hold.answer_overdue(order, now)
    )


class ReplaceableOrders:
    """The unpaid orders the next checkout of *cart* replaces, read once
    when first asked for. ``None`` for prices that belong to no cart."""

    def __init__(self, cart: Cart | None) -> None:
        self._cart = cart

    @cached_property
    def ids(self) -> frozenset[int]:
        if self._cart is None:
            return frozenset()
        return frozenset(
            order.pk
            for order in unpaid_orders_of_cart(self._cart)
            if not left_alone(order)
        )

    @cached_property
    def units(self) -> dict[int, int]:
        """Product id -> units they took out of the stock."""
        return StockManager.units_held_by(self.ids) if self.ids else {}
