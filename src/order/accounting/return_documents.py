"""The receipt of a parcel that came back undelivered (myDATA 10.2): when one
is owed, and its creation, once per parcel.

Α.1123/2024 Annex ΙΙ §1.2.4.2 (as replaced by Α.1233/2026): the goods of a
movement that was not delivered come back, the movement is completed, and
the issuer issues a quantity receipt for them, linked to the movement
document. It is phase B1, in force from ``MYDATA_RETURN_RECEIPTS_FROM``. The
store sends nothing for the loading, the transfer or the failed delivery:
the courier declares those.

**Who owes one.** A receipt AADE registered with movement indication
(``Invoice.movement``), of a store the platform issues for, whose parcel
came back *undelivered*:

* the carrier says the store has the parcel again (``ParcelOutcome``,
  whatever the order's status: an order canceled while its parcel could not
  be stopped is one); or
* the carrier has not said how the parcel ended and staff marked the order
  as returned.

**What is not this case.**

* A return after the delivery. An order that was ever delivered, by its
  history or by its carrier, moves goods back in a movement of its own, not
  the receipt's, and its money side is the credit document alone.
* A parcel that is not with the store: lost, missing, or expired at its
  pickup point and still to be brought back. The order is RETURNED by then,
  so its notes say why no return receipt was issued. The carrier's report
  that the parcel is back issues it, or staff do once they have it.
* Part of a parcel. A carrier brings back a parcel whole, so the return
  receipt declares every good the receipt declared, with the same
  quantities, whatever was refunded since: a refund before the return took
  money off, not goods out of the parcel.

**Beside the credit document (11.4).** The two never wait for each other and
may be registered in either order. The 11.4 returns the money, on its own
triggers (``credit_documents``); the 10.2 returns the quantities. Neither
names the other.

**Once per parcel.** Polls, webhooks, staff and the receipt's own
registration may all ask at the same time. The row is created under the
order's lock, and ``ReturnReceipt.invoice`` is unique.
"""

from __future__ import annotations

import logging
from enum import Enum

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from order.accounting.mydata import config as mydata_config
from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.models.return_receipt import ReturnCounter, ReturnReceipt
from shipping.enum import ParcelOutcome
from shipping.services import ShippingService
from tenant import celery as tenant_celery
lazy from order.tasks import returns as return_tasks

logger = logging.getLogger(__name__)

#: The statuses of an order whose parcel is over without a delivery. REFUNDED
#: is reached from RETURNED alone.
_RETURNED_STATUSES = frozenset({OrderStatus.RETURNED, OrderStatus.REFUNDED})


class _Parcel(Enum):
    """Where the parcel of a receipt is, for its return receipt."""

    BACK = "back"
    WAS_DELIVERED = "was_delivered"
    NOT_WITH_THE_STORE = "not_with_the_store"
    NOT_RETURNED = "not_returned"


def _where_is_the_parcel(order: Order) -> _Parcel:
    outcome = ShippingService.parcel_outcome(order)
    if (
        outcome is ParcelOutcome.DELIVERED
        or OrderHistory.objects.deliveries().filter(order=order).exists()
    ):
        return _Parcel.WAS_DELIVERED
    if outcome is ParcelOutcome.RETURNED:
        return _Parcel.BACK
    if outcome is ParcelOutcome.NOT_BACK:
        return _Parcel.NOT_WITH_THE_STORE
    if order.status in _RETURNED_STATUSES:
        return _Parcel.BACK
    return _Parcel.NOT_RETURNED


def _declares_a_movement(invoice: Invoice | None) -> bool:
    """Whether AADE holds *invoice* as a movement document in force."""
    return (
        invoice is not None
        and bool(invoice.movement)
        and invoice.mydata_mark is not None
        and invoice.mydata_status == MyDataStatus.CONFIRMED
        # Set aside to be canceled in myDATA: whether it stands is decided
        # by the courier's answer (``tasks.fiscal.settle_canceled_receipt``),
        # and its release asks again.
        and invoice.cancel_requested_at is None
    )


