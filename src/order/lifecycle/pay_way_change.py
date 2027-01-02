"""Changing the pay way of a placed order: the one step that does it.

Staff change it when a card was declined or a customer asks for it. Nothing
else writes the pay way of a placed order (``docs/order/pay-way-change.md``
has the table of cases): the admin's form shows it read-only and its button
comes here, and no serializer, action or command takes one.

The change leaves the order as one that was placed with the new pay way, and
nobody can pay it the old way any more:

1. With nothing locked, the payment the order has open is read and ended at
   the provider of its OLD pay way, as a changed checkout ends one
   (``order.checkout.supersede.end_payments``). One that was made is settled
   here, as its webhook would, and the change is refused; so it is when one
   may still land or the provider cannot say.
2. Under the locks of the cart, the order and its shipments, in that order, the
   change is written only if the order still records what step 1 read
   (``OpenPayment``): a payment that landed, a link that was opened or a voucher
   that was asked for meanwhile refuses it. The cart's lock holds off a
   checkout of it, which would replace the order as one still to be paid.
3. In the same transaction, an order that waits for nothing online any more is
   confirmed (``OrderLifecycleService.confirm``) and its voucher is asked for,
   as when an order is placed.

What the order costs is a record and stays as it is: no pay way's fee is added
or taken off.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import override
from django_stubs_ext import StrOrPromise

from cart.models import Cart
from order.checkout import supersede
from order.enum.landed_payment import LandedPayment
from order.enum.status import (
    NOT_SHIPPED_STATUSES,
    PAYMENT_CLOSING_STATUSES,
    SETTLED_PAYMENT_STATUSES,
    PaymentStatus,
)
from order.exceptions import (
    PaymentInProgressError,
    PaymentStatusUnavailableError,
    PaymentUnreadableError,
    PayWayNotChangedError,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import (
    CART_LINES_TAKEN_KEY,
    PAYMENT_SUBMITTED_KEY,
    RETIRED_PAYMENTS_KEY,
    Order,
)
from order.payments import payment as payment_module
from order.payments import payment_hold, settlement
from order.payments.call_budget import CallBudget
from order.payments.cart_clear import (
    CartKeptMovingError,
    clear_locked_cart_for_order,
    lock_cart_for_order_id,
)
from order.payments.payment_events import publish_payment_status
from order.payments.payment_ledger import PaymentLedger
from order.payments.provider import OpenPayment, PaymentProvider
from order.payments.retired_payments import retired_payments
from order.payments.start import PaymentStartService
from order.payments.unpaid_orders import FINGERPRINT_KEY
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from pay_way.services import PayWayService
from shipping.enum import ShippingKind
from shipping.locks import lock_order_and_shipments
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

PAID = _(
    "The payment of this order is already recorded, so its payment method does "
    "not change any more."
)
MONEY_WENT_BACK = _(
    "The payment of this order went back to the customer, so nothing is due "
    "for it."
)
CLOSED = _("This order is closed, so its payment method does not change.")
OTHER_AMOUNT = _(
    "A payment that is not this order's total arrived for it, so its payment "
    "method does not change any more. Keep the order and settle the difference "
    "with the customer, or give the money back, cancel the order and ask the "
    "customer to place it again."
)
HAS_VOUCHER = _(
    "The order has a courier voucher, or one was just asked for, that collects "
    "what its payment method says now. Cancel the voucher first, then change "
    "the payment method."
)
NOTHING_FITS = _(
    "No other payment method of your store fits this order as it is now. The "
    "order's courier must take it, and an online payment needs a pending order "
    "without a voucher and with time left to pay."
)
NOT_OFFERED = _(
    "Nothing was changed: this payment method does not fit the order as it is "
    "now. Open the dialog again and choose one of those it shows."
)
CHANGED_MEANWHILE = _(
    "Nothing was changed: the order changed while its payment was being "
    "checked. Look at it as it is now and try again."
)
PAID_NOW = _(
    "Nothing was changed: the customer has paid this order online. The payment "
    "is recorded and the order goes on as paid."
)
MAY_STILL_PAY = _(
    "Nothing was changed: the customer may be paying online right now. Try "
    "again in a few minutes."
)
NOBODY_KNOWS_ITS_END = _(
    "The customer submitted an online payment that takes days to be confirmed, "
    "and your store cannot ask its provider any more how it ended, so the "
    "payment method does not change. Look for it in the provider's own "
    "dashboard. If nothing was paid, cancel the order and ask the customer to "
    "place it again."
)
TAKES_DAYS = _(
    "Nothing was changed: the customer submitted an online payment that takes "
    "days to be confirmed. The order waits for its result."
)
NO_ANSWER = _(
    "Nothing was changed: the payment provider did not answer, so it is not "
    "known whether the customer has paid. Try again in a few minutes."
)
NOBODY_TO_ASK = _(
    "Nothing was changed: the customer may still pay on the payment page they "
    "opened, and your store has no connection to its provider any more to end "
    "it. Try again after %(time)s, when the page no longer works."
)


@dataclass(frozen=True, slots=True)
class PayWayChange:
    """A change that was made: the order as written, and whether it was
    announced with it (to the customer and the store's team)."""

    order: Order
    pay_way: PayWay
    announced: bool


def why_not_changed(order: Order) -> StrOrPromise | None:
    """Why the pay way of *order* cannot be changed now, or ``None``. What its
    provider says of an open payment is asked only as it is changed."""
    if (why := _why_it_stays(order)) is not None:
        return why
    if offered_pay_ways(order):
        return None
    return HAS_VOUCHER if _only_its_voucher_keeps(order) else NOTHING_FITS


def _why_it_stays(order: Order) -> StrOrPromise | None:
    if order.payment_status == PaymentStatus.REFUNDED:
        return MONEY_WENT_BACK
    if (
        order.payment_status == PaymentStatus.CANCELED
        or order.status in PAYMENT_CLOSING_STATUSES
    ):
        return CLOSED
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        return PAID
    if (
        payment_hold.awaits_payment_review(order)
        or PaymentLedger.captured(order) > 0
    ):
        return OTHER_AMOUNT
    if PAYMENT_SUBMITTED_KEY in (order.metadata or {}):
        # It lands or fails in days, whatever became of its page.
        provider_class = _provider_of(order)
        if (
            provider_class is None
            or not provider_class.is_configured_for_tenant()
        ):
            return NOBODY_KNOWS_ITS_END
    return None


def _provider_of(order: Order) -> type[PaymentProvider] | None:
    """The provider *order* waits for its payment from, if it does."""
    if order.pay_way is None or not order.awaits_online_payment:
        return None
    return payment_module.get_payment_provider_class(
        order.pay_way.provider_code
    )


def offered_pay_ways(order: Order) -> list[PayWay]:
    """The pay ways that *order* can be changed to now.

    Once a voucher was made or asked for, only those with which the parcel is
    right as it is: no online one, because the voucher takes the order on to
    PROCESSING, where the customer cannot pay it and the sweep does not cancel
    it, and none that collects on delivery where the one of now does not, or
    the reverse.
    """
    fitting = _would_fit(order)
    if fitting and ShippingService.has_live_voucher(order):
        collects = _collects(order.pay_way)
        return [
            each
            for each in fitting
            if not is_online(each) and _collects(each) == collects
        ]
    return fitting


def _only_its_voucher_keeps(order: Order) -> list[PayWay]:
    """The pay ways *order* can be changed to once staff canceled its voucher.
    No online one: canceling it takes no order back to PENDING."""
    if not ShippingService.has_live_voucher(order):
        return []
    collects = _collects(order.pay_way)
    return [
        each
        for each in _would_fit(order)
        if not is_online(each) and _collects(each) != collects
    ]


def _would_fit(order: Order) -> list[PayWay]:
    """The pay ways *order* could be changed to if it had no voucher.

    Those its courier can perform (``supported_settlements``), one that is
    switched off at checkout included: staff agree with a customer on what
    shoppers are not offered. An online one only while the customer can still
    pay with it: later the order would be canceled as unpaid at the sweep's
    next run.
    """
    pay_ways = PayWay.objects.exclude(pk=order.pay_way_id)
    carrier = ShippingService.adapter_for_order(order)
    if carrier is not None:
        pay_ways = carrier.filter_pay_ways(
            pay_ways, kind=ShippingKind(order.shipping_kind)
        )
    return [
        pay_way
        for pay_way in pay_ways.order_by("sort_order", "pk")
        if not is_online(pay_way) or _can_be_paid_online(order, pay_way)
    ]


def is_online(pay_way: PayWay) -> bool:
    return PaySettlement(pay_way.settlement) == PaySettlement.ONLINE


def _collects(pay_way: PayWay | None) -> bool:
    return pay_way is not None and pay_way.is_collected_on_delivery


def _can_be_paid_online(order: Order, pay_way: PayWay) -> bool:
    """Whether the customer could open a payment page for *order* with
    *pay_way* (``PaymentStartService.hosted_checkout_provider``)."""
    provider_class = payment_module.get_payment_provider_class(
        pay_way.provider_code
    )
    return (
        provider_class is not None
        and provider_class.supports_hosted_checkout
        and PayWayService.is_provider_configured(pay_way.provider_code)
        and PaymentStartService.refusal(order) is None
        and not payment_hold.window_closed(
            order, provider_class.min_hosted_session
        )
    )


def change_pay_way(order_id: int, pay_way_id: int, *, by: str) -> PayWayChange:
    """Change the pay way of the order to *pay_way_id*, asked for by the staff
    member *by*, or raise ``PayWayNotChangedError`` and leave it as it is.

    Calls the provider of the old pay way: never run it inside a transaction.
    """
    order = Order.objects.select_related("pay_way").get(pk=order_id)
    _fitting(order, pay_way_id)
    reads, seen = _end_open_payment(order)
    try:
        with transaction.atomic():
            cart = lock_cart_for_order_id(order.pk)
            locked = seen.lock_unchanged(order, reads)
            if locked is None:
                order.refresh_from_db()
                raise PayWayNotChangedError(
                    _why_it_stays(order) or CHANGED_MEANWHILE
                )
            lock_order_and_shipments(order.pk)
            change = _write(
                locked, _fitting(locked, pay_way_id), cart=cart, by=by
            )
    except CartKeptMovingError as e:
        raise PayWayNotChangedError(CHANGED_MEANWHILE) from e
    logger.info(
        "Order %s: pay way changed from %s to %s",
        order.pk,
        order.pay_way_id,
        pay_way_id,
    )
    return change


def _fitting(order: Order, pay_way_id: int) -> PayWay:
    """The pay way ``pay_way_id``, if *order* can be changed to it."""
    if (why := _why_it_stays(order)) is not None:
        raise PayWayNotChangedError(why)
    for pay_way in offered_pay_ways(order):
        if pay_way.pk == pay_way_id:
            return pay_way
    only_its_voucher = pay_way_id in {
        each.pk for each in _only_its_voucher_keeps(order)
    }
    raise PayWayNotChangedError(
        HAS_VOUCHER if only_its_voucher else NOT_OFFERED
    )


def _end_open_payment(
    order: Order,
) -> tuple[type[PaymentProvider], OpenPayment]:
    """End what the customer could still pay *order* with, and answer what the
    order recorded then, with the provider class that reads it. Raises
    ``PayWayNotChangedError`` unless nobody can pay it any more."""
    provider_class = _provider_of(order)
    reads = provider_class or PaymentProvider
    seen = OpenPayment.of(order, reads)
    if provider_class is None:
        # A page opened before the pay way was deleted, or taken off the order
        # without this step, works until its own expiry.
        if (
            order.payment_hold_expires_at is not None
            and not payment_hold.hold_ended(order)
        ):
            raise PayWayNotChangedError(_nobody_to_ask(order))
        return reads, seen
    if not seen.opened:
        return reads, seen
    try:
        ended = supersede.end_payments(
            [order.pk], budget=CallBudget(supersede.PROVIDER_SECONDS)
        )
    except PaymentUnreadableError as e:
        raise PayWayNotChangedError(NO_ANSWER) from e
    except PaymentInProgressError as e:
        raise PayWayNotChangedError(
            _what_landed(order, provider_class.code)
        ) from e
    if order.pk not in ended:
        raise PayWayNotChangedError(TAKES_DAYS)
    return reads, seen


def _what_landed(order: Order, provider_code: str) -> StrOrPromise:
    """What staff are told of a payment that was made or may still be: one the
    provider took is settled now, whether or not its webhook comes."""
    try:
        landed = settlement.settle_landed_payment(order, provider_code)
    except ImproperlyConfigured:
        return _nobody_to_ask(order)
    except PaymentStatusUnavailableError:
        return NO_ANSWER
    if landed == LandedPayment.UNSETTLED:
        return TAKES_DAYS
    if landed == LandedPayment.NONE:
        return MAY_STILL_PAY
    order.refresh_from_db()
    return PAID_NOW if order.is_paid else OTHER_AMOUNT


def _nobody_to_ask(order: Order) -> StrOrPromise:
    ends = payment_hold.hold_ends(order) + payment_hold.grace_window()
    return NOBODY_TO_ASK % {
        "time": date_format(timezone.localtime(ends), "SHORT_DATETIME_FORMAT")
    }


def _write(
    order: Order, pay_way: PayWay, *, cart: Cart | None, by: str
) -> PayWayChange:
    """Give *order* the *pay_way* and what an order placed with it has. Every
    row it touches is held locked."""
    online = is_online(pay_way)
    waited = order.awaits_online_payment
    told = order.confirmed_at is not None
    with override("en"):
        note = (
            f"Payment method changed from {order.pay_way or 'none'} to "
            f"{pay_way} by {by}."
        )
    if waited and order.payment_id:
        note += f" The payment ended for it: {order.payment_id}."

    metadata = {
        **(order.metadata or {}),
        "payment_type": pay_way.settlement,
        RETIRED_PAYMENTS_KEY: retired_payments(order),
    }
    metadata.pop(PAYMENT_SUBMITTED_KEY, None)
    if not online:
        if not told:
            clear_locked_cart_for_order(order, cart)
        # It is no longer the order a repeated checkout resumes or replaces.
        metadata.pop(FINGERPRINT_KEY, None)
    if told or not online:
        # The cart holds none of its lines: a payment takes none out of it.
        metadata[CART_LINES_TAKEN_KEY] = True
    order.metadata = metadata
    order.pay_way = pay_way
    # Nothing was tried with the new one yet.
    order.payment_status = PaymentStatus.PENDING
    order.payment_id = None if online else order.offline_payment_id
    order.payment_hold_expires_at = (
        payment_hold.deadline(order) if online else None
    )
    order.save(
        update_fields=[
            "metadata",
            "pay_way",
            "payment_status",
            "payment_id",
            "payment_hold_expires_at",
        ]
    )
    ShippingService.follow_pay_way(order)
    OrderHistory.log_note(order=order, note=note)
    announced = OrderLifecycleService.confirm(order)
    if (
        not online
        and (waited or announced)
        and order.status in NOT_SHIPPED_STATUSES
    ):
        ShippingService.dispatch_create_shipment_task(order)
    publish_payment_status(order)
    return PayWayChange(order=order, pay_way=pay_way, announced=announced)
