"""What the order-received email says, per way of paying.

The webside owner reviewed a cash-on-delivery confirmation (order 413,
2026-10-16) and asked for:

- the title «Λάβαμε την Παραγγελία σας!», keeping the order number in
  the subject so each order stays its own thread;
- the payment-status row only when the order is paid;
- no "how to complete your payment" box for cash the courier collects:
  it told the shopper to put the order number in a payment reference
  they never write. The box stays where the shopper does have to pay:
  a bank transfer (with the reference line) and BOX NOW's pay-on-the-go,
  paid through the carrier's link (without it);
- a line saying the shopper will hear about the order's progress.

Runs the real task and templates in Greek; only the mail transport is
replaced.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from django.db.models.signals import post_save
from factory.django import mute_signals

from core.utils.tenant_urls import get_tenant_base_url
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.tasks.email import send_order_confirmation_email
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory

pytestmark = pytest.mark.django_db

INSTRUCTIONS = "Πληρώστε στον λογαριασμό GR00 0000 0000 0000."


def _send(
    settlement: PaySettlement,
    payment_status: PaymentStatus = PaymentStatus.PENDING,
    instructions: str = INSTRUCTIONS,
    payment_method: str = "",
) -> tuple[str, str, str]:
    """Send the confirmation for an order, unpaid unless told otherwise;
    return the subject and the text and HTML bodies."""
    pay_way = PayWayFactory(settlement=settlement, active=True)
    for language in ("el", "en"):
        pay_way.set_current_language(language)
        pay_way.instructions = instructions
    pay_way.save()
    with mute_signals(post_save):
        order = OrderFactory.create(
            num_order_items=1,
            pay_way=pay_way,
            language_code="el",
            status=OrderStatus.PENDING,
            payment_status=payment_status,
            payment_method=payment_method,
        )

    with patch("emails.transport.EmailMultiAlternatives") as mail:
        message = MagicMock()
        mail.return_value = message
        assert send_order_confirmation_email(order.id)

    subject, text = (
        mail.call_args.kwargs["subject"],
        mail.call_args.kwargs["body"],
    )
    html = message.attach_alternative.call_args.args[0]
    assert subject == f"Λάβαμε την Παραγγελία σας! — #{order.id}"
    return subject, text, html


@pytest.mark.parametrize(
    ("payment_method", "paid"), [("bank_transfer", True), ("", False)]
)
def test_a_partly_refunded_order_reads_paid_only_when_it_was_paid(
    payment_method, paid
):
    _, text, html = _send(
        PaySettlement.OFFLINE_TRANSFER,
        PaymentStatus.PARTIALLY_REFUNDED,
        payment_method=payment_method,
    )

    for body in (text, html):
        assert ("Κατάσταση πληρωμής" in body) is paid
        assert ("αιτιολογία της πληρωμής" in body) is not paid


def _no_payment_due_now(text: str, html: str) -> None:
    assert "Λάβαμε την Παραγγελία σας!" in html
    assert "ΛΑΒΑΜΕ ΤΗΝ ΠΑΡΑΓΓΕΛΙΑ ΣΑΣ!" in text
    for body in (text, html):
        assert "Κατάσταση πληρωμής" not in body
        assert "αιτιολογία της πληρωμής" not in body
        assert "αναμένουμε την πληρωμή σας" not in body
        assert "Σε αναμονή πληρωμής" not in body
        assert "Ευχαριστούμε — λάβαμε την παραγγελία σας." in body
        assert (
            "Θα ενημερωθείτε με νέο μήνυμα σχετικά με την πορεία της "
            "παραγγελίας σας." in body
        )


def test_cash_to_the_courier_gets_no_payment_instructions():
    _subject, text, html = _send(PaySettlement.COURIER_CASH)

    _no_payment_due_now(text, html)
    for body in (text, html):
        assert INSTRUCTIONS not in body
    assert "Πώς να ολοκληρώσετε την πληρωμή σας" not in html


def test_pay_at_the_locker_keeps_its_instructions_without_a_reference():
    """BOX NOW pay-on-the-go is paid through the carrier's link before the
    locker opens, so the store's instructions still help; there is no
    payment reference to write."""
    _subject, text, html = _send(PaySettlement.CARRIER_TERMINAL)

    _no_payment_due_now(text, html)
    assert "Πώς να ολοκληρώσετε την πληρωμή σας" in html
    for body in (text, html):
        assert INSTRUCTIONS in body


def test_a_bank_transfer_keeps_its_instructions_and_reference():
    _subject, text, html = _send(PaySettlement.OFFLINE_TRANSFER)

    assert "Πώς να ολοκληρώσετε την πληρωμή σας" in html
    assert "ΠΩΣ ΝΑ ΟΛΟΚΛΗΡΩΣΕΤΕ ΤΗΝ ΠΛΗΡΩΜΗ ΣΑΣ" in text
    for body in (text, html):
        assert INSTRUCTIONS in body
        assert "στην αιτιολογία της πληρωμής." in body
        assert "αναμένουμε την πληρωμή σας" in body
        # Unpaid, so no payment-status row.
        assert "Κατάσταση πληρωμής" not in body


def test_a_bank_transfer_already_received_asks_for_no_payment():
    """The store can mark a transfer received before the email goes out:
    the email then confirms the payment and asks for nothing."""
    _subject, text, html = _send(
        PaySettlement.OFFLINE_TRANSFER, PaymentStatus.COMPLETED
    )

    assert "Πώς να ολοκληρώσετε την πληρωμή σας" not in html
    for body in (text, html):
        assert INSTRUCTIONS not in body
        assert "αιτιολογία της πληρωμής" not in body
        assert "αναμένουμε την πληρωμή σας" not in body
        assert "Κατάσταση πληρωμής" in body


def test_a_link_written_as_a_path_opens_from_the_email():
    # The editor keeps a link as typed (#1055), and an email has no
    # address to resolve a path against: the email names the store.
    _subject, _text, html = _send(
        PaySettlement.OFFLINE_TRANSFER,
        instructions='<p>Δείτε <a href="/pages/bank">τους λογαριασμούς</a>.</p>',
    )

    assert f'href="{get_tenant_base_url()}/pages/bank"' in html
