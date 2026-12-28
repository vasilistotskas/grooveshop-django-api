"""What a courier's report on a parcel does to its order: the one path of
every courier.

A report moves the order only while the order follows that parcel
(``shipping.followed_parcel``). Once staff wrote another parcel's number on it, the
first one stays its shipment's business, and staff read of it in a note. Money
is not a report on a parcel: cash a courier collected paid for the order,
whichever parcel it came with (:func:`record_collected_cash`).

The cases, one by one: ``docs/order/replaced-parcel.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from django.db import transaction
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from core.utils.i18n import store_language
from order.enum.status import (
    NOT_SHIPPED_STATUSES,
    STATUSES_NO_REPORT_MOVES,
    OrderStatus,
)
from order.exceptions import InvalidStatusTransitionError
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.signals import order_paid, payment_after_cancel_recorded
from shipping.enum import MAY_STILL_ARRIVE, ParcelOutcome, VoucherState
from shipping.followed_parcel import order_follows
from shipping.interfaces import CollectedCash, get_provider
from shipping.locks import lock_with_order
from shipping.models import ShippingProvider
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

#: The key of a note of this module in its history row, so that each thing is
#: said once for a parcel.
NOTE_KEY = "replaced_parcel"

#: The one rule of which reports end a parcel's way to the customer, and what
#: status its order has then. Any other leaves the order as it is: the parcel
#: is on its way, or may still arrive (``shipping.enum.MAY_STILL_ARRIVE``).
ORDER_STATUS_OF_OUTCOME: dict[ParcelOutcome, OrderStatus] = {
    ParcelOutcome.DELIVERED: OrderStatus.DELIVERED,
    ParcelOutcome.COMING_BACK: OrderStatus.RETURNED,
    ParcelOutcome.RETURNED: OrderStatus.RETURNED,
}

#: What staff read of the parcel the order follows while it has not arrived
#: and still may. Its order is in the follow-up list meanwhile.
MAY_STILL_ARRIVE_NOTES: dict[ParcelOutcome, StrOrPromise] = {
    ParcelOutcome.UNCOLLECTED: _(
        "Parcel {number} was not collected in time, {carrier} says. The "
        "customer may still collect it for a short while; if not, it comes "
        "back. The order changes once {carrier} reports which. If the "
        "customer still wants it, tell them to collect it now."
    ),
    ParcelOutcome.LOOKED_FOR: _(
        "{carrier} cannot find parcel {number} and is looking for it. It may "
        "still be delivered, so the order stays as it is. Check that it left "
        "the store. If it is not found, send another parcel, or mark the "
        "order as returned and give back what was paid."
    ),
}

#: What staff read of a parcel the order does not follow any more, by how it
#: ended. A canceled one is staff's own doing.
REPLACED_PARCEL_NOTES: dict[ParcelOutcome, StrOrPromise] = {
    ParcelOutcome.DELIVERED: _(
        "{carrier} delivered parcel {number}. The order follows {followed} "
        "now, so its status did not change. If {followed} is still on its "
        "way, its courier may have to bring it back."
    ),
    ParcelOutcome.COMING_BACK: _(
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
CASH_OF_ANOTHER_ORDER = _(
    "{carrier} collected {amount} with parcel {number}, but the cash of that "
    "parcel is already recorded on order {other}. Nothing was recorded here "
    "and this order was not marked as paid: find out which of the two orders "
    "the parcel belongs to."
)
CASH_AFTER_CLOSE = _(
    "{carrier} collected {amount} with parcel {number}, and the proof came "
    "after the order closed unpaid. The money is recorded and the order stays "
    "closed, so the amount is owed back: refund it from the order's page, as a "
    "goodwill amount. If the customer kept the goods, do not refund it: press "
    "“The customer kept the goods” there, and the sale is put back with a new "
    "receipt."
)


def move_order(
    shipment: Any,
    new_status: OrderStatus | None,
    *,
    silent_for_customer: bool = False,
) -> None:
    """Take the order of *shipment*, locked with it by the caller, to
    *new_status*, what the courier's report means for an order in its status
    (:data:`ORDER_STATUS_OF_OUTCOME`; ``None``: nothing). Staff read a note
    while the parcel is late and may still arrive.

    An order that has not shipped yet goes through SHIPPED on its way to
    DELIVERED or RETURNED: a courier can jump there between two polls, and the
    state machine allows no such jump. The parcel did leave, so the hop is
    true; before a return the customer is not told of it. Nor is one told that
    a parcel left which is late already: the first report heard of it can be
    that its time is over. A refused transition is logged and changes nothing,
    so it cannot undo the recorded report.
    """
    if not order_follows(shipment):
        note_replaced_parcel(shipment)
        return
    order: Order = shipment.order
    if order.status not in STATUSES_NO_REPORT_MOVES:
        _note_outcome(shipment, MAY_STILL_ARRIVE_NOTES)
    if new_status is None:
        return
    late = ShippingService.shipment_outcome(shipment) in MAY_STILL_ARRIVE
    steps = [new_status]
    if (
        new_status in (OrderStatus.DELIVERED, OrderStatus.RETURNED)
        and order.status in NOT_SHIPPED_STATUSES
    ):
        steps.insert(0, OrderStatus.SHIPPED)
    for step in steps:
        before = order.status
        try:
            OrderLifecycleService.update_order_status(
                order,
                step,
                silent_for_customer=silent_for_customer
                or late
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


def catch_up_with_the_parcel(order_id: int) -> None:
    """The number of order *order_id* was written: do to it what the couriers
    last reported on its parcels.

    A parcel the order did not follow may have ended meanwhile, and its
    courier says so once; :func:`move_order` asks which one it follows now.
    Only of a voucher or parcel that nobody canceled: a canceled one says
    nothing of where the goods are. A report the order has had already changes
    nothing.
    """
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return
    for found in ShippingService.live_vouchers(order):
        adapter = get_provider(found.carrier)
        with transaction.atomic():
            shipment = lock_with_order(
                type(found.shipment)._default_manager.filter(
                    pk=found.shipment.pk
                )
            )
            voucher = adapter.voucher(shipment)
            if voucher is not None and voucher.state is VoucherState.ISSUED:
                adapter.apply_last_report(shipment)


def start_processing(order: Order) -> None:
    """The courier issued the voucher of *order*, so one that is still PENDING
    is PROCESSING: nothing else moves an order paid on delivery or by bank
    transfer, and its customer would read "Pending" until the parcel leaves.
    One paid online got there with its payment.

    The status is read fresh: the caller's order may be older than the row.
    """
    current = (
        Order.objects.filter(pk=order.pk)
        .values_list("status", flat=True)
        .first()
    )
    if current != OrderStatus.PENDING:
        return
    try:
        OrderLifecycleService.update_order_status(order, OrderStatus.PROCESSING)
    except InvalidStatusTransitionError as exc:
        logger.warning(
            "Voucher issued: order=%s cannot move PENDING -> PROCESSING: %s",
            order.pk,
            exc,
        )


@transaction.atomic
def record_collected_cash(
    shipment: Any, cash: CollectedCash, *, silent_for_customer: bool
) -> CashSettlement:
    """Book the *cash* the courier collected with the parcel of *shipment* and
    do what follows a payment. Returns what it did to the order.

    Whatever the order follows and wherever it stands
    (``OfflineSettlementService.settle_cod_payment``). ``order_paid`` and the
    step to COMPLETED only for an order that was waiting for the money. One
    that closed unpaid stays closed and owes the money back, as after a late
    online payment: the same alert, and the same worklist
    (``OrderQuerySet.refund_owed``). Cash the ledger holds for another order
    is refused, a note says so, and its carrier takes its proof off the
    shipment (``disown_cash``).

    One transaction: a collection is booked once, so what follows it would
    never be made up for.
    """
    order: Order = shipment.order
    settled = OfflineSettlementService.settle_cod_payment(
        order,
        amount=cash.amount,
        provider=cash.provider,
        reference=cash.reference,
    )
    if settled is CashSettlement.AFTER_CLOSE:
        _note_once(shipment, "cash", CASH_AFTER_CLOSE, amount=cash.amount)
        payment_after_cancel_recorded.send(
            sender=Order,
            order_id=order.pk,
            payment_id=cash.reference,
            payment_method=cash.provider,
        )
    if settled is CashSettlement.ANOTHER_ORDERS:
        _note_once(
            shipment,
            "cash_of_another_order",
            CASH_OF_ANOTHER_ORDER,
            amount=cash.amount,
            other=OfflineSettlementService.collection_owner(cash),
        )
        ShippingService.carrier_of(shipment).disown_cash(cash)
    if settled is not CashSettlement.PAID:
        return settled
    logger.info(
        "Cash on delivery: order=%s paid by the collection of %s %s",
        order.pk,
        cash.provider,
        cash.reference,
    )
    if not order_follows(shipment):
        _note_once(
            shipment, "cash", CASH_OF_REPLACED_PARCEL, amount=cash.amount
        )
    # Every Purchase event reuses the id stored at checkout, so sending this
    # twice sends one event.
    order_paid.send(sender=Order, order=order)
    OrderLifecycleService.maybe_advance_to_completed(
        order, silent_for_customer=silent_for_customer
    )
    return settled


def note_replaced_parcel(shipment: Any) -> None:
    """Say on the order how the parcel of *shipment*, which it does not follow
    any more, ended; nothing while it has not."""
    _note_outcome(shipment, REPLACED_PARCEL_NOTES)


def _note_outcome(
    shipment: Any, notes: Mapping[ParcelOutcome, StrOrPromise]
) -> None:
    """Say which of *notes* the courier's last report on *shipment* calls
    for."""
    outcome = ShippingService.shipment_outcome(shipment)
    if outcome is not None and (note := notes.get(outcome)):
        _note_once(shipment, outcome.value, note)


def _note_once(
    shipment: Any, about: str, note: StrOrPromise, **details: Any
) -> None:
    """A note about the parcel of *shipment* on its order, once for *about*:
    several reports can say one thing (missing, lost)."""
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
