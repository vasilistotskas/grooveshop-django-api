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

Staff may also say it themselves (``by_staff``), for a parcel its carrier has
not reported back, once the order is over: returned, or canceled with its
receipt still in force. A canceled order cannot be marked as returned.

**What is not this case.**

* A return after the delivery. An order that was ever delivered, by its
  history or by its carrier, moves goods back in a movement of its own, not
  the receipt's, and its money side is the credit document alone.
* A parcel that is not with the store. One on its way back has its order
  RETURNED already. One out of time at its pickup point, missing or lost may
  still be delivered, and its order is RETURNED only when staff mark it so. The
  order's notes say why no return receipt was issued: the carrier's report
  that the parcel is back issues it, or staff do once they have it.
* A parcel that never left: BOX NOW cancels one only before the pickup. For a
  canceled ACS voucher nobody can tell from its record, so the order's notes
  ask staff to decide.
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
order's lock, and the database holds one live row per receipt. After staff
canceled one in myDATA, nothing issues another by itself: they do.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from enum import Enum

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from order.accounting import open_cancel
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata.persistence import persist_withdrawn
from order.enum.status import OrderStatus
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnCounter, ReturnReceipt
from shipping.enum import NOT_WITH_THE_STORE, ParcelOutcome
from shipping.followed_parcel import own_parcel_replaced_q
from shipping.services import ShippingService
from tenant import celery as tenant_celery
lazy from order.tasks import returns as return_tasks

logger = logging.getLogger(__name__)

#: The statuses of an order whose parcel is over without a delivery. REFUNDED
#: is reached from RETURNED alone.
_RETURNED_STATUSES = frozenset({OrderStatus.RETURNED, OrderStatus.REFUNDED})

#: The statuses at which staff may say that the parcel is back.
_OVER_STATUSES = _RETURNED_STATUSES | {OrderStatus.CANCELED}


class _Parcel(Enum):
    """Where the parcel of a receipt is, for its return receipt."""

    BACK = "back"
    WAS_DELIVERED = "was_delivered"
    NOT_WITH_THE_STORE = "not_with_the_store"
    NEVER_LEFT = "never_left"
    UNCLEAR = "unclear"
    NOT_RETURNED = "not_returned"


def _where_is_the_parcel(order: Order) -> _Parcel:
    """Where the parcel is whose movement the receipt declared, by its own
    carrier alone (``ShippingService.parcel_outcome``), and by the order's
    status unless that is about another parcel (``shipping.followed_parcel``)."""
    outcome = ShippingService.parcel_outcome(order)
    replaced = Order.objects.filter(
        own_parcel_replaced_q(), pk=order.pk
    ).exists()
    if outcome is ParcelOutcome.DELIVERED or (
        not replaced
        and OrderHistory.objects.deliveries().filter(order=order).exists()
    ):
        return _Parcel.WAS_DELIVERED
    match outcome:
        case ParcelOutcome.RETURNED:
            return _Parcel.BACK
        case outcome if outcome in NOT_WITH_THE_STORE:
            return _Parcel.NOT_WITH_THE_STORE
        case ParcelOutcome.NEVER_LEFT:
            return _Parcel.NEVER_LEFT
        case ParcelOutcome.UNCLEAR:
            return _Parcel.UNCLEAR
    if order.status in _RETURNED_STATUSES and not replaced:
        return _Parcel.BACK
    return _Parcel.NOT_RETURNED


def _declares_a_movement(invoice: Invoice | None) -> bool:
    """Whether AADE holds *invoice* as a movement document in force. One set
    aside for a cancel is asked about again by its release."""
    return (
        invoice is not None
        and Invoice.objects.declaring_a_movement()
        .filter(pk=invoice.pk)
        .exists()
    )


def return_receipt_refusal(
    order: Order, invoice: Invoice | None, *, by_staff: bool = False
) -> str | None:
    """Why no return receipt is issued for *order* now, or ``None`` when one
    is. Staff (*by_staff*) answer for a parcel its carrier did not report
    back, and may issue again after they canceled one in myDATA."""
    starts = settings.MYDATA_RETURN_RECEIPTS_FROM
    if timezone.localdate() < starts:
        return _(
            "myDATA takes the receipt of a returned parcel from %(date)s."
        ) % {"date": date_format(starts)}
    if (
        invoice is not None
        and (why := open_cancel.why_wait(invoice)) is not None
    ):
        return why
    if not _declares_a_movement(invoice):
        return _(
            "Order #%(order_id)s has no receipt with movement of goods "
            "registered in myDATA, so there is no movement to return."
        ) % {"order_id": order.pk}
    if (
        not by_staff
        and ReturnReceipt.objects.filter(
            invoice=invoice, mydata_status=MyDataStatus.CANCELED
        ).exists()
    ):
        return _(
            "The return receipt of order #%(order_id)s was canceled in "
            "myDATA. Only you can issue another."
        ) % {"order_id": order.pk}
    parcel = _where_is_the_parcel(order)
    if parcel is _Parcel.NEVER_LEFT:
        return _(
            "The parcel of order #%(order_id)s was canceled before the "
            "carrier took it. It never left the store, so there is no "
            "movement to return."
        ) % {"order_id": order.pk}
    if parcel is _Parcel.WAS_DELIVERED:
        return _(
            "The parcel of order #%(order_id)s was delivered. Goods returned "
            "after the delivery need no return receipt: the refund issues "
            "the credit document."
        ) % {"order_id": order.pk}
    if parcel is not _Parcel.BACK and not (
        by_staff and order.status in _OVER_STATUSES
    ):
        return _(
            "The parcel of order #%(order_id)s has not come back. Mark the "
            "order as returned once the parcel is in the store."
        ) % {"order_id": order.pk}
    if not by_staff and not _came_back_under_the_duty(order):
        return _(
            "The parcel of order #%(order_id)s came back before %(date)s, "
            "when myDATA started to take its receipt."
        ) % {"order_id": order.pk, "date": date_format(starts)}
    return None


