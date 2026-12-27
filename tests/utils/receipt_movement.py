"""Orders, receipts and AADE answers the receipt-with-movement tests share."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from order.accounting.invoicing import (
    generate_invoice,
)
from order.accounting.mydata.exceptions import (
    MyDataTransportError,
)
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.lifecycle.cancel import OrderCancellation
from order.models.history import OrderHistory
from order.models.invoice import Invoice
from order.tasks.mydata import (
    send_invoice_to_mydata,
)
from order.tasks.receipts import (
    generate_order_invoice,
)
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from shipping.models import ShippingProvider
from shipping_acs.factories import AcsShipmentFactory
from tests.utils.mydata import (
    LOADING,
    FakeAade,
    mydata_enabled,
)
from tests.utils.orders import courier_cash_order
from vat.factories import VatFactory


def paid_order(provider: str | None, **kwargs):
    order = OrderFactory(
        num_order_items=0,
        document_type=OrderDocumentTypeEnum.RECEIPT,
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        pay_way=PayWayFactory.create_online_payment(),
        shipping_provider=ShippingProvider.objects.get(code=provider)
        if provider
        else None,
        street="Ερμού",
        street_number="10",
        zipcode="10563",
        city="Αθήνα",
        tracking_number="",
        **kwargs,
    )
    OrderItemFactory(
        order=order,
        product=ProductFactory(vat=VatFactory(value=24)),
        price=Money(Decimal("20.00"), "EUR"),
        quantity=2,
    )
    type(order).objects.filter(pk=order.pk).update(
        shipping_price=Money(0, "EUR"), payment_method_fee=Money(0, "EUR")
    )
    order.refresh_from_db()
    return order


def acs_order(*, voucher: bool = True, **shipment):
    """A paid ACS order; with *voucher*, ACS holds its parcel's voucher,
    and the order its tracking number, as every live-voucher path records
    it."""
    order = paid_order("acs")
    made = AcsShipmentFactory(order=order, with_voucher=voucher, **shipment)
    if voucher:
        type(order).objects.filter(pk=order.pk).update(
            tracking_number=made.voucher_no, shipping_carrier="acs"
        )
        order.refresh_from_db()
    return order


def issue_receipt_of(order, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        generate_order_invoice(order.id)
    return Invoice.objects.get(order=order)


def order_notes(order) -> list[str]:
    return [
        row.new_value["note"]
        for row in OrderHistory.objects.filter(order=order, change_type="NOTE")
    ]


def unanswered_with_movement(order, django_capture_on_commit_callbacks):
    """The receipt issued while myDATA does not answer."""
    with (
        mydata_enabled(),
        FakeAade(),
        patch(
            "order.accounting.mydata.client.MyDataClient.send_invoices",
            side_effect=MyDataTransportError("connection refused"),
        ),
        patch.object(send_invoice_to_mydata, "max_retries", 0),
    ):
        return issue_receipt_of(order, django_capture_on_commit_callbacks)


def unanswered_without_movement(order, *, stopped: bool = False):
    """The receipt issued while the store's dispatch point was set, which
    was cleared before its first send: that send went out plain, and
    unanswered, or, with *stopped*, its worker stopped mid-request (left
    SUBMITTED with no code). Returns the receipt and the payload sent."""

    payloads = []

    def unanswered(xml_bytes):
        payloads.append(xml_bytes)
        if stopped:
            raise RuntimeError("worker stopped")
        raise MyDataTransportError("connection refused")

    with mydata_enabled():
        generate_invoice(order)
    Setting.objects.filter(name__in=LOADING).delete()
    with (
        mydata_enabled(),
        patch(
            "order.accounting.mydata.client.MyDataClient.send_invoices",
            side_effect=unanswered,
        ),
        patch.object(send_invoice_to_mydata, "max_retries", 0),
        pytest.raises(RuntimeError) if stopped else nullcontext(),
    ):
        send_invoice_to_mydata.apply_async(args=[order.id])
    [payload] = payloads
    return Invoice.objects.get(order=order), payload


def untouched_for_a_while(invoice) -> None:
    """Nobody wrote the receipt for an hour, past its send's window
    and past its sends' deadline: its last send, and any send of it left
    undecided, began and ended before that."""
    a_while_ago = timezone.now() - timedelta(hours=1)
    receipt = Invoice.objects.filter(pk=invoice.pk)
    receipt.update(updated_at=a_while_ago)
    receipt.filter(mydata_sent_at__gt=a_while_ago).update(
        mydata_sent_at=a_while_ago
    )
    receipt.filter(mydata_send_deadline__gt=a_while_ago).update(
        mydata_send_deadline=a_while_ago
    )
    receipt.filter(mydata_unanswered_since__gt=a_while_ago).update(
        mydata_unanswered_since=a_while_ago
    )


def emailed(mailoutbox, invoice) -> bool:
    return any(
        attachment[0] == f"{invoice.invoice_number}.pdf"
        for message in mailoutbox
        for attachment in message.attachments
    )


def cod_order():
    order = courier_cash_order(
        document_type=OrderDocumentTypeEnum.RECEIPT,
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.PENDING,
        shipping_provider=ShippingProvider.objects.get(code="acs"),
        street="Ερμού",
        street_number="10",
        zipcode="10563",
        city="Αθήνα",
    )
    OrderItemFactory(
        order=order,
        product=ProductFactory(vat=VatFactory(value=24)),
        price=Money(Decimal("20.00"), "EUR"),
        quantity=1,
    )
    type(order).objects.filter(pk=order.pk).update(
        shipping_price=Money(0, "EUR"),
        payment_method_fee=Money(0, "EUR"),
        tracking_number=AcsShipmentFactory(
            order=order, with_voucher=True
        ).voucher_no,
        shipping_carrier="acs",
    )
    order.refresh_from_db()
    return order


def registered_cod_receipt(django_capture_on_commit_callbacks):
    """A cash-on-delivery ACS order whose receipt, with movement, AADE
    registered when the voucher was created: the parcel has not left."""
    order = cod_order()
    invoice = issue_receipt_of(order, django_capture_on_commit_callbacks)
    assert invoice.mydata_mark is not None
    return order, invoice


def staff_cancel(
    order, django_capture_on_commit_callbacks, *, settle=True, **courier
):
    """A staff cancel; the courier's answer is recorded after it commits,
    and settles the receipt then (``order_shipment_cancel_answered``).
    ``settle=False`` leaves the settling to a worker the test runs itself."""

    with (
        patch("shipping.services.ShippingService.cancel_shipment", **courier),
        nullcontext()
        if settle
        else patch("order.signals.handlers.settle_canceled_receipt"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        OrderCancellation.cancel_order(
            order, "changed my mind", customer_initiated=False
        )


def deferred_on_commit(func, using=None, robust=False):
    """Django's own ``transaction.on_commit``: ``tests/conftest.py`` runs
    commit hooks at once, and these tests need what happens before them."""

    transaction.get_connection(using).on_commit(func, robust)


def stalled(invoice) -> None:
    """The receipt as a sender killed mid-request leaves it: its intent
    stored (SUBMITTED, uid), nothing recorded after it (no code, no
    undecided earlier send), its send begun a while ago and the row
    untouched since."""
    a_while_ago = timezone.now() - timedelta(hours=1)
    Invoice.objects.filter(pk=invoice.pk).update(
        mydata_error_code="",
        mydata_error_message="",
        mydata_unanswered_since=None,
        mydata_sent_at=a_while_ago,
        mydata_send_deadline=a_while_ago,
        updated_at=a_while_ago,
    )


def issued_days_ago(invoice, days: int) -> None:
    movement = dict(invoice.movement)
    movement["dispatch_date"] = (
        timezone.localdate() - timedelta(days=days)
    ).isoformat()
    Invoice.objects.filter(pk=invoice.pk).update(movement=movement)


def registered_cod_receipt_in(django_capture_on_commit_callbacks):
    with mydata_enabled(), FakeAade():
        return registered_cod_receipt(django_capture_on_commit_callbacks)


def listing(*invoices: str) -> bytes:
    """A ``RequestTransmittedDocs`` answer listing *invoices*."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<RequestedDoc xmlns="http://www.aade.gr/myDATA/invoice/v1.0">'
        f"<invoicesDoc>{''.join(invoices)}</invoicesDoc>"
        "</RequestedDoc>"
    ).encode()


def listing_patch(**kwargs):
    return patch(
        "order.accounting.mydata.client.MyDataClient.request_transmitted_docs",
        **kwargs,
    )
