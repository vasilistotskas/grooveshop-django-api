"""An order whose sale was undone while its customer kept the goods and paid.

It closed unpaid, or all that had been paid for it went back, and then a
courier collected cash for it. Staff say that the goods stayed once that cash is
on the ledger, and the sale is put back: the receipt, the turnover, the payment,
the status and the stock in one transaction. The cases and the law's words:
``docs/order/kept-goods.md``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet, Sum
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.i18n import store_language
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting import cancel_claim, open_cancel, return_documents
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.mydata import config as mydata_config
from order.accounting.mydata.persistence import persist_withdrawn
from order.accounting.mydata.types import ERROR_GOODS_KEPT
from order.closed_unpaid import had_closed_unpaid
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import RECEIVED_STATUSES, OrderStatus
from order.inventory.stock import StockManager
from order.lifecycle.service import OrderLifecycleService
from order.models.chargeback_decision import ChargebackDecision
from order.models.credit_allocation import CreditAllocation
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus, held_by_aade_q
from order.models.item import OrderItem
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.models.retail_credit import CreditReason, RetailCredit
from order.models.return_receipt import ReturnReceipt
from order.models.stock_log import StockLog
from order.models.withdrawal import OrderWithdrawalItem
from order.payments.ledger_sums import Cut
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.payments.stored_value import StoredValues
from order.refunds.refund_lines import (
    NO_UNITS,
    paid_units,
)
from order.signals import order_paid, order_sale_restored
from product.models.product import Product

logger = logging.getLogger(__name__)


class Document(Enum):
    """The document the sale has once it is put back."""

    #: The platform issues a new receipt by itself.
    NEW = "new"
    #: A new receipt, which staff of a store that issues by hand press for.
    NEW_BY_HAND = "new_by_hand"
    #: The first receipt was never credited, and is the sale's.
    FIRST = "first"
    #: The platform issues none for this order: the store does.
    BY_THE_STORE = "by_the_store"


class KeptGoodsRefused(Exception):
    """The sale is not put back now; the message says why, for staff."""


@dataclass(frozen=True)
class RestockedLine:
    """An order line staff had put units of back on the shelf."""

    pk: int
    product: int
    name: str
    quantity: int
    #: Units on the shelf again.
    restocked: int
    #: Those that certainly came back: a refund by lines paid for as many.
    came_back: int

    @property
    def asked(self) -> bool:
        """Whether somebody has to say how many of the rest did."""
        return self.came_back < self.restocked


@dataclass(frozen=True)
class KeptSale:
    """What putting the sale of an order back means, for staff to read before
    they do."""

    #: The cash of the couriers, less what was paid back.
    held: Money
    #: What went back onto gift cards: the customer has it and the goods.
    gift_card_returned: Money
    points_returned: int
    #: Units the cancel put on the shelf again, which are taken off it.
    units_back: int
    #: The lines staff restocked beyond what a refund by lines paid for:
    #: :func:`customer_kept_the_goods` must be told how many units came back
    #: (``came_back``).
    unclear: tuple[RestockedLine, ...]
    document: Document


def _cash_for_the_goods(order: Order) -> PaymentTransaction | None:
    """The cash a courier collected for the goods of *order* although its sale
    had been undone, and that the store still holds some of: it takes the
    money only as it hands the goods over. The sale was undone when the order
    closed unpaid, or when all that had been paid for it had gone back
    (``Overcharge.cash_after_all_went_back``)."""
    if not had_closed_unpaid(order):
        return Overcharge.cash_after_all_went_back(order)
    return next(
        (
            balance.charge
            for balance in reversed(PaymentLedger.balances(order))
            if balance.charge.kind == PaymentTransactionKind.COD_COLLECTION
        ),
        None,
    )


def is_offered(order: Order) -> bool:
    """Whether staff may say of *order* that its customer kept the goods
    (:func:`_cash_for_the_goods`)."""
    return _cash_for_the_goods(order) is not None


def _cash_held(order: Order) -> Decimal:
    """What the store still holds of the couriers' cash."""
    return sum(
        (
            balance.refundable
            for balance in PaymentLedger.balances(order)
            if balance.charge.kind == PaymentTransactionKind.COD_COLLECTION
        ),
        Decimal(0),
    )


