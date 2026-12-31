"""Whether the platform issues an order's retail receipt now, and why not.

The rules ``order.accounting.invoicing.generate_invoice`` holds, what was
paid back before a receipt exists, and the hold a cancel puts on one already
issued.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from order.accounting import open_cancel
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.movement import loading_address, movement_receipts_on
from order.accounting.mydata import config as mydata_config
from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.closed_unpaid import had_closed_unpaid
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.receipt import ReceiptFlag
from order.enum.status import OrderStatus
from order.managers.order import for_nothing_q
from order.models import CreditAllocation
from order.models.invoice import Invoice, MyDataStatus
from order.models.order import Order
from order.models.retail_credit import RetailCredit
from order.payments.payment_ledger import (
    PAYMENT_AMOUNT_TOLERANCE,
    PaymentLedger,
)
from shipping.services import ShippingService

#: Statuses from which a retail receipt may be issued: the goods are on
#: their way or were. ΕΛΠ art. 13(a) dates the receipt to "the delivery or
#: the start of the shipment", so SHIPPED is where it is issued; the later
#: ones are for an order whose receipt was missed.
RECEIPT_ISSUING_STATUSES = frozenset(
    {
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.RETURNED,
    }
)


#: Statuses in which an order's carrier shipment is created: a parcel that
#: moves through a carrier gets its receipt here, before the carrier takes
#: it (``order.tasks.receipts.issue_receipt_for_pickup``).
PRE_SHIPMENT_STATUSES = frozenset({OrderStatus.PENDING, OrderStatus.PROCESSING})


def receipt_issuable(
    order: Order,
    *,
    shipments_loaded: bool = False,
    dispatch_point_set: bool | None = None,
) -> bool:
    """True when the platform issues this order's retail receipt now: a
    receipt order (an invoice order never gets one) whose goods have
    shipped, or whose parcel waits for its carrier: a courier or locker
    sale's receipt is issued with movement indication before the movement
    starts (``order.accounting.movement``), once nothing is owed online and
    the order still ships (``Order.ships_nothing``: a full refund leaves it
    PROCESSING with a voucher that is not to leave), the store has set its
    dispatch point (``movement_receipts_on``) and the carrier has accepted
    the parcel
    (``ShippingService.carrier_holds_the_parcel``: ACS's voucher, BOX NOW's
    parcel). Neither a shipment row (ACS's is written at checkout, before
    the voucher is asked for) nor a tracking number typed on the order is
    that."""
    if order.document_type != OrderDocumentTypeEnum.RECEIPT.value:
        return False
    if order.status in RECEIPT_ISSUING_STATUSES:
        return True
    return (
        order.status in PRE_SHIPMENT_STATUSES
        and not order.awaits_online_payment
        and not order.ships_nothing
        and movement_receipts_on(order, dispatch_point_set=dispatch_point_set)
        and ShippingService.carrier_holds_the_parcel(
            order, loaded=shipments_loaded
        )
    )


def mark_missing_receipt(order_id: int, flag: ReceiptFlag) -> None:
    """Another copy may have issued the receipt while this one failed.
    A failure before it could check the refunds cannot end a deferral."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if (
            order is None
            or order.metadata.get(flag)
            or order.invoice is not None
        ):
            return
        order.metadata[flag] = True
        order.save(update_fields=["metadata"])


def clear_receipt_flags(locked: Order, *flags: ReceiptFlag) -> None:
    """Clear the given marks under the order's lock, all on issue."""
    if any(flag in locked.metadata for flag in flags):
        for flag in flags:
            locked.metadata.pop(flag, None)
        locked.save(update_fields=["metadata"])


def clear_receipt_deferral(order_id: int) -> None:
    """A sweep or refusal ends only the wait for a refund."""
    with transaction.atomic():
        order = (
            Order.objects.receipt_deferred()
            .select_for_update()
            .filter(pk=order_id)
            .first()
        )
        if order is not None:
            clear_receipt_flags(order, ReceiptFlag.DEFERRED)


