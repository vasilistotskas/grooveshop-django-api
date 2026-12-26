"""What the tests of "Send an email again" share: orders and their documents, the
press, and what went out."""

from __future__ import annotations

from datetime import date, timedelta
from functools import partial
from unittest.mock import patch

from django.core import mail
from django.core.files.base import ContentFile
from django.db.models.signals import post_save
from django.utils import timezone
from djmoney.money import Money
from factory.django import mute_signals

from emails.models import EmailSuppression
from emails.optout import address_hash
from order.communications.email_claim import NOTE_OF_EMAIL
from order.communications.send_again import (
    choice_of,
    emails_due,
    send_again,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.factories.payment_transaction import RefundTransactionFactory
from order.models import Order, OrderHistory, PaymentTransaction
from order.models.invoice import Invoice, MyDataStatus
from order.models.retail_credit import CreditReason, RetailCredit
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tests.utils.store_settings import switch_store_settings

ADDRESS = "wrong@example.com"
CORRECTED = "right@example.com"
STAFF = "staff@example.com"
OTHER = "22222222-2222-4222-8222-222222222222"
SHIPPING = "shipping_notification_email_sent"
TRANSPORT = "emails.transport.EmailMultiAlternatives.send"
CASH = PaySettlement.COURIER_CASH
CARD = PaySettlement.ONLINE
TRANSFER = PaySettlement.OFFLINE_TRANSFER
UNPAID = PaymentStatus.PENDING
PAID = PaymentStatus.COMPLETED
BACK = PaymentStatus.REFUNDED
PART_BACK = PaymentStatus.PARTIALLY_REFUNDED
RECEIVED = "order.received"
CONFIRMED = "order.payment_confirmed"


def an_order(
    status=OrderStatus.PROCESSING, payment=PAID, settlement=CASH, **fields
):
    fields = {
        "status": status,
        "payment_status": payment,
        "payment_method": "stripe" if payment in (PAID, PART_BACK) else "",
        "pay_way": PayWayFactory(settlement=settlement),
        "confirmed_at": timezone.now(),
        "language_code": "en",
        "email": ADDRESS,
        "user": None,
        "tracking_number": "",
        "shipping_carrier": "",
        "metadata": {},
        "num_order_items": 0,
        **fields,
    }
    with mute_signals(post_save):
        return OrderFactory(**fields)


def a_shipped_order(**fields):
    return an_order(
        OrderStatus.SHIPPED,
        tracking_number="TRK-1",
        shipping_carrier="ELTA",
        **fields,
    )


def a_refund(order, amount="10.00"):
    return RefundTransactionFactory(
        order=order,
        amount=Money(amount, "EUR"),
        charge__amount=Money("50.00", "EUR"),
    )


def report_failed(refund):
    """The provider reports later that *refund* failed."""
    PaymentTransaction.objects.create(
        order=refund.order,
        kind=PaymentTransactionKind.REFUND_REVERSAL,
        amount=refund.amount,
        provider=refund.provider,
        provider_reference=refund.provider_reference,
        charge=refund.charge,
    )


def a_receipt(order, status=MyDataStatus.CONFIRMED, **fields):
    switch_store_settings(MYDATA_ENABLED=True)
    invoice = Invoice.objects.create(
        order=order,
        invoice_number="INV-1",
        issue_date=date(2026, 3, 15),
        mydata_status=status,
        mydata_mark=400000000000001
        if status == MyDataStatus.CONFIRMED
        else None,
        **fields,
    )
    invoice.document_file.save("receipt.pdf", ContentFile(b"%PDF-issued"))
    return invoice


def a_credit(order, status=MyDataStatus.CONFIRMED):
    credit = RetailCredit.objects.create(
        order=order,
        invoice=order.invoice,
        reason=CreditReason.SETTLEMENT,
        credit_number="CRD-1",
        issue_date=date(2026, 3, 20),
        mydata_status=status,
        mydata_mark=400000000000002,
    )
    credit.document_file.save("credit.pdf", ContentFile(b"%PDF-credit"))
    return credit


def offered_by(order):
    order = Order.objects.select_related("pay_way").get(pk=order.pk)
    return emails_due(order)


def keys(order):
    return [each.type_key for each in offered_by(order)]


def quiet(*statuses):
    return {f"suppress_status_ws_{status}": True for status in statuses}


def choices(order):
    order = Order.objects.select_related("pay_way").get(pk=order.pk)
    return {each.type_key: choice_of(order, each) for each in emails_due(order)}


def press(order, type_key, choice=None):
    """The answer to a dialog opened now, or to one opened before. Its task
    runs at once (``tests/conftest.py``)."""
    return send_again(order.pk, choice or choices(order)[type_key], by=STAFF)


def press_with_no_worker(order, type_key):
    """A press whose task no worker has taken yet: how to run it, under the
    id the press chose."""
    with patch(
        "order.communications.send_again.tenant_celery.dispatch_on_commit"
    ) as queued:
        press(order, type_key)
    task, args, kwargs = queued.call_args.args
    return partial(
        task.apply,
        args=args,
        kwargs=kwargs,
        task_id=queued.call_args.kwargs["task_id"],
    )


def sent_to():
    return [address for message in mail.outbox for address in message.to]


def lines(order):
    return [
        row.new_value
        for row in OrderHistory.objects.filter(
            order=order, new_value__has_key=NOTE_OF_EMAIL
        ).order_by("pk")
    ]


def suppress(address):
    return EmailSuppression.objects.create(
        address_hash=address_hash(address),
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=EmailSuppression.Scope.ALL,
    )


def hours_later(hours):
    return patch(
        "order.communications.email_claim.timezone.now",
        return_value=timezone.now() + timedelta(hours=hours),
    )