def refusal(order: Order) -> StrOrPromise | None:
    """Why the sale of *order* is not put back now, or ``None``."""
    if order.sale_restored_at is not None:
        return _("The sale of this order was put back already.")
    if not is_offered(order):
        return _(
            "The order holds no cash that a courier collected after it closed "
            "unpaid, or after all that had been paid for it went back, so "
            "there is no sale to put back. If the customer paid too much, "
            "refund what is above the order."
        )
    if RefundAttempt.objects.live().filter(order=order).exists() or (
        PaymentLedger.dispute_open(order, order.metadata)
    ):
        return _(
            "A refund of this order has no result yet, or a dispute is open. "
            "Settle it first: the new receipt is for what the store keeps."
        )
    # Before any document is read: an act that ends meanwhile has written what
    # it did, and one that starts now waits for the order's row.
    if cancel_claim.under_way(
        order.pk, _credits_in_force(Invoice.objects.of(order))
    ):
        return _(
            "A document of this order is being sent to myDATA or canceled "
            "there at this moment. Try again in a few minutes."
        )
    if ReturnReceipt.objects.held_by_aade().filter(order=order).exists():
        return _(
            "A return receipt was issued for this order: the store declared "
            "to myDATA that its goods came back. If they did not, cancel it "
            "in myDATA first."
        )
    if (
        Order.objects.awaiting_chargeback_decision()
        .filter(pk=order.pk)
        .exists()
    ):
        return _(
            "A dispute of this order was lost, and nobody has said yet whether "
            "its goods came back. Press “%(action)s” first."
        ) % {"action": _("Settle chargeback (goods)")}
    receipt = Invoice.objects.of(order)
    if receipt is None:
        return None
    credits_in_force = _credits_in_force(receipt)
    if (why := open_cancel.why_wait(receipt, *credits_in_force)) is not None:
        return why
    if not had_closed_unpaid(order):
        return _refused_by_what_went_back(order, receipt, credits_in_force)
    settlement = _credit_of_the_close(credits_in_force)
    if settlement is None:
        return None
    if settlement.mydata_mark is None:
        if _may_be_held(settlement):
            return _(
                "myDATA has not answered whether it holds credit document "
                "%(credit)s, so it is not known whether the receipt still "
                "stands there. %(asks)s"
            ) % {
                "credit": settlement.credit_number,
                "asks": open_cancel.who_asks(),
            }
        # Certainly not held: withdrawn by the step, and the receipt stands.
        return None
    if mydata_config.load_config().is_ready() and any(
        credit.mydata_mark is None for credit in credits_in_force
    ):
        return _(
            "The credit document of a refund of this order is not registered "
            "in myDATA yet, so the first receipt still stands there for that "
            "amount. Press “%(action)s”, correct what myDATA refuses, and try "
            "again."
        ) % {"action": _("Issue credit documents (myDATA)")}
    return None


def _refused_by_what_went_back(
    order: Order, receipt: Invoice, credits_in_force: list[RetailCredit]
) -> StrOrPromise | None:
    """:func:`refusal` of an order whose payment had gone back, by its
    documents: the sale before is undone on them, or nothing of it was. A
    receipt that stands in part would document that part a second time beside
    the new one."""
    if _is_undone(receipt) or (
        not credits_in_force
        and not _of_the_sale_before(order, Cut(receipt.created_at))
        .filter(goods_claimed__gt=0)
        .exists()
    ):
        return None
    credited = _registered(credits_in_force, receipt)
    stands = _(
        "Receipt %(receipt)s still stands for %(left)s, so a new receipt "
        "beside it would document that part twice. If a refund of this order "
        "has no credit document registered in myDATA yet, press “%(action)s”, "
        "correct what myDATA refuses, and try again."
    ) % {
        "receipt": receipt.invoice_number,
        "left": receipt.total - credited,
        "action": _("Issue credit documents (myDATA)"),
    }
    by_hand = (
        _(
            "If each has one, a lost dispute took back a payment whose goods "
            "the customer kept. The receipt stands for those goods, and only "
            "what was credited needs a receipt: issue one yourself for "
            "%(credited)s, not for the whole cash. The order then stays in "
            "“Orders paid twice”."
        )
        if ChargebackDecision.objects.filter(
            chargeback__order=order, goods_returned=False
        ).exists()
        else _(
            "If each has one, a part that did not go back still stands, one "
            "paid by gift card for example. Issue a receipt yourself for what "
            "was credited, %(credited)s. The order then stays in “Orders paid "
            "twice”."
        )
    ) % {"credited": credited}
    return f"{stands} {by_hand}"


