"""The documents myDATA puts in one month and the turnover report in another.

myDATA groups a retail receipt (11.1) and a credit document (11.4) by its
issue date. The turnover report (``order.reporting.turnover``) counts a sale
when the parcel leaves (``Order.shipped_at``) and a return when the money
goes back. The two agree except at a month's edge: a receipt issued on the
30th for a parcel that leaves on the 2nd. :func:`month_edges` names each such
document, so a store and its accountant can reconcile the two totals
(``docs/turnover-report.md``, "Receipts and months").

Which month a document is compared in
    The calendar month, cut to the range the report covers. A range of
    several months compares each one on its own, so an order can be in the
    list of the month its receipt is from and in that of the month its
    parcel left: it is a difference in both.

What counts as a receipt
    One myDATA holds: registered (it has a MARK) and not canceled. A receipt
    myDATA has not registered is in no month there, so its parcel is listed
    among those with none, whatever date the receipt carries. A sale refunded
    in full before its receipt never gets one (``receipt_rules
    .fully_refunded_before_receipt``): when the money went back in the month
    the parcel left, the report counts nothing for it either, so it is in no
    list.

An order whose sale was put back (``Order.sale_restored_at``) is compared twice:
the parcel with the receipt it left on, and the sale as it came in again with
the receipt in force. A receipt and its credit under which nothing had left (the
order was canceled) stay what they were, two documents that only myDATA counts.

A store that issues its receipts outside the platform has none to compare
and gets no lists, whatever receipt rows it holds that were never registered.
Parcels with no receipt are listed only for the time the platform issues the
store's receipts: from the first one registered on, and up to the last when it
no longer does (``MyDataConfig.is_ready``). An invoice order
never has a receipt here (the platform issues no invoices), so it is not one
that waits for it.

Four queries, and one that finds whether there is anything to compare,
however many orders there are.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.db.models import (
    Case,
    Count,
    DateField,
    DateTimeField,
    DecimalField,
    ExpressionWrapper,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    TextChoices,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Greatest, Least, TruncMonth
from django.db.models.lookups import GreaterThanOrEqual
from django.utils.translation import gettext_lazy as _

from giftcard.enum import GiftCardTransactionKind
from giftcard.models import GiftCardTransaction
from order.accounting.mydata import config as mydata_config
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
    PaymentTransaction,
    RetailCredit,
)
from order.models.credit_allocation import CreditAllocationQuerySet
from order.models.invoice import MyDataStatus
from order.models.retail_credit import CreditReason
from order.payments.ledger_sums import RECEIPT_KINDS
from order.payments.payment_ledger import PAYMENT_AMOUNT_TOLERANCE
from order.reporting.turnover import local_date, window

_ZERO = Decimal(0)
_CENT = Decimal("0.01")
_MONEY = DecimalField(max_digits=14, decimal_places=2)


class Edge(TextChoices):
    """Why a document is in different months, one list each."""

    NOT_LEFT = (
        "not_left",
        _("Receipts whose parcel had not left by the end of the month"),
    )
    EARLIER_RECEIPT = (
        "earlier_receipt",
        _("Parcels that left on a receipt from an earlier month"),
    )
    NO_RECEIPT = (
        "no_receipt",
        _("Parcels whose receipt is from a later month, or that have none"),
    )
    LATE_RECEIPT = (
        "late_receipt",
        _("Receipts issued after the month their parcel left"),
    )
    CANCELED = "canceled", _("Receipts canceled before their parcel left")
    CREDIT = "credit", _("Credit documents for a return of another month")
    RETURN = "return", _("Returns whose credit document is from another month")


@dataclass(frozen=True)
class Entry:
    """One document of a list (or a parcel with none: ``document`` empty)."""

    order_id: int
    document: str
    mark: int | None
    issued: date | None
    left: date | None
    returned: date | None
    gross: Decimal
    vat: Decimal

    @property
    def net(self) -> Decimal:
        return self.gross - self.vat


@dataclass(frozen=True)
class EdgeList:
    edge: Edge
    entries: list[Entry]

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def net(self) -> Decimal:
        return self.gross - self.vat

    @property
    def vat(self) -> Decimal:
        return sum((entry.vat for entry in self.entries), _ZERO)

    @property
    def gross(self) -> Decimal:
        return sum((entry.gross for entry in self.entries), _ZERO)


@dataclass(frozen=True)
class _Range:
    """The report's local days, both ends in, and their aware span."""

    start: date
    end: date

    @property
    def first(self) -> datetime:
        return window(self.start, self.end)[0]

    @property
    def last(self) -> datetime:
        return window(self.start, self.end)[1]

    def __contains__(self, day: date | None) -> bool:
        return day is not None and self.start <= day <= self.end