def sales_without_receipt() -> QuerySet[Order]:
    """Sales that stand without a receipt the platform can issue now.
    Staff canceled one, set one aside for another, put the sale back
    (``order.lifecycle.kept_goods``), or the task that issues it failed
    for good. A receipt nobody asked for stays off this list. The turnover
    report names those of each month (``order.reporting.month_edges``).

    The same rules as "Issue receipt" (:func:`replacement_refusal`,
    :func:`receipt_refusal`), before pickup with a live voucher and from
    shipment on. Even after a return the sale stands for what the store
    keeps until all the money goes back.

    A credit or return receipt in force must be canceled first. A receipt
    waiting for a refund has its own list (``receipt_deferred``), and a
    receipt created but not registered follows its own rules.

    The store's settings are read only when there is such an order, and the
    queries are as many for one as for a hundred: the dashboard asks on every
    cold page."""
    replaceable = Invoice.objects.in_force().filter(
        *(
            ~Exists(documents.filter(invoice=OuterRef("pk")))
            for documents in open_cancel.documents_in_force()
        ),
        mydata_status=MyDataStatus.CANCELED,
    )
    receipts = Invoice.objects.filter(order=OuterRef("pk"))
    set_aside = receipts.filter(superseded_at__isnull=False)
    none_yet = (
        Q(sale_restored_at__isnull=False)
        | Exists(set_aside)
        | Q(metadata__contains={ReceiptFlag.FAILED: True})
    ) & ~Exists(receipts.in_force())
    orders = list(
        Order.objects.with_shipments()
        .filter(
            none_yet | Q(pk__in=replaceable.values("order")),
            ~for_nothing_q(),
            ~Q(pk__in=Order.objects.receipt_deferred().values("pk")),
            status__in=RECEIPT_ISSUING_STATUSES | PRE_SHIPMENT_STATUSES,
            document_type=OrderDocumentTypeEnum.RECEIPT,
        )
        .select_related("pay_way", "shipping_provider")
        .prefetch_related("items")
    )
    if not orders or not mydata_config.load_config().is_ready():
        return Order.objects.none()
    dispatch_point_set = (
        any(order.status in PRE_SHIPMENT_STATUSES for order in orders)
        and loading_address() is not None
    )

    returned = dict(
        _moved_back()
        .filter(order__in=orders)
        .order_by()
        .values_list("order")
        .annotate(total=Sum("amount"))
    )
    captured = PaymentLedger.captured_by_order(orders)
    return Order.objects.filter(
        pk__in=[
            order.pk
            for order in orders
            if _refusal(
                order,
                None,
                refunded=returned.get(order.pk, Decimal(0)),
                captured=captured.get(order.pk, Decimal(0)),
                platform_issues=True,
                issuable=receipt_issuable(
                    order,
                    shipments_loaded=True,
                    dispatch_point_set=dispatch_point_set,
                ),
            )
            is None
        ]
    )


def canceled_receipt(order: Order) -> Invoice | None:
    """The receipt in force of *order*, when it is canceled in myDATA: it
    documents nothing. A person canceled it, so only a person has another
    issued in its place (``order.tasks.receipts.issue_receipt_for_staff``):
    whatever asks for a receipt by itself is refused
    (:func:`receipt_refusal`). While its sale stands it is on staff's list
    (:func:`sales_without_receipt`)."""
    receipt = Invoice.objects.of(order)
    if receipt is None or receipt.mydata_status != MyDataStatus.CANCELED:
        return None
    return receipt


def replacement_refusal(order: Order, canceled: Invoice) -> str | None:
    """Why no other receipt takes the place of the *canceled* one of *order*,
    or ``None`` when one may: there is a sale left to document, and nothing of
    the canceled receipt is in force any more. A new receipt is issued net of
    what was paid back, so a credit of the old one that AADE still holds would
    take the same money off twice."""
    if (why := receipt_refusal(order)) is not None:
        return why
    if in_force := open_cancel.in_force_of(canceled):
        return open_cancel.what_to_cancel_first(in_force)
    return None