def _registered(
    credits_in_force: list[RetailCredit], receipt: Invoice
) -> Money:
    """What the credits that AADE holds took off *receipt*."""
    return sum(
        (
            credit.total
            for credit in credits_in_force
            if credit.mydata_mark is not None
        ),
        Money(0, receipt.currency),
    )


def _of_the_sale_before(
    order: Order, before: Cut
) -> QuerySet[CreditAllocation]:
    """What gave back the payment of the sale before, up to the cut *before*:
    the refunds of its money, and the disputes lost over it. Not what went
    onto gift cards: the customer has that and the goods."""
    return CreditAllocation.objects.filter(
        Q(
            decision__in=ChargebackDecision.objects.filter(
                before.earlier("chargeback__")
            )
        )
        | Q(decision__isnull=True, moved_at__lt=before.moment),
        order=order,
    ).exclude(refund_attempt__kind=RefundAttemptKind.STORED_VALUE)


def _of_other_money(
    order: Order, closed_at: datetime
) -> QuerySet[CreditAllocation]:
    """What gave back, since *order* closed unpaid at *closed_at*, money that the
    sale is not put back for: every payment but the couriers' cash that is still
    held, in whole or in part. Not what went onto gift cards."""
    still_held = [
        balance.charge.pk
        for balance in PaymentLedger.balances(order)
        if balance.charge.kind == PaymentTransactionKind.COD_COLLECTION
    ]
    return (
        CreditAllocation.objects.filter(order=order, moved_at__gte=closed_at)
        .exclude(refund_attempt__kind=RefundAttemptKind.STORED_VALUE)
        .exclude(refund_attempt__charge__in=still_held)
        .exclude(refund__charge__in=still_held)
    )


def _may_be_held(credit: RetailCredit) -> bool:
    return RetailCredit.objects.filter(held_by_aade_q(), pk=credit.pk).exists()


def describe(order: Order) -> KeptSale:
    stored = StoredValues.stored_value(order)
    currency = order.amount_due.currency
    lines = restocked_lines(order)
    return KeptSale(
        held=Money(_cash_held(order), currency),
        gift_card_returned=Money(stored.gift_card_returned, currency),
        points_returned=stored.points_restored,
        units_back=_put_back_by_the_cancel(order).total(),
        unclear=tuple(line for line in lines if line.asked),
        document=_document_of(order),
    )


def _document_of(order: Order) -> Document:
    receipt = Invoice.objects.of(order)
    if receipt is not None and not _is_undone(receipt):
        return Document.FIRST
    if (
        order.document_type == OrderDocumentTypeEnum.RECEIPT
        and (config := mydata_config.load_config()).is_ready()
    ):
        return (
            Document.NEW
            if config.issues_automatically()
            else Document.NEW_BY_HAND
        )
    return Document.BY_THE_STORE


def left_to_do(order: Order) -> StrOrPromise | None:
    """What staff still have to do for the document of a sale that was put
    back, or ``None``."""
    match _document_of(order):
        case Document.NEW_BY_HAND:
            return _("The sale has no receipt yet: press “%(action)s”.") % {
                "action": _("Issue receipt (myDATA)")
            }
        case Document.BY_THE_STORE:
            return _(
                "The platform issues no document for this order: issue the "
                "sale's yourself."
            )
    return None


def _credits_in_force(receipt: Invoice | None) -> list[RetailCredit]:
    return list(
        RetailCredit.objects.filter(invoice=receipt)
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .order_by("pk")
        if receipt is not None
        else ()
    )


def _credit_of_the_close(
    credits_in_force: list[RetailCredit],
) -> RetailCredit | None:
    return next(
        (
            credit
            for credit in credits_in_force
            if credit.reason == CreditReason.SETTLEMENT
        ),
        None,
    )


def _is_undone(receipt: Invoice) -> bool:
    """Whether *receipt* documents no sale any more: it was canceled in
    myDATA, or credited with documents that AADE holds, by the close of its
    order or refund by refund."""
    if receipt.mydata_status == MyDataStatus.CANCELED:
        return True
    credits_in_force = _credits_in_force(receipt)
    if receipt.order.closed_unpaid_at is not None:
        credit = _credit_of_the_close(credits_in_force)
        return credit is not None and credit.mydata_mark is not None
    return _registered(credits_in_force, receipt) >= receipt.total