def return_receipt_refusal(
    order: Order, invoice: Invoice | None, *, by_staff: bool = False
) -> str | None:
    """Why no return receipt is issued for *order* now, or ``None`` when one
    is. Staff (*by_staff*) answer for a parcel their carrier last reported
    lost or expired: once the order is marked as returned, they may say it
    is in the store after all."""
    starts = settings.MYDATA_RETURN_RECEIPTS_FROM
    if timezone.localdate() < starts:
        return _(
            "myDATA takes the receipt of a returned parcel from %(date)s."
        ) % {"date": date_format(starts)}
    if not _declares_a_movement(invoice):
        return _(
            "Order #%(order_id)s has no receipt with movement of goods "
            "registered in myDATA, so there is no movement to return."
        ) % {"order_id": order.pk}
    parcel = _where_is_the_parcel(order)
    if parcel is _Parcel.WAS_DELIVERED:
        return _(
            "The parcel of order #%(order_id)s was delivered. Goods returned "
            "after the delivery need no return receipt: the refund issues "
            "the credit document."
        ) % {"order_id": order.pk}
    if parcel is _Parcel.NOT_RETURNED or (
        parcel is _Parcel.NOT_WITH_THE_STORE
        and not (by_staff and order.status in _RETURNED_STATUSES)
    ):
        return _(
            "The parcel of order #%(order_id)s has not come back. Mark the "
            "order as returned once the parcel is in the store."
        ) % {"order_id": order.pk}
    return None


def create_return_receipt(
    order_id: int, *, by_staff: bool = False
) -> ReturnReceipt | None:
    """The return receipt of the order's parcel: the one it has, or a new
    one when it is owed, ``None`` when it is not
    (:func:`return_receipt_refusal`). Decided and written under the order's
    lock, so concurrent callers get the same row and the number sequence
    keeps no gap."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)
        invoice = Invoice.objects.filter(order=order).first()
        existing = ReturnReceipt.objects.filter(invoice=invoice).first()
        if existing is not None:
            return existing
        refusal = return_receipt_refusal(order, invoice, by_staff=by_staff)
        if refusal is not None:
            logger.info(
                "No return receipt for order #%s: %s", order_id, refusal
            )
            return None
        today = timezone.localdate()
        return ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number=ReturnCounter.allocate(today.year),
            issue_date=today,
        )


def request_return_receipt(order_id: int) -> None:
    """Issue the order's return receipt after the commit, when one is owed
    and the platform issues the store's retail documents by itself
    (``MYDATA_AUTO_SUBMIT``). Idempotent, for every trigger to call."""
    if not mydata_config.load_config().issues_automatically():
        return
    order = Order.objects.select_related("invoice").get(pk=order_id)
    invoice = getattr(order, "invoice", None)
    if return_receipt_refusal(order, invoice) is None:
        tenant_celery.dispatch_on_commit(
            return_tasks.issue_return_receipt, [order_id]
        )


def order_marked_returned(order: Order) -> None:
    """The order became RETURNED: issue its return receipt, or leave a note
    when the carrier says that the goods are not with the store, which is
    the one RETURNED order staff have to act on later."""
    request_return_receipt(order.pk)
    if (
        _owes_an_explanation(order)
        and _where_is_the_parcel(order) is _Parcel.NOT_WITH_THE_STORE
    ):
        OrderHistory.log_note(
            order=order,
            note=(
                "No return receipt (10.2) was issued in myDATA: the carrier "
                "reports the parcel as lost, missing or not collected, not "
                "as back in the store. It is issued when the carrier "
                "reports the return. If the parcel is already in the store, "
                'press "Record returned parcel (myDATA)".'
            ),
        )


def carrier_returned_parcel(order: Order) -> None:
    """The carrier reported the parcel back at the store: issue its return
    receipt, or leave a note when the order says that it was delivered, a
    contradiction only a person can settle."""
    request_return_receipt(order.pk)
    if (
        _owes_an_explanation(order)
        and _where_is_the_parcel(order) is _Parcel.WAS_DELIVERED
    ):
        OrderHistory.log_note(
            order=order,
            note=(
                "The carrier reports the parcel as returned to the store, "
                "but this order was marked as delivered, so no return "
                "receipt (10.2) was issued in myDATA. If it was never "
                "delivered, ask the store's accountant how to document the "
                "return."
            ),
        )


def _owes_an_explanation(order: Order) -> bool:
    """Whether a return receipt would have been issued by itself had the
    parcel's story been the usual one."""
    return (
        timezone.localdate() >= settings.MYDATA_RETURN_RECEIPTS_FROM
        and mydata_config.load_config().issues_automatically()
        and _declares_a_movement(Invoice.objects.filter(order=order).first())
    )
