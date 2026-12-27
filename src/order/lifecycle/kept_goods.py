"""An order that closed unpaid while its customer kept the goods and paid.

Staff say so once the courier's cash is on the ledger, and the sale is put
back: the receipt, the turnover, the payment, the status and the stock in one
transaction. The cases and the law's words: ``docs/order/kept-goods.md``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.i18n import store_language
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.mydata import config as mydata_config
from order.closed_unpaid import had_closed_unpaid
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.inventory.stock import StockManager
from order.lifecycle.service import OrderLifecycleService
from order.models.credit_allocation import CreditAllocation
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus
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
from order.payments.overcharge import Overcharge
from order.payments.payment_ledger import PaymentLedger
from order.payments.stored_value import StoredValues
from order.signals import order_paid, order_sale_restored
from product.models.product import Product

logger = logging.getLogger(__name__)


class Document(Enum):
    """The document the sale has once it is put back."""

    #: The platform issues a new receipt.
    NEW = "new"
    #: The first receipt was never credited, and is the sale's.
    FIRST = "first"
    #: The platform issues none for this order: the store does.
    BY_THE_STORE = "by_the_store"


class KeptGoodsRefused(Exception):
    """The sale is not put back now; the message says why, for staff."""


@dataclass(frozen=True)
class KeptSale:
    """What putting the sale of an order back means, for staff to read before
    they do."""

    #: The cash of the couriers, less what was paid back.
    held: Money
    #: What went back onto gift cards: the customer has it and the goods.
    gift_card_returned: Money
    points_returned: int
    #: Units on the shelf again, which are taken off it.
    units_back: int
    document: Document


def _collections(order: Order) -> Any:
    return PaymentTransaction.objects.filter(
        order=order, kind=PaymentTransactionKind.COD_COLLECTION
    )


def is_offered(order: Order) -> bool:
    """Whether *order* closed unpaid and holds cash a courier collected for
    it: it takes the money only as it hands the goods over."""
    return (
        had_closed_unpaid(order)
        and _collections(order).exists()
        and PaymentLedger.refundable(order) > 0
    )


def refusal(order: Order) -> StrOrPromise | None:
    """Why the sale of *order* is not put back now, or ``None``."""
    if order.sale_restored_at is not None:
        return _("The sale of this order was put back already.")
    if not is_offered(order):
        return _(
            "The order holds no cash that a courier collected after it closed "
            "unpaid, so nothing says that its goods were sold."
        )
    if RefundAttempt.objects.live().filter(order=order).exists() or (
        PaymentLedger.dispute_open(order, order.metadata)
    ):
        return _(
            "A refund of this order has no result yet, or a dispute is open. "
            "Settle it first: the new receipt is for what the store keeps."
        )
    if ReturnReceipt.objects.live().filter(order=order).exists():
        return _(
            "A return receipt was issued for this order: the store declared "
            "to myDATA that its goods came back. If they did not, cancel it "
            "in myDATA first."
        )
    receipt = Invoice.objects.of(order)
    if (
        receipt is not None
        and receipt.cancel_requested_at is not None
        and receipt.mydata_status != MyDataStatus.CANCELED
    ):
        return _(
            "The receipt of this order waits to be canceled in myDATA. The "
            "order's history says what it waits for: try again after it."
        )
    return None


def describe(order: Order) -> KeptSale:
    stored = StoredValues.stored_value(order)
    currency = order.amount_due.currency
    return KeptSale(
        held=Money(PaymentLedger.refundable(order), currency),
        gift_card_returned=Money(stored.gift_card_returned, currency),
        points_returned=stored.points_restored,
        units_back=sum(units for _key, units in _units_put_back(order)),
        document=_document_of(order),
    )


def _document_of(order: Order) -> Document:
    receipt = Invoice.objects.of(order)
    if receipt is not None and not _is_undone(receipt):
        return Document.FIRST
    if (
        order.document_type == OrderDocumentTypeEnum.RECEIPT
        and mydata_config.load_config().is_ready()
    ):
        return Document.NEW
    return Document.BY_THE_STORE


def _credit_of_the_close(receipt: Invoice) -> RetailCredit | None:
    return (
        RetailCredit.objects.filter(
            invoice=receipt, reason=CreditReason.SETTLEMENT
        )
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .first()
    )


def _is_undone(receipt: Invoice) -> bool:
    """Whether *receipt* documents no sale any more: the close credited it, or
    it was canceled in myDATA."""
    return (
        receipt.mydata_status == MyDataStatus.CANCELED
        or _credit_of_the_close(receipt) is not None
    )


@transaction.atomic
def customer_kept_the_goods(order: Order, *, user: Any = None) -> Order:
    """Put the sale of *order* back, on the word of *user*, a staff member
    (``None``: a command run by hand).

    Everything is judged under the order's lock. Raises
    :class:`KeptGoodsRefused`, with nothing changed.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)
    if (why := refusal(order)) is not None:
        raise KeptGoodsRefused(str(why))
    closed_at = order.closed_unpaid_at
    order.sale_restored_at = timezone.now()

    undone = _supersede_the_receipt(order)
    # What went back since the close owed no credit, because the close had
    # credited it all. It was of a sale after all: decided again, now that no
    # receipt holds it (the new one is issued for the rest) or the first one
    # does (each is credited on it).
    _name_what_the_cancel_gave_back(order)
    CreditAllocation.objects.filter(
        order=order, moved_at__gte=closed_at, amount=0
    ).delete()

    was = order.status
    OrderLifecycleService.suppress_customer_status_notifications(
        order, OrderStatus.DELIVERED
    )
    order.status = OrderStatus.DELIVERED
    order.status_updated_at = order.sale_restored_at
    if order.shipped_at is None:
        # Canceled before it was marked as shipped: it left all the same, and
        # counts from now, by the one moment.
        order.shipped_at = order.sale_restored_at
    collection = _collections(order).latest("created_at", "pk")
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
    _take_the_units_off_again(order, user)

    _note(order, was=was, undone=undone)
    order_sale_restored.send(sender=Order, order=order)
    order_paid.send(sender=Order, order=order)
    logger.info(
        "Order %s: its sale is put back, the customer kept the goods", order.pk
    )
    return OrderLifecycleService.maybe_advance_to_completed(
        order, silent_for_customer=True
    )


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