def left_to_document(canceled: Invoice) -> str:
    """The receipt was just *canceled* in myDATA: what its sale needs now, for
    the order's history. Money that went back before is on no document any
    more, and needs none of its own: the next receipt is issued without it
    (:func:`returned_before_receipt`)."""
    if (why := replacement_refusal(canceled.order, canceled)) is not None:
        return _("No other receipt is issued. %(why)s") % {"why": why}
    return _(
        "The sale has no receipt now. If it took place, press “%(action)s”: "
        "the new receipt is for what the store keeps. What was paid back is "
        "taken off it, and needs no credit document."
    ) % {"action": _("Issue receipt (myDATA)")}


def hold_receipt_for_cancel(order: Order) -> bool:
    """Set aside the receipt of an order canceled before its parcel left:
    it is to be canceled in myDATA, not credited.

    The receipt of a carrier order is issued when its voucher or parcel is
    created and is not handed to the customer before the parcel leaves
    (``Invoice.awaits_the_parcel``), so the sale and the movement it
    documents never happened and the document was never used: the case
    ``CancelInvoice`` is lawful for (Α.1138/2020 annex, «μη χρήση»). Only
    where the platform issues the store's receipts. Credits wait while it
    is set (``credit_documents.create_pending_credits``), and
    ``order.tasks.settle_canceled_receipt`` decides once the courier
    answered the cancel: canceled in myDATA, or released to the credit
    path when the courier may hold the parcel. Returns whether a receipt
    was set aside.

    Called by the one path that cancels an order
    (``OrderCancellation._cancel_order_locked``), in its transaction and under
    its lock on the order row, the lock every credit is created under: no
    credit can be created between the cancel and the hold. The receipt's
    email reads the hold when it runs (``Invoice.is_deliverable``).

    Set aside: a receipt not handed to the customer, that is one with
    movement indication, or one AADE has not registered (never sent, or
    refused: it is canceled once staff correct it and it is registered).
    Never one already canceled, nor one with a credit document (money
    returned before the pickup): that one was used, and the rest of it
    goes the credit path like any other refund.
    """
    if (
        order.shipped_at is not None
        or not ShippingService.moves_by_carrier(order)
        or not mydata_config.load_config().is_ready()
    ):
        return False
    now = timezone.now()
    return bool(
        Invoice.objects.in_force()
        .filter(order_id=order.pk, cancel_requested_at__isnull=True)
        .exclude(mydata_status=MyDataStatus.CANCELED)
        # A plain receipt AADE registered was emailed at its MARK: used.
        .exclude(movement={}, mydata_mark__isnull=False)
        .exclude(
            pk__in=RetailCredit.objects.filter(order_id=order.pk).values(
                "invoice_id"
            )
        )
        # Left to staff because of an earlier cancel: this one is asked anew.
        .update(
            cancel_requested_at=now,
            cancel_held_for_staff_at=None,
            updated_at=now,
        )
    )


class ReceiptNotIssuable(Exception):
    """:func:`generate_invoice` refused: the platform issues no receipt
    for this order now — it is not a shipped receipt order, or the store
    issues its receipts outside the platform (``MyDataConfig.is_ready``) —
    or a regeneration was asked for an order that has no receipt."""


class ReceiptDeferred(ReceiptNotIssuable):
    """:func:`generate_invoice` waits: the order has a refund or chargeback
    whose place on the receipt is not decided yet, because a refund claim
    still PENDING holds the room it needs (``order.accounting.credit_allocation``).
    Issuing the receipt now would document the sale without netting that
    money, and no credit would ever follow for it. Not final: the receipt
    is issued once the claim resolves (``order.tasks.allocate_credit_sources``
    asks for it again)."""


def _moved_back() -> QuerySet[CreditAllocation]:
    """What was paid back of a sale: the money that moved."""
    return CreditAllocation.objects.counting().filter(moved_at__isnull=False)