def create_return_receipt(
    order_id: int, *, by_staff: bool = False
) -> ReturnReceipt | None:
    """The return receipt of the order's parcel: the one it has, or a new
    one when it is owed, ``None`` when it is not
    (:func:`return_receipt_refusal`). Decided and written under the order's
    lock, so concurrent callers get the same row and the number sequence
    keeps no gap. Staff who ask again for one that was left to them say that it
    stands (``open_cancel.staff_say_it_stands``)."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)
        invoice = Invoice.objects.of(order)
        existing = ReturnReceipt.objects.live().filter(invoice=invoice).first()
        if existing is not None:
            if by_staff:
                open_cancel.staff_say_it_stands(existing)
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


@transaction.atomic
def withdraw_unsent(
    document: ReturnReceipt | RetailCredit, *, code: str, because: str
) -> None:
    """Close *document*, which names a receipt and which AADE does not hold, as
    canceled (``persist_withdrawn``). *code* and *because* say why, on the row
    and in the order's history. Nothing when it was registered or closed
    meanwhile."""
    if persist_withdrawn(
        document, code=code, message=f"Never sent to myDATA: {because}."
    ):
        kind = (
            "Return receipt"
            if isinstance(document, ReturnReceipt)
            else "Credit document"
        )
        OrderHistory.log_note(
            order=document.order,
            note=(
                f"{kind} {document.document_number} was not sent to myDATA: "
                f"{because}."
            ),
        )


def request_return_receipt(order_id: int) -> None:
    """Issue the order's return receipt after the commit, when one is owed
    and the platform issues the store's retail documents by itself
    (``MYDATA_AUTO_SUBMIT``). Idempotent, for every trigger to call."""
    if not mydata_config.load_config().issues_automatically():
        return
    order = Order.objects.get(pk=order_id)
    invoice = order.invoice
    if return_receipt_refusal(order, invoice) is None:
        tenant_celery.dispatch_on_commit(
            return_tasks.issue_return_receipt, [order_id]
        )


#: What the order's notes say of a returned order whose return receipt was
#: not issued, by where its parcel is.
_WHY_NONE = {
    _Parcel.NOT_WITH_THE_STORE: (
        "No return receipt (10.2) was issued in myDATA yet: the carrier does "
        "not report the parcel as back in the store (it is on its way back, "
        "or lost or missing). It is issued when the carrier does. If the "
        'parcel is already in the store, press "Record returned parcel '
        '(myDATA)".'
    ),
    _Parcel.NEVER_LEFT: (
        "No return receipt (10.2) is owed to myDATA: the parcel was canceled "
        "before the carrier took it, so it never left the store."
    ),
    _Parcel.UNCLEAR: (
        "No return receipt (10.2) was issued in myDATA: the voucher was "
        "canceled, and its record does not say whether the carrier had "
        "already taken the parcel. If it had, and the parcel is back in the "
        'store, press "Record returned parcel (myDATA)". If it never left, '
        "nothing is owed."
    ),
}


def order_marked_returned(order: Order) -> None:
    """The order became RETURNED: issue its return receipt, or leave a note
    that says why none was issued and what staff do."""
    request_return_receipt(order.pk)
    if not _owes_an_explanation(order):
        return
    parcel = _where_is_the_parcel(order)
    if parcel in _WHY_NONE:
        _note_once(order, parcel.value, _WHY_NONE[parcel])
    elif parcel is _Parcel.BACK:
        _ask_staff_to_issue(order)


def carrier_returned_parcel(order: Order) -> None:
    """The carrier reported the parcel back at the store: issue its return
    receipt, or leave a note when staff have to: the store issues by hand,
    they canceled one before, or the order says that it was delivered, a
    contradiction only a person can settle. Nothing of a parcel sent beside the
    one the receipt declares."""
    if ShippingService.parcel_outcome(order) is not ParcelOutcome.RETURNED:
        return
    request_return_receipt(order.pk)
    if not _owes_an_explanation(order):
        return
    parcel = _where_is_the_parcel(order)
    if parcel is _Parcel.WAS_DELIVERED:
        _note_once(
            order,
            parcel.value,
            "The carrier reports the parcel as returned to the store, but "
            "this order was marked as delivered, so no return receipt (10.2) "
            "was issued in myDATA. If it was never delivered, ask the "
            "store's accountant how to document the return.",
        )
    elif parcel is _Parcel.BACK:
        _ask_staff_to_issue(order)


def _ask_staff_to_issue(order: Order) -> None:
    """Note a return receipt that is owed and that nothing issues by itself."""
    receipts = ReturnReceipt.objects.filter(order=order)
    if receipts.live().exists() or not _came_back_under_the_duty(order):
        return
    if receipts.exists():
        _note_once(
            order,
            "after_a_cancel",
            "The parcel is back in the store, and the return receipt issued "
            "before was canceled in myDATA. To issue another, press "
            '"Record returned parcel (myDATA)".',
        )
    elif not mydata_config.load_config().issues_automatically():
        _note_once(
            order,
            "by_hand",
            "The parcel came back undelivered and owes myDATA a return "
            "receipt (10.2). This store issues its documents by hand: press "
            '"Record returned parcel (myDATA)".',
        )


def _note_once(order: Order, about: str, note: str) -> None:
    """The carrier's report and the order's status tell the same return, so
    each thing is said once per order."""
    if not OrderHistory.objects.filter(
        order=order, change_type="NOTE", new_value__return_receipt=about
    ).exists():
        OrderHistory.log_note(order=order, note=note, return_receipt=about)


def _owes_an_explanation(order: Order) -> bool:
    """Whether the platform would document the return of this order's parcel,
    by itself or by staff."""
    return (
        timezone.localdate() >= settings.MYDATA_RETURN_RECEIPTS_FROM
        and mydata_config.load_config().is_ready()
        and _declares_a_movement(Invoice.objects.of(order))
    )


def _duty_started_at() -> datetime:
    return timezone.make_aware(
        datetime.combine(settings.MYDATA_RETURN_RECEIPTS_FROM, time.min)
    )


def _came_back_under_the_duty_q() -> Q:
    """Orders whose parcel came back since the duty started: by its carrier's
    last event, or by when the order became RETURNED, unless its carrier says
    that the parcel ended elsewhere, or the order follows another one."""
    since = _duty_started_at()
    marked_returned = Q(status__in=_RETURNED_STATUSES) & Exists(
        OrderHistory.objects.status_changes().filter(
            order=OuterRef("pk"),
            new_value__status=OrderStatus.RETURNED,
            created_at__gte=since,
        )
    )
    return ShippingService.parcel_returned_q(since) | (
        marked_returned
        & ~ShippingService.parcel_outcome_q(
            *NOT_WITH_THE_STORE,
            ParcelOutcome.NEVER_LEFT,
            ParcelOutcome.UNCLEAR,
        )
        & ~own_parcel_replaced_q()
    )


def _came_back_under_the_duty(order: Order) -> bool:
    return Order.objects.filter(
        _came_back_under_the_duty_q(), pk=order.pk
    ).exists()


def _overdue_on_the_way_back_q() -> Q:
    """Orders whose parcel turned around and that its carrier does not report
    back ``RETURNING_PARCEL_OVERDUE_DAYS`` after its last event: staff look
    whether the store has it. One whose last event is older than that many
    days before the duty started was back before it."""
    overdue = timedelta(days=settings.RETURNING_PARCEL_OVERDUE_DAYS)
    return ShippingService.parcel_coming_back_q(
        _duty_started_at() - overdue, timezone.now() - overdue
    )


def orders_owing_return_receipt() -> QuerySet[Order]:
    """Orders whose return receipt is owed and has no row, for the dashboard
    and the order list: :func:`return_receipt_refusal` as a query, and the
    parcels that should be back by now
    (:func:`_overdue_on_the_way_back_q`). In a store that issues by hand it
    is how they are found; in any other, one means that something was missed.
    One that staff canceled in myDATA is not owed."""
    if timezone.localdate() < settings.MYDATA_RETURN_RECEIPTS_FROM:
        return Order.objects.none()
    return Order.objects.filter(
        _came_back_under_the_duty_q() | _overdue_on_the_way_back_q(),
        ~ShippingService.parcel_outcome_q(ParcelOutcome.DELIVERED),
        ~Exists(OrderHistory.objects.deliveries().filter(order=OuterRef("pk")))
        | own_parcel_replaced_q(),
        ~Exists(ReturnReceipt.objects.filter(order=OuterRef("pk"))),
        pk__in=Invoice.objects.declaring_a_movement().values("order"),
    )


def return_receipt_to_cancel_first(invoice: Invoice) -> ReturnReceipt | None:
    """The return receipt that keeps *invoice* from being canceled in myDATA:
    AADE holds it, or may, and it names the receipt. One AADE never
    registered does not: it is withdrawn once the receipt is canceled."""
    return ReturnReceipt.objects.held_by_aade().filter(invoice=invoice).first()
