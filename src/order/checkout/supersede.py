"""A changed checkout supersedes its cart's unpaid orders (#694).

A shopper who goes back, changes something and orders again would
otherwise leave two unpaid online orders: both hold stock, and both have a
payment link that can be paid. The new order replaces the earlier one: a
cart has at most one unpaid online order (an agent's aside,
``unpaid_orders_of_cart``).

The earlier order is canceled only once nobody can pay it, which only its
provider can say, and a provider is never called while a row is locked. So
a creation that finds an open payment takes three steps:

1. Under the cart lock, once nothing else refuses the new order, the
   earlier orders are judged (:func:`orders_to_replace`). One whose
   payment is still open ends the attempt with
   :class:`EarlierPaymentOpenError`: everything rolls back.
2. With nothing locked, the payment is ended at the provider and read back
   (:func:`end_payment`). One that was paid, may still be, or could not be
   read refuses the new order (``PaymentInProgressError``).
3. The creation runs again from the start. The earlier order is canceled
   (:func:`replace`) only if it still records the very payment step 2
   ended (``OpenPayment``): one opened meanwhile sends it back to step 2.

A process that dies between 2 and 3 leaves an unpaid order with no payable
link: the same checkout resumes it with a new link, a changed one replaces
it, and the sweep cancels it otherwise.

A payment the bank was still deciding when its link was ended can land
after the cancel. It is booked on the canceled order and staff are told
to refund it (``PaymentReviewService.record_payment_after_cancel``).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from cart.models import Cart
from order.checkout.resume import payment_undecided, unpaid_orders_of_cart
from order.enum.status import OrderStatus
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments import payment as payment_module
from order.payments import payment_hold
from order.payments.provider import OpenPayment, PaymentProvider

logger = logging.getLogger(__name__)

#: How often one creation ends the payments it finds open before it gives
#: up. A second time is needed only when another checkout of the same cart,
#: or a new link, committed in between.
MAX_ROUNDS = 3

#: Why the earlier order was canceled, as its cancellation records it.
REPLACED_REASON = "Replaced by a later checkout of the same cart"


class EarlierPaymentOpenError(Exception):
    """The cart's earlier orders *order_ids* have a payment that was not
    ended yet. Never leaves ``CheckoutService.create_order_from_cart``."""

    def __init__(self, order_ids: list[int]) -> None:
        self.order_ids = order_ids
        super().__init__(f"orders {order_ids} can still be paid")


def _provider_class(order: Order) -> type[PaymentProvider] | None:
    if order.pay_way is None:
        return None
    return payment_module.get_payment_provider_class(
        order.pay_way.provider_code
    )


def _open_payment(order: Order) -> OpenPayment:
    return OpenPayment.of(order, _provider_class(order) or PaymentProvider)


def orders_to_replace(
    cart: Cart, *, ended: Mapping[int, OpenPayment]
) -> list[Order]:
    """The cart's unpaid orders the new one replaces, locked. *ended* holds
    the payments :func:`end_payment` ended, by order.

    Raises ``PaymentInProgressError`` when money was taken for one or is
    being taken, and :class:`EarlierPaymentOpenError` when one has a
    payment that is not in *ended*. Runs under the cart row lock, which
    every settlement and every creation takes first; the order's own lock
    holds off a cancel or a new payment link.
    """

    found = list(unpaid_orders_of_cart(cart).values_list("pk", flat=True))
    replaced: list[Order] = []
    still_open: list[int] = []
    for order in (
        Order.objects.filter(pk__in=found)
        .select_related("pay_way")
        .order_by("pk")
        .select_for_update(of=("self",))
    ):
        if order.status == OrderStatus.CANCELED:
            continue
        if not payment_undecided(order):
            raise PaymentInProgressError(
                f"order {order.pk} of the cart was paid or is being paid"
            )
        if order.status != OrderStatus.PENDING:
            # Staff took it on meanwhile: theirs to decide.
            continue
        payment = _open_payment(order)
        if payment.opened and ended.get(order.pk) != payment:
            still_open.append(order.pk)
        replaced.append(order)
    if still_open:
        raise EarlierPaymentOpenError(still_open)
    return replaced


def end_payment(order_id: int) -> OpenPayment | None:
    """End the payment of an earlier order at its provider, and return the
    payment that was ended; ``None`` for an order deleted meanwhile.

    Raises ``PaymentInProgressError`` when the provider does not confirm
    that nobody can pay it any more: it was paid, a payment is on its way,
    or the provider could not be read. The order is then left as it is.

    Calls the provider: never run it inside a transaction.
    """

    order = Order.objects.select_related("pay_way").filter(pk=order_id).first()
    if order is None:
        return None
    payment = _open_payment(order)
    if not _ended_at_provider(order):
        raise PaymentInProgressError(
            f"the payment of order {order_id} may still land"
        )
    with transaction.atomic():
        locked = payment.lock_unchanged(
            order, _provider_class(order) or PaymentProvider
        )
        # The link stopped being payable now, not at the expiry it was
        # opened with: a new one may be opened, and the hold ends here if
        # the new order is not placed after all.
        now = timezone.now()
        if (
            locked is not None
            and locked.payment_hold_expires_at is not None
            and locked.payment_hold_expires_at > now
        ):
            locked.payment_hold_expires_at = now
            locked.save(update_fields=["payment_hold_expires_at"])
    return payment


def _ended_at_provider(order: Order) -> bool:
    provider_class = _provider_class(order)
    if provider_class is None:
        # Nothing takes a payment for it, as the sweep judges it.
        return True
    try:
        provider = provider_class()
    except ImproperlyConfigured:
        # The store no longer holds the credentials: its link ends by itself.
        return payment_hold.hold_ended(order)
    try:
        return provider.end_payment(order)
    except PaymentStatusUnavailableError as e:
        raise PaymentInProgressError(
            f"the provider could not end the payment of order {order.pk}"
        ) from e


def replace(orders: Collection[Order]) -> None:
    """Cancel the *orders* :func:`orders_to_replace` returned: their stock
    goes back for the new order to take. Inside the creation's transaction,
    with every product of theirs and of the cart locked.

    Silent to the customer, who was never told of an unpaid order.
    """
    for order in orders:
        OrderLifecycleService.cancel_order(
            order,
            reason=REPLACED_REASON,
            refund_payment=False,
            customer_initiated=False,
        )


def note_replacement(orders: Collection[Order], new_order: Order) -> None:
    """Tell staff which order took the place of the canceled *orders*."""
    for order in orders:
        logger.info(
            "Order %s replaces unpaid order %s of the same cart",
            new_order.pk,
            order.pk,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Replaced by order {new_order.pk}: the customer changed "
                "the checkout and ordered again before paying."
            ),
        )
