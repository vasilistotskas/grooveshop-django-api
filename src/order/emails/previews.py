"""What the admin preview renders: an unsaved sample of each email's
object, and the real object of a chosen order (``preview_object``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from country.models import Country
from emails.types import RenderEnv
from order.emails.context import NothingToPreview, OrderDispute
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.models import (
    Invoice,
    Order,
    OrderItem,
    OrderWithdrawal,
    OrderWithdrawalItem,
    PaymentTransaction,
    RetailCredit,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from product.models import Product
from shipping.interfaces import get_provider

# ---------------------------------------------------------------------------
# Samples: ``sample(env)`` of each type, an unsaved object graph
# ---------------------------------------------------------------------------

SAMPLE_ORDER_ID = 12345


def sample_order(
    env: RenderEnv,
    *,
    status: str = OrderStatus.PENDING,
    payment_status: str = PaymentStatus.PENDING,
    settlement: str = PaySettlement.ONLINE,
) -> Order:
    """A made-up order that was never saved, with two lines and the totals
    the queries would have annotated."""

    codes = [code for code, _name in settings.LANGUAGES]

    pay_way = PayWay(key="STRIPE", settlement=settlement)
    country = Country(alpha_2="GR")
    for code in codes:
        pay_way.set_current_language(code)
        pay_way.description = "Sample payment method"
        pay_way.instructions = "<div>Sample payment instructions.</div>"
        pay_way.confirmation_note = "<div>Sample confirmation note.</div>"
        country.set_current_language(code)
        country.name = "Greece"
    pay_way.set_current_language(env.language)
    country.set_current_language(env.language)

    lines = []
    for product_id, (name, price, quantity) in enumerate(
        (
            ("Wireless headphones", Decimal("89.99"), 1),
            ("USB-C cable", Decimal("12.99"), 2),
        ),
        start=1,
    ):
        product = Product(id=product_id, slug=slugify(name))
        for code in codes:
            product.set_current_language(code)
            product.name = name
        product.set_current_language(env.language)
        lines.append(
            OrderItem(
                product=product,
                product_name=name,
                price=Money(price, "EUR"),
                quantity=quantity,
            )
        )

    order = Order(
        id=SAMPLE_ORDER_ID,
        user_id=SAMPLE_ORDER_ID,
        status=status,
        payment_status=payment_status,
        first_name="Maria",
        last_name="Papadopoulou",
        email=env.recipient.address,
        phone="+302101234567",
        street="Ermou",
        street_number="12",
        city="Athens",
        zipcode="10563",
        country=country,
        pay_way=pay_way,
        language_code=env.language,
        shipping_price=Money(Decimal("4.90"), "EUR"),
        tracking_number="SAMPLE-TRACKING-0001",
        shipping_carrier="ACS",
        created_at=timezone.now() - timedelta(days=1),
        status_updated_at=timezone.now(),
    )
    items_total = sum(line.total_price.amount for line in lines)
    # What ``Order.total_price_items`` reads instead of a query.
    vars(order).update(
        sample_items=lines, items_total=items_total, items_currencies=["EUR"]
    )
    return order


def sample_refund(env: RenderEnv) -> PaymentTransaction:

    order = sample_order(env, payment_status=PaymentStatus.COMPLETED)
    return PaymentTransaction(
        order=order,
        kind=PaymentTransactionKind.REFUND,
        amount=Money(Decimal("10.00"), "EUR"),
        provider="stripe",
    )


def sample_invoice(env: RenderEnv) -> Any:

    return Invoice(
        order=sample_order(env),
        invoice_number="A-00001",
        issue_date=timezone.localdate(),
        mydata_mark=400000000000001,
    )


def sample_credit(env: RenderEnv) -> Any:

    return RetailCredit(
        order=sample_order(env),
        credit_number="CRD-00001",
        issue_date=timezone.localdate(),
        mydata_mark=400000000000002,
    )


def sample_withdrawal(env: RenderEnv) -> OrderWithdrawal:
    order = sample_order(env, status=OrderStatus.DELIVERED)
    withdrawal = OrderWithdrawal(
        order=order,
        full_name=order.customer_full_name,
        email=env.recipient.address,
        reason="The colour is not what I expected.",
        submitted_at=timezone.now(),
    )
    vars(withdrawal)["sample_lines"] = [
        OrderWithdrawalItem(order_item=line, quantity=line.quantity)
        for line in vars(order)["sample_items"]
    ]
    return withdrawal


def sample_dispute(env: RenderEnv) -> OrderDispute:
    return OrderDispute(
        order=sample_order(env, payment_status=PaymentStatus.COMPLETED),
        dispute_id="dp_sample",
        provider_code="stripe",
    )


# ---------------------------------------------------------------------------
# The preview's real object for each type
# ---------------------------------------------------------------------------


def _latest_transaction(order: Order, kind: str) -> PaymentTransaction | None:
    return order.payment_transactions.filter(kind=kind).order_by("-pk").first()


def _refund_of(order: Order) -> PaymentTransaction:
    refund = _latest_transaction(order, PaymentTransactionKind.REFUND)
    if refund is None:
        raise NothingToPreview(_("This order has no refund to describe."))
    return refund


def _invoice_of(order: Order) -> Any:
    invoice = getattr(order, "invoice", None)
    if invoice is None:
        raise NothingToPreview(_("This order has no receipt to send."))
    return invoice


def _credit_of(order: Order) -> Any:
    credit = order.credit_documents.order_by("-pk").first()
    if credit is None:
        raise NothingToPreview(_("This order has no credit receipt to send."))
    return credit


def _withdrawal_of(order: Order) -> OrderWithdrawal:
    withdrawal = order.withdrawals.order_by("-pk").first()
    if withdrawal is None:
        raise NothingToPreview(_("This order has no withdrawal statement."))
    return withdrawal


def _dispute_of(order: Order) -> OrderDispute:
    chargeback = _latest_transaction(order, PaymentTransactionKind.CHARGEBACK)
    if chargeback is None:
        raise NothingToPreview(_("This order has no dispute to report."))
    return OrderDispute(
        order=order,
        dispute_id=chargeback.provider_reference,
        provider_code=chargeback.provider,
    )


def shipment_of(carrier: str) -> Callable[[Order], Any]:
    def find(order: Order) -> Any:
        shipment = get_provider(carrier).shipment_for_order(order)
        if shipment is None:
            raise NothingToPreview(_("This order has no such shipment."))
        return shipment

    return find


#: The object each type is about, found from an order, for the admin
#: preview of a real order. A type absent here is about the order itself;
#: a carrier's shipment email adds its own (``customer.shipment_email``).
PREVIEW_OBJECTS: dict[str, Callable[[Order], Any]] = {
    "order.refunded": _refund_of,
    "order.receipt_issued": _invoice_of,
    "order.credit_issued": _credit_of,
    "team.dispute_opened": _dispute_of,
    "team.dispute_lost": _dispute_of,
    "order.withdrawal_received": _withdrawal_of,
    "team.withdrawal_received": _withdrawal_of,
}


#: The keys of the types about an order, which the admin previews from a
#: chosen order: ``order.emails.customer`` fills it as it declares them.
ORDER_EMAIL_KEYS: set[str] = set()


def preview_object(key: str, order: Order) -> Any:
    """What the email of type *key* would be about for *order*.

    Raises :class:`NothingToPreview` when the order has no such record, and
    ``KeyError`` for a type that is not about an order
    (``ORDER_EMAIL_KEYS``).
    """
    if key not in ORDER_EMAIL_KEYS:
        raise KeyError(key)
    find = PREVIEW_OBJECTS.get(key)
    return order if find is None else find(order)