def _units_put_back(order: Order) -> list[tuple[tuple[int, int | None], int]]:
    """The units of *order* that went back into stock, by product and order
    line: a cancel names no line, a restock does. By product, the order every
    path locks them in."""
    return [
        ((row["product_id"], row["order_item_id"]), row["units"])
        for row in StockLog.objects.filter(
            order=order, operation_type=StockLog.OPERATION_INCREMENT
        )
        .values("product_id", "order_item_id")
        .annotate(units=Sum("quantity_delta"))
        .order_by("product_id", "order_item_id")
    ]


def _take_the_units_off_again(order: Order, user: Any) -> None:
    put_back = _units_put_back(order)
    StockManager.lock_products(product for (product, _line), _units in put_back)
    products = Product.objects.in_bulk(
        [product for (product, _line), _units in put_back]
    )
    for (product, line), units in put_back:
        StockManager.adjust_stock(
            products[product],
            -units,
            reason=f"Order {order.pk}: the customer kept the goods",
            performed_by=user,
            order_id=order.pk,
            order_item_id=line,
        )
    OrderItem.objects.filter(order=order).exclude(refunded_quantity=0).update(
        refunded_quantity=0, is_refunded=False
    )


def _note(
    order: Order,
    *,
    was: str,
    undone: Invoice | None,
) -> None:
    """What was done and what is left for the store to do, in its history."""
    now = describe(order)
    credit = _credit_of_the_close(undone) if undone is not None else None
    with translation.override(store_language()):
        said = [
            gettext(
                "The customer kept the goods and paid %(amount)s, so the sale "
                "is put back: the order was “%(status)s”."
            )
            % {
                "amount": now.held,
                "status": OrderStatus(was).label,
            }
        ]
        if undone is not None and credit is not None:
            said.append(
                gettext(
                    "Receipt %(receipt)s was credited when the order closed "
                    "(%(credit)s, %(date)s), so the sale gets a new receipt. "
                    "If the credit is in another VAT period than the new "
                    "receipt, amend the VAT return of the credit's period."
                )
                % {
                    "receipt": undone.invoice_number,
                    "credit": credit.credit_number,
                    "date": date_format(credit.issue_date),
                }
            )
        elif undone is not None:
            said.append(
                gettext(
                    "Receipt %(receipt)s was canceled in myDATA, so the sale "
                    "gets a new receipt."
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
        if now.document is Document.BY_THE_STORE:
            said.append(
                gettext(
                    "The platform issues no document for this order: issue "
                    "the sale's yourself."
                )
            )
    OrderHistory.log_note(order=order, note=" ".join(said))
