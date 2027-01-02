"""A changed checkout supersedes its cart's unpaid orders (#694).

A shopper who goes back, changes something and orders again would
otherwise leave two unpaid online orders: both hold stock, and both have a
payment link that can be paid. The new order replaces the earlier one: a
shopper has at most one order they can still pay (an agent's aside,
``unpaid_orders_of_cart``).

The earlier order is canceled only once nobody can pay it, which only its
provider can say, and a provider is never called while a row is locked. So
a creation that finds an open payment takes three steps:

1. Under the cart lock, once nothing else refuses the new order, the
   earlier orders are judged (:func:`orders_to_replace`). One whose
   payment is still open ends the attempt with :class:`AnotherRoundError`:
   everything rolls back.
2. With nothing locked, every such payment is read, and only when nobody is
   paying any of them are they ended and read back (:func:`end_payments`),
   all inside one time limit. One that was paid, is being paid, or could
   not be read refuses the new order (``PaymentInProgressError``).
3. The creation runs again from the start. The earlier order is canceled
   (:func:`replace`) only if it still records the very payment step 2
   ended (``OpenPayment``): one opened meanwhile sends it back to step 2.

The new order is priced as if the ones it replaces did not exist
(``unpaid_orders.ReplaceableOrders``), and :func:`replace` gives back what
they hold in the same transaction, so nothing is spent twice. An order whose
answer is not due soon is not replaced and refuses nothing: the new order is
placed beside it (``unpaid_orders.left_alone``) and staff are told of both.

A process that dies between 2 and 3 leaves an unpaid order with no payable
link: the same checkout resumes it with a new link while its payment window
still fits one, any other one replaces it, and the sweep cancels it
otherwise.

A payment the bank was still deciding when its link was ended can land
after the cancel. It is booked on the canceled order and staff are told
to refund it (``PaymentReviewService.record_payment_after_cancel``).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from cart.models import Cart
from giftcard.services import GiftCardService
from loyalty.services import LoyaltyService
from order.enum.payment_standing import PaymentStanding
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import (
    OrderCancellationError,
    PaymentInProgressError,
    PaymentStatusUnavailableError,
    PaymentUnreadableError,
)
from order.inventory.stock import StockManager
from order.lifecycle.cancel import OrderCancellation
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments import payment as payment_module
from order.payments import payment_hold
from order.payments.call_budget import CallBudget
from order.payments.provider import (
    OpenPayment,
    PaymentProvider,
    PaymentReading,
)
from order.payments.service import PaymentSettlementService
from order.payments.unpaid_orders import left_alone, unpaid_orders_of_cart

logger = logging.getLogger(__name__)

#: How often one creation goes back to step 2 before it gives up. A second
#: time is needed only when another checkout of the same cart, or a new
#: link, committed in between.
MAX_ROUNDS = 3

#: How long all the provider calls of one creation may take together, while
#: its shopper waits (or staff, ``order.lifecycle.pay_way_change``). Out of
#: time is "could not be read".
PROVIDER_SECONDS = 20

#: Why the earlier order was canceled, as its cancellation records it.
REPLACED_REASON = "Replaced by a later checkout of the same cart"


class AnotherRoundError(Exception):
    """The creation has to run again, once the payments of the orders
    *to_end* were ended; with none, because the cart's orders changed while
    it was priced. Never leaves ``CheckoutService.create_order_from_cart``."""

    def __init__(self, to_end: list[int]) -> None:
        self.to_end = to_end
        super().__init__(f"orders {to_end} can still be paid")


@dataclass(frozen=True, slots=True)
class EarlierOrders:
    """The cart's unpaid orders, locked: the ones the new order replaces and
    the ones it is placed beside."""

    replaced: list[Order]
    left_alone: list[Order]


def _provider_class(order: Order) -> type[PaymentProvider] | None:
    if order.pay_way is None:
        return None
    return payment_module.get_payment_provider_class(
        order.pay_way.provider_code
    )


def _open_payment(order: Order) -> OpenPayment:
    return OpenPayment.of(order, _provider_class(order) or PaymentProvider)


def orders_to_replace(
    cart: Cart,
    *,
    ended: Mapping[int, OpenPayment],
    priced_without: frozenset[int],
) -> EarlierOrders:
    """The cart's unpaid orders, locked and judged. *ended* holds the
    payments :func:`end_payments` ended, by order; *priced_without* the
    orders the new one's quote was made without.

    Raises ``PaymentInProgressError`` when money was taken for one or is
    being taken, and :class:`AnotherRoundError` when one has a payment that
    is not in *ended*, or the orders to replace are not the ones the quote
    left out. Runs under the cart row lock, which every settlement, every
    creation and every change of a pay way takes first; the order's own lock
    holds off a cancel or a new payment link.
    """

    found = list(unpaid_orders_of_cart(cart).values_list("pk", flat=True))
    earlier = EarlierOrders(replaced=[], left_alone=[])
    for order in (
        Order.objects.filter(pk__in=found)
        .select_related("pay_way")
        .order_by("pk")
        .select_for_update(of=("self",))
    ):
        if order.status == OrderStatus.CANCELED:
            continue
        if order.payment_status in SETTLED_PAYMENT_STATUSES:
            raise PaymentInProgressError(f"order {order.pk} was paid")
        if order.status != OrderStatus.PENDING or left_alone(order):
            # Staff took it on meanwhile, or no answer is due soon.
            earlier.left_alone.append(order)
            continue
        if order.payment_status == PaymentStatus.PROCESSING:
            raise PaymentInProgressError(f"order {order.pk} is being paid")
        earlier.replaced.append(order)
    if {order.pk for order in earlier.replaced} != priced_without:
        raise AnotherRoundError([])
    still_open = [
        order.pk
        for order in earlier.replaced
        if (payment := _open_payment(order)).opened
        and ended.get(order.pk) != payment
    ]
    if still_open:
        raise AnotherRoundError(still_open)
    return earlier


def end_payments(
    order_ids: Collection[int], *, budget: CallBudget
) -> dict[int, OpenPayment]:
    """End the payments of the orders *order_ids* at their providers, and
    return the ones that were ended, by order: for a changed checkout the
    cart's earlier orders, for a changed pay way the order itself.

    Every payment is read before the first one is ended, so an order that
    was paid leaves the links of the others working. One the buyer
    submitted to a slow method is recorded, and nothing is ended: that order
    is left alone from now on, and its lines leave the cart.

    Raises ``PaymentInProgressError`` when a provider does not confirm that
    nobody can pay an order any more: it was paid, a payment is on its way,
    or the provider could not be read inside *budget*
    (``PaymentUnreadableError``). No order is canceled then. Nothing was
    ended either when that shows as the payments are read; when one of
    several could not be ended, those before it stay ended with their hold
    over, and the next try reads them as ended.

    Calls providers: never run it inside a transaction.
    """

    orders = list(
        Order.objects.select_related("pay_way")
        .filter(pk__in=order_ids)
        .order_by("pk")
    )
    seen = {order.pk: _open_payment(order) for order in orders}
    readings = {order.pk: _read(order, budget) for order in orders}
    if _slow_payment_recorded(readings, seen):
        return {}
    for order in orders:
        reading = readings[order.pk]
        if reading.standing == PaymentStanding.PAYABLE:
            reading = _end(order, reading, budget)
            if _slow_payment_recorded({order.pk: reading}, seen):
                return {}
            if reading.standing != PaymentStanding.ENDED:
                raise PaymentInProgressError(
                    f"the payment of order {order.pk} may still land"
                )
        _end_hold(order, seen[order.pk])
    return seen


def _slow_payment_recorded(
    readings: Mapping[int, PaymentReading], seen: Mapping[int, OpenPayment]
) -> bool:
    """Record each payment submitted to a slow method, for the session that
    was read (*seen*); True when there was one."""
    submitted = [
        order_id
        for order_id, reading in readings.items()
        if reading.standing == PaymentStanding.SUBMITTED
    ]
    for order_id in submitted:
        PaymentSettlementService.note_payment_submitted(
            order_id, session_id=seen[order_id].checkout_session
        )
    return bool(submitted)


def _provider(order: Order, budget: CallBudget) -> PaymentProvider | None:
    """The order's provider, or ``None`` when the store no longer holds its
    credentials."""
    provider_class = _provider_class(order)
    if provider_class is None:
        return None
    try:
        provider = provider_class()
    except ImproperlyConfigured:
        return None
    provider.budget = budget
    return provider


def _read(order: Order, budget: CallBudget) -> PaymentReading:
    """Where the order's payment stands. Raises ``PaymentInProgressError``
    when it was paid, is being paid or cannot be read."""
    if _provider_class(order) is None:
        # Nothing takes a payment for it, as the sweep judges it.
        return PaymentReading(PaymentStanding.ENDED)
    provider = _provider(order, budget)
    if provider is None:
        # Nobody can ask any more: its link ends by itself.
        reading = PaymentReading(
            PaymentStanding.ENDED
            if payment_hold.hold_ended(order)
            else PaymentStanding.IN_PROGRESS
        )
    else:
        try:
            reading = provider.read_payment(order)
        except PaymentStatusUnavailableError as e:
            raise PaymentUnreadableError(
                f"the payment of order {order.pk} could not be read"
            ) from e
    if reading.standing == PaymentStanding.IN_PROGRESS:
        raise PaymentInProgressError(
            f"the payment of order {order.pk} may still land"
        )
    return reading


def _end(
    order: Order, reading: PaymentReading, budget: CallBudget
) -> PaymentReading:
    provider = _provider(order, budget)
    if provider is None:
        return PaymentReading(PaymentStanding.IN_PROGRESS)
    try:
        return provider.end_payment(order, reading.payable)
    except PaymentStatusUnavailableError as e:
        raise PaymentUnreadableError(
            f"the payment of order {order.pk} could not be ended"
        ) from e


def _end_hold(order: Order, payment: OpenPayment) -> None:
    """The link stopped being payable now, not at the expiry it was opened
    with: a new one may be opened, and the hold ends here if the new order
    is not placed after all."""
    with transaction.atomic():
        locked = payment.lock_unchanged(
            order, _provider_class(order) or PaymentProvider
        )
        now = timezone.now()
        if (
            locked is not None
            and locked.payment_hold_expires_at is not None
            and locked.payment_hold_expires_at > now
        ):
            locked.payment_hold_expires_at = now
            locked.save(update_fields=["payment_hold_expires_at"])


def replace(orders: Collection[Order]) -> None:
    """Cancel the *orders* :func:`orders_to_replace` returned and give back
    what they hold, for the new order to take: their stock, and now rather
    than after the commit (``order_canceled``) the gift card money and the
    points, which the new order may spend. Both are given back once: the
    signal's tasks find nothing left.

    Inside the creation's transaction, with every product of theirs and of
    the cart locked. Silent to the customer, who was never told of an
    unpaid order.

    Raises ``OrderCancellationError`` when some of their stock did not come
    back. ``cancel_order`` logs that and cancels all the same, which is
    right for a cancel of its own; here the shopper would be sold the cart
    with the earlier units still gone, so the creation rolls back and the
    earlier orders stay as they were.
    """
    for order in orders:
        canceled, _refund = OrderCancellation.cancel_order(
            order,
            reason=REPLACED_REASON,
            refund_payment=False,
            customer_initiated=False,
        )
        GiftCardService.credit_refund(canceled)
        LoyaltyService.reverse_order_points(canceled.pk)
        if any(StockManager.units_held_by([canceled.pk]).values()):
            raise OrderCancellationError(
                canceled.pk, "its stock could not be restored"
            )


def note_earlier_orders(earlier: EarlierOrders, new_order: Order) -> None:
    """Tell staff what the new order replaced, and what it was placed
    beside: an earlier order that may still be paid, so that nobody pays
    for the same goods twice unnoticed."""
    for order in earlier.replaced:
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
    for order in earlier.left_alone:
        logger.warning(
            "Order %s was placed beside order %s of the same cart, whose "
            "payment is undecided",
            new_order.pk,
            order.pk,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"The customer placed order {new_order.pk} from the same "
                "cart while the payment of this one was undecided. Check "
                "that they do not pay for both."
            ),
        )
        OrderHistory.log_note(
            order=new_order,
            note=(
                f"Placed while the payment of order {order.pk}, from the "
                "same cart, was undecided. Check that the customer does "
                "not pay for both."
            ),
        )