def returned_before_receipt(
    order: Order, *, before: datetime | None = None
) -> dict[Decimal, Decimal]:
    """The gross per rate that moved back before the receipt, at the rates
    each refund was allocated when it was claimed or booked
    (``order.accounting.credit_allocation``): the one figure the receipt is netted by
    and ``refunded_before_receipt`` adds up."""

    rows = _moved_back().filter(order=order)
    if before is not None:
        rows = rows.filter(moved_at__lt=before)
    out: dict[Decimal, Decimal] = {}
    for row in rows:
        out[row.rate] = out.get(row.rate, Decimal(0)) + Decimal(
            row.amount.amount
        )
    return out


def refunded_before_receipt(
    order: Order, *, before: datetime | None = None
) -> Decimal:
    """What was paid back for *order* before its receipt exists, and so
    reverses the sale: the allocations of the refunds (provider and cash,
    net of those a provider reported failed), the value returned onto gift
    cards and the chargebacks staff decided came with the goods back. It is
    what the receipt is netted by (``_compute_vat_breakdown``), so the two
    agree by construction: a duplicate payment given back is not in it, as
    it is not a return of the sale.

    The cut-off is the receipt row's creation: a NEW receipt nets
    everything returned so far (``before=None``); a row that exists is
    never recomputed, and where its cut-off is needed (the full-refund
    guard) *before* is its creation, so a refund made after it is left to
    its credit document and is never counted twice.

    A retail receipt documents the sale for the consideration actually
    paid, so money returned before it is issued reduces what it says, and
    no credit document follows for it (``order.accounting.credit_documents`` credits
    only what was refunded after the receipt row existed). A chargeback
    counts only once staff decided the goods came back
    (``ChargebackDecision``), by the moment of that decision; otherwise the
    card network took the money back, the merchant did not reverse the
    sale, and the receipt stands.
    """
    return sum(
        returned_before_receipt(order, before=before).values(), Decimal(0)
    )


def _gross(rows: list[dict[str, Any]]) -> Decimal:
    return sum((Decimal(r["gross"]) for r in rows), Decimal(0))


def fully_refunded_before_receipt(
    order: Order, existing: Invoice | None = None
) -> bool:
    """True when what was paid back before the receipt covers the whole
    sale, so there is no consideration left to document and no receipt is
    issued. For a row that exists (a retry of one whose render failed) the
    cut-off is its creation."""
    refunded = refunded_before_receipt(
        order, before=existing.created_at if existing else None
    )
    return _is_the_whole_sale(order, refunded, PaymentLedger.captured(order))


def _is_the_whole_sale(
    order: Order, refunded: Decimal, captured: Decimal
) -> bool:
    """Whether *refunded* gave the whole sale back: its price, or what paid it
    (*captured*, and the gift card) when that fell short by no more than a
    provider may and still settle the order (``PAYMENT_AMOUNT_TOLERANCE``, the
    rule of ``PaymentService.settle_paid``). Once that is back the store keeps
    nothing, and a receipt for the cent nobody paid would document no
    consideration. A payment that fell shorter is a part of the price, and the
    price is still what has to go back."""
    if refunded <= 0:
        return False
    price = _gross(breakdown_by_rate(order_vat_lines(order)))
    paid = captured + Decimal(order.gift_card_amount.amount)
    settled = paid >= price - PAYMENT_AMOUNT_TOLERANCE
    return refunded >= (min(paid, price) if settled else price)


def _not_issuable_reason(order: Order) -> str:
    return _(
        "A retail receipt is issued for a receipt order from shipment "
        "on, or before pickup with movement indication. "
        "Order #%(order_id)s is %(doc)s, status %(status)s."
    ) % {
        "order_id": order.id,
        "doc": order.get_document_type_display(),
        "status": order.get_status_display(),
    }


