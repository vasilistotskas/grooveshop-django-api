"""What a courier's report on a parcel does to its order: the one path of
every courier.

A report moves the order only while the order follows that parcel
(:func:`order_follows`). Once staff wrote another parcel's number on it, the
first one stays its shipment's business, and staff read of it in a note. Money
is not a report on a parcel: cash a courier collected paid for the order,
whichever parcel it came with (:func:`record_collected_cash`).

The cases, one by one: ``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

import logging
from typing import Any

from django.utils import translation
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.i18n import store_language
from order.couriers import parcel_number
from order.enum.status import OrderStatus
from order.exceptions import InvalidStatusTransitionError
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.signals import order_paid
from shipping.enum import ParcelOutcome
from shipping.models import ShippingProvider
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

#: The key of a note of this module in its history row, so that each thing is
#: said once for a parcel.
NOTE_KEY = "replaced_parcel"

#: What staff read of a parcel the order does not follow any more, by how it
#: ended. A canceled one is staff's own doing.
REPLACED_PARCEL_NOTES: dict[ParcelOutcome, StrOrPromise] = {
    ParcelOutcome.DELIVERED: _(
        "{carrier} delivered parcel {number}. The order follows {followed} "
        "now, so its status did not change. If {followed} is still on its "
        "way, its courier may have to bring it back."
    ),
    ParcelOutcome.NOT_BACK: _(
        "{carrier} did not deliver parcel {number}, and the store does not "
        "have it back. The order follows {followed} now, so its status did "
        "not change."
    ),
    ParcelOutcome.RETURNED: _(
        "{carrier} brought parcel {number} back to the store. The order "
        "follows {followed} now, so its status did not change."
    ),
}
CASH_OF_REPLACED_PARCEL = _(
    "{carrier} collected {amount} with parcel {number}, so the order is paid. "
    "Parcel {followed}, which it follows now, must collect nothing: tell its "
    "courier if it was sent with cash on delivery."
)
CASH_AFTER_CLOSE = _(
    "{carrier} collected {amount} with parcel {number}, and the proof came "
    "after the order closed unpaid. The money is recorded, and the order stays "
    "closed. If the customer did not keep the goods, refund it from the "
    "order's page. If they did, tell your accountant: a closed order counts as "
    "no sale."
)


def order_follows(shipment: Any) -> bool:
    """Whether the order of *shipment*, read under its lock, follows the
    parcel of *shipment*: its number is one of the shipment's, or it has none
    to follow (``order.couriers.parcel_number``)."""
    number = parcel_number(shipment.order)
    return not number or number in ShippingService.parcel_numbers(shipment)


def move_order(
    shipment: Any,
    new_status: OrderStatus | None,
    *,
    silent_for_customer: bool = False,
) -> None:
    """Take the order of *shipment*, locked with it by the caller, to
    *new_status*, what the courier's report means for an order in its status
    (``None``: nothing).

    An order that has not shipped yet goes through SHIPPED on its way to
    DELIVERED or RETURNED: a courier can jump there between two polls, and the
    state machine allows no such jump. The parcel did leave, so the hop is
    true; before a return the customer is not told of it. A refused transition
    is logged and changes nothing, so it cannot undo the recorded report.
    """
    if not order_follows(shipment):
        note_replaced_parcel(shipment)
        return
    if new_status is None:
        return
    order: Order = shipment.order
    steps = [new_status]
    if (
        new_status in (OrderStatus.DELIVERED, OrderStatus.RETURNED)
        and order.status in _NOT_SHIPPED_YET
    ):
        steps.insert(0, OrderStatus.SHIPPED)
    for step in steps:
        before = order.status
        try:
            OrderLifecycleService.update_order_status(
                order,
                step,
                silent_for_customer=silent_for_customer
                or (step != new_status and new_status == OrderStatus.RETURNED),
            )
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "Courier report: order=%s cannot move %s -> %s: %s",
                order.pk,
                before,
                step,
                exc,
            )
            return
        logger.info(
            "Courier report: order=%s moved %s -> %s", order.pk, before, step
        )
    # Paid already, so nothing is left to wait for. Silent: the customer just
    # heard of the delivery.
    if new_status == OrderStatus.DELIVERED:
        OrderLifecycleService.maybe_advance_to_completed(
            order, silent_for_customer=True
        )


#: An order here has not left the store, as far as it says.
_NOT_SHIPPED_YET = frozenset({OrderStatus.PENDING, OrderStatus.PROCESSING})


def record_collected_cash(
    shipment: Any,
    *,
    amount: Money,
    provider: str,
    reference: str,
    silent_for_customer: bool,
) -> None:
    """Book the cash the courier collected with the parcel of *shipment*
    (*reference*: its number) and do what follows a payment.

    Whatever the order follows and wherever it stands
    (``OfflineSettlementService.settle_cod_payment``). ``order_paid`` and the
    step to COMPLETED only for an order that was waiting for the money; one
    that closed unpaid stays closed, for staff to decide.
    """
    order: Order = shipment.order
    settled = OfflineSettlementService.settle_cod_payment(
        order, amount=amount, provider=provider, reference=reference
    )
    if settled is CashSettlement.AFTER_CLOSE:
        _note_once(shipment, "cash", CASH_AFTER_CLOSE, amount=amount)
    if settled is not CashSettlement.PAID:
        return
    logger.info(
        "Cash on delivery: order=%s paid by the collection of %s %s",
        order.pk,
        provider,
        reference,
    )
    if not order_follows(shipment):
        _note_once(shipment, "cash", CASH_OF_REPLACED_PARCEL, amount=amount)
    # Every Purchase event reuses the id stored at checkout, so sending this
    # twice sends one event.
    order_paid.send(sender=Order, order=order)
    OrderLifecycleService.maybe_advance_to_completed(
        order, silent_for_customer=silent_for_customer
    )


def note_replaced_parcel(shipment: Any) -> None:
    """Say on the order how the parcel of *shipment*, which it does not follow
    any more, ended; nothing while it has not."""
    outcome = ShippingService.shipment_outcome(shipment)
    if outcome is not None and (note := REPLACED_PARCEL_NOTES.get(outcome)):
        _note_once(shipment, outcome.value, note)


def _note_once(
    shipment: Any, about: str, note: StrOrPromise, **details: Any
) -> None:
    """A note about the parcel of *shipment* on its order, once for *about*:
    several reports can say one thing (expired, accepted for return)."""
    order: Order = shipment.order
    adapter = ShippingService.carrier_of(shipment)
    number = adapter.shipment_number(shipment)
    key = f"{adapter.code}:{number}:{about}"
    if OrderHistory.objects.filter(
        order=order, **{f"new_value__{NOTE_KEY}": key}
    ).exists():
        return
    with translation.override(store_language()):
        text = str(note).format(
            carrier=ShippingProvider.objects.get(code=adapter.code).name,
            number=number,
            followed=order.tracking_number,
            **details,
        )
    OrderHistory.log_note(order=order, note=text, **{NOTE_KEY: key})