type _Found = Iterator[tuple[Edge, Entry]]


def _month(field: str) -> TruncMonth:
    """The first day of the month of ``field``, in the store's timezone."""
    return TruncMonth(field, output_field=DateField())


def _day(moment: datetime | None) -> date | None:
    return None if moment is None else local_date(moment)


def _registered(prefix: str = "") -> Q:
    """The documents myDATA holds in force."""
    return Q(
        **{
            f"{prefix}mydata_mark__isnull": False,
            f"{prefix}mydata_status": MyDataStatus.CONFIRMED,
        }
    )


#: The documents issued since their order's sale was put back
#: (``order.lifecycle.kept_goods``): the report counts what they are for from
#: then on.
_SINCE_IT_WAS_PUT_BACK = Q(
    order__sale_restored_at__isnull=False,
    created_at__gte=F("order__sale_restored_at"),
)

#: Orders canceled before their parcel left, whose sale was put back: they
#: count as shipped since then, so nothing had left under their documents from
#: before it.
_SHIPPED_AS_IT_WAS_PUT_BACK = Q(
    order__shipped_at__gte=F("order__sale_restored_at")
)


def _receipts_dated_in(days: _Range) -> _Found:
    """What myDATA counts in these days and the report does not (and the
    receipts canceled before their parcel left, which neither does)."""
    not_left = (
        Q(counted_at__isnull=True)
        | Q(counted_at__gte=days.last)
        | Q(counted_month__gt=F("issue_month"))
    )
    left_before = Q(counted_at__lt=days.first) | Q(
        counted_month__lt=F("issue_month")
    )
    rows = (
        Invoice.objects.filter(
            mydata_mark__isnull=False,
            issue_date__range=(days.start, days.end),
        )
        .annotate(
            issue_month=_month("issue_date"),
            # When the report counts the sale it is for: never, for the
            # receipt of a canceled order that another took the place of.
            counted_at=Case(
                When(
                    _SINCE_IT_WAS_PUT_BACK,
                    then=F("order__sale_restored_at"),
                ),
                When(
                    _SHIPPED_AS_IT_WAS_PUT_BACK,
                    superseded_at__isnull=False,
                    then=Value(None),
                ),
                default=F("order__shipped_at"),
                output_field=DateTimeField(),
            ),
        )
        .annotate(
            counted_month=_month("counted_at"),
            left_at=Case(
                When(counted_at__isnull=False, then=F("order__shipped_at"))
            ),
        )
        .annotate(
            edge=Case(
                When(_registered() & not_left, then=Value(Edge.NOT_LEFT)),
                When(
                    _registered() & left_before,
                    then=Value(Edge.LATE_RECEIPT),
                ),
                When(
                    mydata_status=MyDataStatus.CANCELED,
                    counted_at__isnull=True,
                    then=Value(Edge.CANCELED),
                ),
            )
        )
        .filter(edge__isnull=False)
        .order_by("issue_date", "pk")
        .values_list(
            "edge",
            "order_id",
            "invoice_number",
            "mydata_mark",
            "issue_date",
            "left_at",
            "total",
            "total_vat",
        )
    )
    for edge, order_id, number, mark, issued, left_at, gross, vat in rows:
        yield (
            Edge(edge),
            Entry(
                order_id=order_id,
                document=number,
                mark=mark,
                issued=issued,
                left=_day(left_at),
                returned=None,
                gross=gross,
                vat=vat,
            ),
        )