@transaction.atomic
def customer_kept_the_goods(
    order: Order,
    *,
    user: Any = None,
    came_back: Mapping[int, int] | None = None,
) -> Order:
    """Put the sale of *order* back, on the word of *user*, a staff member
    (``None``: a command run by hand).

    *came_back* says, for each line of ``KeptSale.unclear`` (its pk), how many
    of its restocked units came back to the store.

    Everything is judged under the order's lock. Raises
    :class:`KeptGoodsRefused`, with nothing changed.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)
    if (why := refusal(order)) is not None:
        raise KeptGoodsRefused(str(why))
    lines = restocked_lines(order)
    stayed = _what_came_back(lines, came_back or {})
    # By the status it has now, which the step changes.
    kept = _put_back_by_the_cancel(order)
    collection = _cash_for_the_goods(order)
    assert collection is not None
    undone_at = order.closed_unpaid_at or collection.created_at
    order.sale_restored_at = timezone.now()

    # AADE does not hold it, or the step was refused.
    for unsent in ReturnReceipt.objects.live().filter(order=order):
        return_documents.withdraw_unsent(
            unsent,
            code=ERROR_GOODS_KEPT,
            because="the customer kept the goods, so no parcel came back",
        )
    withdrawn = _withdraw_the_credit_aade_never_had(order)
    undone = _supersede_the_receipt(order)
    # What gave another payment back says nothing of the sale that the cash
    # paid.
    (
        _of_the_sale_before(order, Cut.at(collection))
        if order.closed_unpaid_at is None
        else _of_other_money(order, order.closed_unpaid_at)
    ).update(sold_again_at=order.sale_restored_at)
    # What went back since the sale was undone owed no credit: the order was
    # for nothing. It was of a sale after all: decided again, now that no
    # receipt holds it (the new one is issued for the rest) or the first one
    # does (each is credited on it).
    _name_what_the_cancel_gave_back(order)
    CreditAllocation.objects.filter(
        order=order,
        moved_at__gte=undone_at,
        amount=0,
        sold_again_at__isnull=True,
    ).delete()

    was = order.status
    if was not in RECEIVED_STATUSES:
        OrderLifecycleService.suppress_customer_status_notifications(
            order, OrderStatus.DELIVERED
        )
        order.status = OrderStatus.DELIVERED
        order.status_updated_at = order.sale_restored_at
    if order.shipped_at is None:
        # Canceled before it was marked as shipped: it left all the same, and
        # counts from now, by the one moment.
        order.shipped_at = order.sale_restored_at
    order.payment_method = collection.provider
    order.payment_status = PaymentLedger.refund_status(order)
    order.save(
        update_fields=[
            "sale_restored_at",
            "shipped_at",
            "status",
            "status_updated_at",
            "payment_method",
            "payment_status",
        ]
    )
    credit_allocation.allocate_order(order)
    Overcharge.sync_overcharge(order, collection)
    _take_the_kept_units_off(order, kept, lines, stayed, user)

    _note(order, was=was, undone=undone, withdrawn=withdrawn, user=user)
    order_sale_restored.send(sender=Order, order=order)
    order_paid.send(sender=Order, order=order)
    logger.info(
        "Order %s: its sale is put back, the customer kept the goods", order.pk
    )
    return OrderLifecycleService.maybe_advance_to_completed(
        order, silent_for_customer=True
    )


def _withdraw_the_credit_aade_never_had(order: Order) -> RetailCredit | None:
    """The close's credit that AADE does not hold (it refused it, or was never
    sent it) credited nothing: it is withdrawn and returned, and the receipt it
    was for stands. The customer never had it: only a registered credit is
    emailed."""
    credit = _credit_of_the_close(_credits_in_force(Invoice.objects.of(order)))
    if credit is None or credit.mydata_mark is not None:
        return None
    persist_withdrawn(
        credit,
        code=ERROR_GOODS_KEPT,
        message="Never sent to myDATA: the customer kept the goods.",
    )
    return credit


def _supersede_the_receipt(order: Order) -> Invoice | None:
    """Set the first receipt of *order* aside when it is undone, so that a new
    one can be issued, and return it; any other stands."""
    receipt = Invoice.objects.of(order)
    if receipt is None or not _is_undone(receipt):
        return None
    receipt.superseded_at = order.sale_restored_at
    receipt.save(update_fields=["superseded_at", "updated_at"])
    return receipt


def _name_what_the_cancel_gave_back(order: Order) -> None:
    """A cancel puts the gift cards' money back without a refund
    (``giftcard.signals``), which no receipt is netted by. Record it as the
    refund it was."""
    given_back = GiftCardTransaction.objects.filter(
        order=order,
        kind=GiftCardTransactionKind.REFUND_CREDIT,
        refund_attempt__isnull=True,
    )
    total = given_back.aggregate(total=Sum("amount"))["total"]
    if total:
        given_back.update(
            refund_attempt=RefundAttempt.objects.create(
                order=order,
                kind=RefundAttemptKind.STORED_VALUE,
                status=RefundAttemptStatus.SETTLED,
                amount=Money(total, order.amount_due.currency),
                reason="Given back when the order was canceled",
            )
        )


def _put_back_by_the_cancel(order: Order) -> Counter[int]:
    """Product pk to the units a cancel of *order* put back into stock: all of
    them, before any parcel returns, and naming no line. Only of an order that
    is CANCELED. A restock from before ``StockLog.order_item`` was kept names
    no line either, and is counted by its line (``refunded_quantity``); no line
    of a canceled order can be restocked, so the two never meet."""
    if order.status != OrderStatus.CANCELED:
        return Counter()
    return Counter(
        dict(
            StockLog.objects.filter(
                order=order,
                order_item__isnull=True,
                operation_type=StockLog.OPERATION_INCREMENT,
            )
            .order_by()
            .values_list("product_id")
            .annotate(units=Sum("quantity_delta"))
        )
    )


def restocked_lines(order: Order) -> list[RestockedLine]:
    """The lines staff put units of back on the shelf, and what is known of
    them. A refund by lines says that the units it paid for came back. Of any
    other only a person knows: the goods come first and the refund follows
    (``refund_lines.statement_refund_room``), so one with no refund yet may
    have come back as well. Nor does a refund say it of an order that was paid
    for again: what it paid back was of the sale before."""
    paid = paid_units(order) if order.closed_unpaid_at is not None else {}
    lines = []
    for item in OrderItem.objects.filter(
        order=order, refunded_quantity__gt=0
    ).order_by("sort_order", "pk"):
        came_back = min(
            item.refunded_quantity, paid.get(item.pk, NO_UNITS).total
        )
        lines.append(
            RestockedLine(
                pk=item.pk,
                product=item.product_id,
                name=item.product_name or gettext("Unnamed Product"),
                quantity=item.quantity,
                restocked=item.refunded_quantity,
                came_back=came_back,
            )
        )
    return lines


def _what_came_back(
    lines: list[RestockedLine], told: Mapping[int, int]
) -> dict[int, int]:
    """Line pk to the units that stay on the shelf. Refused while a line
    nobody can judge has no answer, or an impossible one."""
    stayed = {}
    for line in lines:
        units = told.get(line.pk) if line.asked else line.came_back
        if units is None or not line.came_back <= units <= line.restocked:
            raise KeptGoodsRefused(
                gettext(
                    "Say how many of the %(restocked)d restocked units of "
                    "“%(product)s” came back to you: no refund names them."
                )
                % {"restocked": line.restocked, "product": line.name}
            )
        stayed[line.pk] = units
    return stayed


def _take_the_kept_units_off(
    order: Order,
    kept: Counter[int],
    lines: list[RestockedLine],
    stayed: dict[int, int],
    user: Any,
) -> None:
    """*kept*: what the cancel had put back, by product."""
    for line in lines:
        units = stayed[line.pk]
        if units == line.restocked:
            continue
        kept[line.product] += line.restocked - units
        OrderItem.objects.filter(pk=line.pk).update(
            refunded_quantity=units, is_refunded=units == line.quantity
        )
        _lower_the_statements(line, to=units)
    StockManager.lock_products(kept)
    products = Product.objects.in_bulk(kept)
    for product, units in sorted(kept.items()):
        StockManager.adjust_stock(
            products[product],
            -units,
            reason=f"Order {order.pk}: the customer kept the goods",
            performed_by=user,
            order_id=order.pk,
        )


def _lower_the_statements(line: RestockedLine, *, to: int) -> None:
    """The withdrawal statements of *line* never count more units as restocked
    than the line has: the newest gives way first."""
    room = to
    for statement in OrderWithdrawalItem.objects.filter(
        order_item=line.pk, restocked__gt=0
    ).order_by("pk"):
        restocked = min(statement.restocked, room)
        room -= restocked
        if restocked != statement.restocked:
            OrderWithdrawalItem.objects.filter(pk=statement.pk).update(
                restocked=restocked
            )


def _left_before_this_month(
    order: Order, credits_in_force: list[RetailCredit]
) -> bool:
    """Whether the new receipt of *order*, whose payment had gone back, is for
    a parcel that left in an earlier month under no receipt: one that had been
    credited by then (*credits_in_force*) was none."""
    if (
        order.closed_unpaid_at is not None
        or order.shipped_at is None
        or order.invoice is not None
    ):
        return False
    left, now = (
        timezone.localtime(moment)
        for moment in (order.shipped_at, order.sale_restored_at)
    )
    return (left.year, left.month) < (now.year, now.month) and all(
        credit.created_at < order.shipped_at for credit in credits_in_force
    )


def _note(
    order: Order,
    *,
    was: str,
    undone: Invoice | None,
    withdrawn: RetailCredit | None,
    user: Any,
) -> None:
    """What was done, who said so and what is left for the store to do, in its
    history."""
    credits_in_force = _credits_in_force(undone)
    credit = _credit_of_the_close(credits_in_force)
    if order.closed_unpaid_at is None:
        credit = None
    amount = Money(_cash_held(order), order.amount_due.currency)
    with translation.override(store_language()):
        said = [
            gettext(
                "The customer kept the goods and paid %(amount)s, so the sale "
                "is put back: the order was “%(status)s”."
            )
            % {
                "amount": amount,
                "status": OrderStatus(was).label,
            }
        ]
        if user is not None:
            said.append(gettext("Said by %(who)s.") % {"who": user})
        if undone is not None and credit is not None:
            said.append(
                gettext(
                    "Receipt %(receipt)s was credited when the order closed "
                    "(%(credit)s, %(date)s), so the sale needs a new receipt. "
                    "If the credit is in another VAT period than the new "
                    "receipt, the VAT is still due once: amend the return of "
                    "the credit's period so that it does not take the credit "
                    "off. Leave the VAT of the new receipt out of the return "
                    "of its own period."
                )
                % {
                    "receipt": undone.invoice_number,
                    "credit": credit.credit_number,
                    "date": date_format(credit.issue_date),
                }
            )
        elif undone is not None and undone.mydata_status != (
            MyDataStatus.CANCELED
        ):
            said.append(
                gettext(
                    "Receipt %(receipt)s was credited when what had been paid "
                    "went back (%(credits)s), so the sale needs a new receipt."
                )
                % {
                    "receipt": undone.invoice_number,
                    "credits": ", ".join(
                        each.credit_number for each in credits_in_force
                    ),
                }
            )
        elif undone is not None:
            said.append(
                gettext(
                    "Receipt %(receipt)s was canceled in myDATA, so the sale "
                    "needs a new receipt."
                )
                % {"receipt": undone.invoice_number}
            )
            if undone.movement:
                said.append(
                    gettext(
                        "The movement of the goods stays without a document: "
                        "none can be issued after it."
                    )
                )
        if withdrawn is not None:
            said.append(
                gettext(
                    "Credit document %(credit)s was never registered in "
                    "myDATA, so it is withdrawn and receipt %(receipt)s "
                    "stands."
                )
                % {
                    "credit": withdrawn.credit_number,
                    "receipt": withdrawn.invoice.invoice_number,
                }
            )
        if _left_before_this_month(order, credits_in_force):
            said.append(
                gettext(
                    "The VAT of the sale is due for the period the parcel left "
                    "(%(date)s). If the new receipt is in a later VAT period, "
                    "leave its VAT out of the return of that period, and keep "
                    "it in the return of the period the parcel left."
                )
                % {"date": date_format(timezone.localtime(order.shipped_at))}
            )
        if (left := left_to_do(order)) is not None:
            said.append(str(left))
    OrderHistory.log_note(order=order, note=" ".join(said))