def _refused_by_the_order(
    order: Order, existing: Invoice | None, *, issuable: bool
) -> str | None:
    """Why *order*, by its own row, gets no receipt: :func:`receipt_issuable`
    rejects it, or it had closed unpaid (``order.closed_unpaid``), so no sale
    took place. The cut-off is the one of :func:`refunded_before_receipt`: a
    receipt that existed when the order closed (*existing*) is still sent, and
    the close is credited on it."""
    if not issuable:
        return _not_issuable_reason(order)
    if had_closed_unpaid(order, by=existing.created_at if existing else None):
        return _(
            "Order #%(order_id)s closed unpaid, so there is no sale to document."
        ) % {"order_id": order.id}
    return None


def _fully_refunded_reason(order: Order) -> str:
    return _(
        "Order #%(order_id)s was refunded in full before its "
        "receipt was issued, so there is no sale to document."
    ) % {"order_id": order.id}


def canceled_reason(order: Order) -> str:
    """Why nothing is issued or sent by itself for an order whose receipt is
    canceled in myDATA (:func:`canceled_receipt`)."""
    return _(
        "The receipt of order #%(order_id)s was canceled in myDATA. Only "
        "you can issue another."
    ) % {"order_id": order.id}


def receipt_refusal(
    order: Order, existing: Invoice | None = None
) -> str | None:
    """Why the platform will not issue a receipt for *order* now, or
    ``None`` when it will."""
    issuable = receipt_issuable(order)
    if (
        existing is not None
        and existing.mydata_status == MyDataStatus.CANCELED
        and issuable
    ):
        return canceled_reason(order)
    registered = existing is not None and existing.mydata_mark
    return _refusal(
        order,
        existing,
        refunded=Decimal(0)
        if registered
        else refunded_before_receipt(
            order, before=existing.created_at if existing else None
        ),
        captured=PaymentLedger.captured(order),
        issuable=issuable,
        platform_issues=mydata_config.load_config().is_ready(),
    )


def _refusal(
    order: Order,
    existing: Invoice | None,
    *,
    refunded: Decimal,
    captured: Decimal,
    platform_issues: bool,
    issuable: bool,
) -> str | None:
    """The one rule for a receipt that is not registered yet, by what its
    caller read: what was paid back before it (*refunded*), what was received
    (*captured*), and whether the platform issues the store's receipts
    (*platform_issues*). A press reads them for one order
    (:func:`receipt_refusal`), the list for all of them at once
    (:func:`sales_without_receipt`)."""
    if (
        why := _refused_by_the_order(order, existing, issuable=issuable)
    ) is not None:
        return why
    if _is_the_whole_sale(order, refunded, captured):
        return _fully_refunded_reason(order)
    if not platform_issues:
        return _(
            "This store issues its receipts outside the platform, "
            "so no receipt is created for order #%(order_id)s."
        ) % {"order_id": order.id}
    return None


def receipt_blockers(order: Order) -> str:
    """Decide any unallocated credit sources of *order* under its lock and
    describe what still keeps its receipt waiting, or ``""`` when nothing
    does."""
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        credit_allocation.allocate_order(locked)
        waiting = credit_allocation.undecided(locked)
    if waiting:
        return credit_blockers.describe_blockers(order)
    return ""


def refuse_unless_issuable(order: Order, existing: Invoice | None) -> None:
    """Refuse an order that its own row lets have no receipt."""
    if (
        why := _refused_by_the_order(
            order, existing, issuable=receipt_issuable(order)
        )
    ) is not None:
        raise ReceiptNotIssuable(why)


def refuse_if_fully_refunded(order: Order, existing: Invoice | None) -> None:
    """Refuse a receipt that would document nothing: everything was
    returned before its row was created. Applies to any receipt not yet
    registered (a new one, or a row whose render is being retried); one with
    a MARK is frozen."""
    if (existing is None or not existing.mydata_mark) and (
        fully_refunded_before_receipt(order, existing)
    ):
        raise ReceiptNotIssuable(_fully_refunded_reason(order))