def _allocated(allocations: CreditAllocationQuerySet, **moved: Any) -> Coalesce:
    """What of an order's sale went back, by the *allocations* a receipt is
    netted by, in the time that *moved* says (lookups on ``moved_at``, and
    ``moved_month``)."""
    amounts = (
        allocations.annotate(moved_month=_month("moved_at"))
        .filter(order=OuterRef("pk"), **moved)
        .order_by()
        .values("order")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    return Coalesce(
        Subquery(amounts, output_field=_MONEY), _ZERO, output_field=_MONEY
    )


def _returns_end(days: _Range) -> Coalesce:
    """Until when what went back is taken off a sale before its receipt: the
    receipt that still waits for myDATA, or the end of these *days*."""
    return Coalesce(OuterRef("receipt_waits_since"), days.last)


def _whole_sale(days: _Range) -> Case:
    """What has to go back for nothing to be left of an order's sale: its
    price, or what paid it when that settled the order a cent short
    (``receipt_rules._is_the_whole_sale``, in SQL). What was captured is cut
    where the returns it is compared with are, at :func:`_returns_end` and the
    month the sale is counted in: money that comes later changes no report of
    a month that is over."""
    captured = Coalesce(
        Subquery(
            PaymentTransaction.objects.annotate(
                captured_month=_month("created_at")
            )
            .filter(
                order=OuterRef("pk"),
                kind__in=RECEIPT_KINDS,
                created_at__lt=_returns_end(days),
                captured_month__lte=OuterRef("counted_month"),
            )
            .order_by()
            .values("order")
            .annotate(total=Sum("amount"))
            .values("total"),
            output_field=_MONEY,
        ),
        _ZERO,
        output_field=_MONEY,
    )
    paid = ExpressionWrapper(
        captured + F("gift_card_amount"), output_field=_MONEY
    )
    return Case(
        When(
            GreaterThanOrEqual(paid, F("gross") - PAYMENT_AMOUNT_TOLERANCE),
            then=Least(F("gross"), paid, output_field=_MONEY),
        ),
        default=F("gross"),
        output_field=_MONEY,
    )


def _with_their_receipts(
    sales: QuerySet[Order],
    days: _Range,
    issuing: _Range,
    *,
    counted_at: str,
    receipts: QuerySet[Invoice],
) -> QuerySet[Order, Any]:
    """Of *sales*, which the report counts in these days at *counted_at*, the
    ones whose receipt (the first of *receipts*) is of another month or not
    registered, with why (``edge``). ``issuing`` is the time the platform
    issues the store's receipts: outside it a parcel's receipt is elsewhere.

    A sale without a registered receipt is left out when all of it went back
    in the month it is counted in and before any receipt that still waits for
    myDATA: the report counts nothing for it either."""
    earlier = Q(receipt_date__lt=days.start) | Q(
        receipt_month__lt=F("counted_month")
    )
    later = Q(receipt_date__gt=days.end) | Q(
        receipt_month__gt=F("counted_month")
    )
    none_yet = Q(
        receipt_date__isnull=True,
        document_type=OrderDocumentTypeEnum.RECEIPT,
        **{
            f"{counted_at}__gte": issuing.first,
            f"{counted_at}__lt": issuing.last,
        },
    )
    of_order = receipts.filter(order=OuterRef("pk"))

    def of_receipt(field: str) -> Subquery:
        return Subquery(of_order.values(field)[:1])

    return (
        sales.filter(
            **{f"{counted_at}__gte": days.first, f"{counted_at}__lt": days.last}
        )
        .annotate(
            receipt_number=of_receipt("invoice_number"),
            receipt_mark=of_receipt("mydata_mark"),
            receipt_status=of_receipt("mydata_status"),
            receipt_issued=of_receipt("issue_date"),
            receipt_created=of_receipt("created_at"),
        )
        .annotate(
            receipt_date=Case(
                When(
                    receipt_mark__isnull=False,
                    receipt_status=MyDataStatus.CONFIRMED,
                    then=F("receipt_issued"),
                )
            ),
            receipt_waits_since=Case(
                When(
                    receipt_mark__isnull=True,
                    then=F("receipt_created"),
                )
            ),
            counted_month=_month(counted_at),
        )
        .annotate(receipt_month=_month("receipt_date"))
        .annotate(
            edge=Case(
                When(earlier, then=Value(Edge.EARLIER_RECEIPT)),
                When(later | none_yet, then=Value(Edge.NO_RECEIPT)),
            )
        )
        .filter(edge__isnull=False)
        .annotate(
            gross=Sum(
                F("vat_lines__net") + F("vat_lines__vat"), output_field=_MONEY
            ),
            vat=Sum("vat_lines__vat"),
        )
        .order_by(counted_at, "pk")
    )


def _entry(order: Any, *, gross: Decimal, vat: Decimal) -> tuple[Edge, Entry]:
    # A canceled receipt is no receipt of this sale.
    void = order.receipt_status == MyDataStatus.CANCELED
    return (
        Edge(order.edge),
        Entry(
            order_id=order.pk,
            document="" if void else order.receipt_number or "",
            mark=None if void else order.receipt_mark,
            issued=None if void else order.receipt_issued,
            left=_day(order.shipped_at),
            returned=None,
            gross=gross,
            vat=vat,
        ),
    )


def _parcels_that_left_in(days: _Range, issuing: _Range) -> _Found:
    """What the report counts in these days and myDATA does not, worth what
    the report counts it for. A canceled order that counts as shipped since
    its sale was put back is one of :func:`_sales_put_back_in`."""
    orders = (
        _with_their_receipts(
            Order.objects.filter(
                Q(sale_restored_at__isnull=True)
                | Q(shipped_at__lt=F("sale_restored_at"))
            ),
            days,
            issuing,
            counted_at="shipped_at",
            # The receipt the parcel left on: the first that was not canceled
            # in myDATA, also when another took its place since.
            receipts=Invoice.objects.order_by(
                Case(
                    When(mydata_status=MyDataStatus.CANCELED, then=Value(1)),
                    default=Value(0),
                ),
                "created_at",
            ),
        )
        .annotate(
            returned=_allocated(
                CreditAllocation.objects.once_counting(),
                moved_at__gte=days.first,
                moved_at__lt=_returns_end(days),
                moved_month=OuterRef("counted_month"),
            )
        )
        .exclude(
            # A receipt for the sale put back later is none it left on.
            Q(receipt_date__isnull=True)
            | Q(
                sale_restored_at__isnull=False,
                receipt_created__gte=F("sale_restored_at"),
            ),
            returned__gt=0,
            returned__gte=_whole_sale(days),
        )
    )
    for order in orders:
        yield _entry(order, gross=order.gross or _ZERO, vat=order.vat or _ZERO)


def _sales_put_back_in(days: _Range, issuing: _Range) -> _Found:
    """The sales put back in these days (``Order.sale_restored_at``) whose
    receipt in force is of another month, or missing.

    Worth what the report counts then: the sale less all that had gone back.
    Where the first receipt stands, what the receipt is still for: a return
    since the close that is credited on it later counts by its credit."""
    credited = (
        RetailCredit.objects.filter(
            order=OuterRef("pk"), created_at__lt=OuterRef("sale_restored_at")
        )
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .order_by()
        .values("order")
    )

    def on_the_first(field: str) -> Coalesce:
        return Coalesce(
            Subquery(
                credited.annotate(sum=Sum(field)).values("sum"),
                output_field=_MONEY,
            ),
            _ZERO,
            output_field=_MONEY,
        )

    receipts = Invoice.objects.in_force()
    orders = (
        _with_their_receipts(
            Order.objects.all(),
            days,
            issuing,
            counted_at="sale_restored_at",
            receipts=receipts,
        )
        .annotate(
            gone=_allocated(
                CreditAllocation.objects.counting(),
                moved_at__lt=OuterRef("sale_restored_at"),
            ),
            returned=_allocated(
                CreditAllocation.objects.counting(),
                moved_at__gte=OuterRef("sale_restored_at"),
                moved_at__lt=_returns_end(days),
                moved_month=OuterRef("counted_month"),
            ),
            receipt_gross=Subquery(
                receipts.filter(order=OuterRef("pk")).values("total")[:1]
            ),
            receipt_vat=Subquery(
                receipts.filter(order=OuterRef("pk")).values("total_vat")[:1]
            ),
            credited_gross=on_the_first("total"),
            credited_vat=on_the_first("total_vat"),
        )
        .exclude(
            receipt_date__isnull=True,
            returned__gt=0,
            returned__gte=_whole_sale(days) - F("gone"),
        )
    )
    for order in orders:
        if (
            order.receipt_created is not None
            and order.receipt_created < order.sale_restored_at
        ):
            gross = order.receipt_gross - order.credited_gross
            vat = order.receipt_vat - order.credited_vat
        else:
            whole = order.gross or _ZERO
            gross = whole - order.gone
            vat = (
                ((order.vat or _ZERO) * gross / whole).quantize(_CENT)
                if whole
                else _ZERO
            )
        yield _entry(order, gross=gross, vat=vat)


def _return_moment() -> Case:
    """When the report counts the return a credit document is for: the moment
    ``turnover._returns`` books it by, or NULL when it counts none (its order
    never left the store)."""

    def last(rows) -> Subquery:
        return Subquery(
            rows.filter(order=OuterRef("order_id"))
            .order_by("-created_at")
            .values("created_at")[:1]
        )

    onto_gift_cards = GiftCardTransaction.objects.filter(
        kind=GiftCardTransactionKind.REFUND_CREDIT
    )
    refunds = PaymentTransaction.objects.filter(
        kind=PaymentTransactionKind.REFUND
    )
    source = Case(
        When(refund__isnull=False, then=F("refund__created_at")),
        When(
            chargeback__isnull=False,
            then=F("chargeback__decision__decided_at"),
        ),
        When(
            refund_attempt__isnull=False,
            then=last(
                onto_gift_cards.filter(
                    refund_attempt=OuterRef("refund_attempt_id")
                )
            ),
        ),
        # The settlement of an order whose last refund left nothing of the
        # sale.
        default=Greatest(last(onto_gift_cards), last(refunds)),
        output_field=DateTimeField(),
    )
    closed = F("order__closed_unpaid_at")
    return Case(
        When(order__shipped_at__isnull=True, then=Value(None)),
        # What went back until the sale was put back was left out of it then;
        # what goes back later counts by itself.
        When(
            _SINCE_IT_WAS_PUT_BACK,
            then=Greatest(source, F("order__sale_restored_at")),
        ),
        When(_SHIPPED_AS_IT_WAS_PUT_BACK, then=Value(None)),
        # The settlement of a parcel the customer refused.
        When(
            reason=CreditReason.SETTLEMENT,
            order__closed_unpaid_at__isnull=False,
            then=closed,
        ),
        # What was given back after an order closed unpaid is part of the
        # reversal the report made then. PostgreSQL's LEAST skips a NULL.
        default=Least(source, closed),
        output_field=DateTimeField(),
    )


def _credits_and_returns_in(days: _Range) -> _Found:
    """The credit documents dated in another month than their return: one
    in the list of the month myDATA has it in, and in that of the month the
    report took the return off."""
    returned_here = Q(returned_at__gte=days.first, returned_at__lt=days.last)
    dated_here = Q(issue_date__range=(days.start, days.end))
    rows = (
        RetailCredit.objects.filter(_registered())
        .annotate(returned_at=_return_moment())
        .annotate(
            issue_month=_month("issue_date"),
            return_month=_month("returned_at"),
        )
        .filter(
            (dated_here & ~returned_here)
            | (dated_here & Q(returned_at__isnull=True))
            | (returned_here & ~dated_here)
            | (dated_here & returned_here & ~Q(issue_month=F("return_month")))
        )
        .order_by("issue_date", "pk")
        .values_list(
            "order_id",
            "credit_number",
            "mydata_mark",
            "issue_date",
            "order__shipped_at",
            "returned_at",
            "total",
            "total_vat",
        )
    )
    for order_id, number, mark, issued, shipped, returned, gross, vat in rows:
        entry = Entry(
            order_id=order_id,
            document=number,
            mark=mark,
            issued=issued,
            left=_day(shipped),
            returned=_day(returned),
            gross=gross,
            vat=vat,
        )
        if entry.issued in days:
            yield Edge.CREDIT, entry
        if entry.returned in days:
            yield Edge.RETURN, entry


def month_edges(start: date, end: date) -> list[EdgeList] | None:
    """The lists for the local days ``start`` to ``end``, both in, every one
    of them, an empty one too; ``None`` when the store has nothing of its own
    to compare in them: no registered receipt issued, and no document in any
    list."""
    days = _Range(start, end)
    # Only what myDATA registered shows that the platform issues the store's
    # receipts: a store that issues them elsewhere can hold rows never sent.
    own = Invoice.objects.filter(mydata_mark__isnull=False).aggregate(
        first=Min("issue_date"),
        last=Max("issue_date"),
        in_range=Count("pk", filter=Q(issue_date__range=(start, end))),
    )
    if own["first"] is None:
        return None
    ready = mydata_config.load_config().is_ready()
    issuing = _Range(
        own["first"], max(end, own["first"]) if ready else own["last"]
    )

    found: dict[Edge, list[Entry]] = {edge: [] for edge in Edge}
    for rows in (
        _receipts_dated_in(days),
        _parcels_that_left_in(days, issuing),
        _sales_put_back_in(days, issuing),
        _credits_and_returns_in(days),
    ):
        for edge, entry in rows:
            found[edge].append(entry)
    if not own["in_range"] and not any(
        entry.document for entries in found.values() for entry in entries
    ):
        return None
    return [EdgeList(edge, entries) for edge, entries in found.items()]


__all__ = ["Edge", "EdgeList", "Entry", "month_edges"]
