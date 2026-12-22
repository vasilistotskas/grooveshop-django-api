"""The orders and helpers the refund-by-lines tests share."""

from __future__ import annotations

from decimal import Decimal

from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from djmoney.money import Money

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting.invoicing import (
    generate_invoice,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
)
from order.models.invoice import MyDataStatus
from order.tasks.mydata import (
    send_invoice_to_mydata,
)
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.orders import courier_cash_order
from vat.factories import VatFactory

PI = "pi_lines"
VIVA_PAYMENT = "b1a3067c-321b-4ec6-bc9d-1778aef2a19d"


def euros(amount: str | Decimal) -> Money:
    return Money(Decimal(amount), "EUR")


def lines_order(
    *,
    lines=(("24", "60.00", 1), ("13", "40.00", 1)),
    shipping="0.00",
    provider="stripe",
    paid_online=True,
    gift="0.00",
    **kwargs,
):
    """An order with one line per ``(vat rate, unit price, quantity)``,
    paid in full: online (the capture on the ledger) or on delivery."""
    goods = sum(Decimal(price) * qty for _rate, price, qty in lines)
    total = goods + Decimal(shipping)
    paid = total - Decimal(gift)
    kwargs.setdefault("document_type", OrderDocumentTypeEnum.RECEIPT)
    kwargs.setdefault("status", OrderStatus.DELIVERED)
    reference = kwargs.get("payment_id") or (
        PI if provider == "stripe" else VIVA_PAYMENT
    )
    if paid_online:
        kwargs.setdefault(
            "pay_way", PayWayFactory.create_online_payment(provider)
        )
        kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
        kwargs.setdefault("payment_id", reference)
        kwargs.setdefault("payment_method", provider)
    else:
        kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
        kwargs.setdefault("payment_id", "")
        kwargs.setdefault("payment_method", "")
    order = (
        OrderFactory(num_order_items=0, **kwargs)
        if paid_online
        else courier_cash_order(**kwargs)
    )
    Order.objects.filter(pk=order.pk).update(
        shipping_price=euros(shipping),
        payment_method_fee=euros("0.00"),
        amount_due=euros(paid),
        gift_card_amount=euros(gift),
    )
    for rate, price, quantity in lines:
        OrderItemFactory(
            order=order,
            product=ProductFactory(vat=VatFactory(value=Decimal(rate))),
            price=euros(price),
            quantity=quantity,
            # The factory restocks a random tenth of its lines.
            is_refunded=False,
        )
    if paid_online:
        PaymentTransactionFactory(
            order=order,
            provider=provider,
            amount=euros(paid),
            provider_reference=reference,
        )
    else:
        PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.COD_COLLECTION,
            provider="acs_cod",
            provider_reference=f"VOUCHER-{order.pk}",
            amount=euros(paid),
        )
    if Decimal(gift) > 0:
        card = GiftCardFactory(initial_value=euros(gift))
        GiftCardTransaction.objects.create(
            gift_card=card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(gift),
            order=order,
        )
    order.refresh_from_db()
    return order


def sold_item(order, rate: str):
    return order.items.get(vat_rate=Decimal(rate))


def allocated_lines():
    """The allocation rows of refunds by lines (a goodwill refund has none
    for a line)."""
    return CreditAllocation.objects.filter(item__isnull=False)


def issue_receipt(order) -> Invoice:
    generate_invoice(order)
    send_invoice_to_mydata(order.id)
    invoice = Invoice.objects.get(order=order)
    assert invoice.mydata_status == MyDataStatus.CONFIRMED
    return invoice


def category_gross(credit) -> dict[str, Decimal]:
    """The gross a sent credit holds per myDATA VAT category (1 is 24%,
    2 is 13%)."""
    gross: dict[str, Decimal] = {}
    for line in credit.lines:
        gross[line.category] = gross.get(line.category, Decimal(0)) + (
            line.net + line.vat
        )
    return gross


CAT_24, CAT_13 = "1", "2"


def dialog_request(staff, data):
    request = RequestFactory().post(
        "/admin/order/order/", {"_form_submitted": "true", **data}
    )
    request.user = staff
    request.session = {}
    request._messages = FallbackStorage(request)
    return request
