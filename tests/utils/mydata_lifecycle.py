"""The paid receipt orders the myDATA lifecycle tests share."""

from __future__ import annotations

from decimal import Decimal

from djmoney.money import Money

from order.accounting.invoicing import (
    generate_invoice,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.tasks.mydata import (
    cancel_mydata_invoice,
    send_invoice_to_mydata,
)
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.orders import courier_cash_order
from vat.factories import VatFactory

PI = "pi_mydata"


def eur(amount: str) -> Money:
    return Money(Decimal(amount), "EUR")


def paid_receipt_order(
    *,
    lines=(("24", "100.00"),),
    shipping="0.00",
    fee="0.00",
    paid_online=True,
    **kwargs,
):
    """A receipt order with one line per ``(vat rate, gross)`` and, when
    paid online, Stripe's capture of the whole total on the ledger."""
    total = (
        sum(Decimal(gross) for _rate, gross in lines)
        + Decimal(shipping)
        + Decimal(fee)
    )
    kwargs.setdefault("document_type", OrderDocumentTypeEnum.RECEIPT)
    kwargs.setdefault("status", OrderStatus.PROCESSING)
    if paid_online:
        kwargs.setdefault("pay_way", PayWayFactory.create_online_payment())
        kwargs.setdefault("payment_status", PaymentStatus.COMPLETED)
        kwargs.setdefault("payment_id", PI)
        kwargs.setdefault("payment_method", "stripe")
    else:
        kwargs.setdefault("payment_status", PaymentStatus.PENDING)
        kwargs.setdefault("payment_id", "")
        kwargs.setdefault("payment_method", "")
    order = (
        OrderFactory(num_order_items=0, **kwargs)
        if paid_online
        else courier_cash_order(**kwargs)
    )
    Order.objects.filter(pk=order.pk).update(
        shipping_price=eur(shipping),
        payment_method_fee=eur(fee),
        amount_due=eur(str(total)),
    )
    for rate, gross in lines:
        OrderItemFactory(
            order=order,
            product=ProductFactory(vat=VatFactory(value=Decimal(rate))),
            price=eur(gross),
            quantity=1,
        )
    if paid_online:
        PaymentTransactionFactory(
            order=order,
            amount=eur(str(total)),
            provider_reference=order.payment_id,
        )
    order.refresh_from_db()
    return order


def mark_shipped(order) -> None:
    """Move the row to SHIPPED without a save, so no handler runs for it."""
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.SHIPPED)
    order.refresh_from_db()
    # The instance learns the move the way a save would have told it.
    order._original_status = order.status


def registered_receipt_of(order) -> Invoice:
    """The order's registered receipt: issued the way the platform issues
    it, so it carries a MARK from the (fake) AADE."""
    mark_shipped(order)
    generate_invoice(order)
    send_invoice_to_mydata(order.id)
    invoice = Invoice.objects.get(order=order)
    assert invoice.mydata_status == MyDataStatus.CONFIRMED
    return invoice


def cancel_receipt_of(order) -> bool:
    """The task that staff queue for the order's receipt as it is now."""
    receipt = Invoice.objects.in_force().get(order=order)
    return cancel_mydata_invoice(receipt_id=receipt.pk)


def credits_of(order):
    return RetailCredit.objects.filter(order=order).order_by("id")
