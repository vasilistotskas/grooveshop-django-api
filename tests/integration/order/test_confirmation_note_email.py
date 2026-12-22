"""A pay way's confirmation note (``PayWay.confirmation_note``) goes out in
the one confirmation email the shopper gets, for every settlement and every
payment state, apart from the payment instructions, which stay for the
shopper who still has to pay (``order.emails.customer._confirmation_context``)."""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest
from django.db.models.signals import post_save
from factory.django import mute_signals

from core.utils.sanitize import has_visible_content
from emails.preview import build_preview
from emails.registry import registry
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.tasks.email import send_order_confirmation_email
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory

pytestmark = pytest.mark.django_db

NOTE_HTML = "<p>The receipt comes with the parcel &amp; the courier.</p>"
NOTE_TEXT = "The receipt comes with the parcel & the courier."
INSTRUCTIONS_HTML = "<div>Pay by transfer to GR00 1234.</div>"
INSTRUCTIONS_TEXT = "Pay by transfer to GR00 1234."


def _pay_way(settlement: PaySettlement, *, note, instructions=""):
    pay_way = PayWayFactory.create(
        settlement=settlement.value,
        provider_code="stripe" if settlement == PaySettlement.ONLINE else "",
        active=True,
    )
    # Every language the order's recipient may be read in carries the same
    # text, so the email's language does not decide what the test sees.
    for language in ("el", "en"):
        pay_way.set_current_language(language)
        pay_way.instructions = instructions
        pay_way.confirmation_note = note
    pay_way.save()
    return pay_way


def _send(pay_way, *, payment_status) -> tuple[str, str, int]:
    """Send the confirmation of a new order through the real task and
    templates; return the (text, html) bodies and the order's id."""
    with mute_signals(post_save):
        order = OrderFactory.create(
            num_order_items=0,
            email="shopper@example.com",
            status=OrderStatus.PENDING,
            payment_status=payment_status,
            pay_way=pay_way,
        )
    with patch("emails.transport.EmailMultiAlternatives") as transport:
        message = MagicMock()
        transport.return_value = message
        assert send_order_confirmation_email(order.id) is True
    text = transport.call_args.kwargs["body"]
    html = message.attach_alternative.call_args.args[0]
    return text, html, order.id


def _after(body: str, earlier: str, later: str) -> bool:
    return body.index(earlier) < body.index(later)


@pytest.mark.parametrize(
    ("settlement", "payment_status"),
    [
        (PaySettlement.COURIER_CASH, PaymentStatus.PENDING),
        (PaySettlement.OFFLINE_TRANSFER, PaymentStatus.PENDING),
        (PaySettlement.OFFLINE_TRANSFER, PaymentStatus.COMPLETED),
        (PaySettlement.CARRIER_TERMINAL, PaymentStatus.PENDING),
        (PaySettlement.ONLINE, PaymentStatus.COMPLETED),
    ],
)
def test_every_settlement_gets_the_note_once_after_the_order_number(
    settlement, payment_status
):
    text, html, order_id = _send(
        _pay_way(settlement, note=NOTE_HTML), payment_status=payment_status
    )

    assert text.count(NOTE_TEXT) == 1
    assert (
        html.count(
            "<p>The receipt comes with the parcel &amp; the courier.</p>"
        )
        == 1
    )
    assert _after(text, f"#{order_id}", NOTE_TEXT)
    assert _after(html, f"#{order_id}</h2>", "<p>The receipt comes")
    assert "<p>" not in text and "&amp;" not in text


def test_a_paid_transfer_gets_its_note_but_still_no_instructions():
    text, html, _ = _send(
        _pay_way(
            PaySettlement.OFFLINE_TRANSFER,
            note=NOTE_HTML,
            instructions=INSTRUCTIONS_HTML,
        ),
        payment_status=PaymentStatus.COMPLETED,
    )

    assert NOTE_TEXT in text
    assert "<p>The receipt comes with the parcel" in html
    assert INSTRUCTIONS_TEXT not in text
    assert "Pay by transfer to GR00 1234." not in html


def test_the_note_does_not_replace_the_instructions_of_an_unpaid_transfer():
    text, html, _ = _send(
        _pay_way(
            PaySettlement.OFFLINE_TRANSFER,
            note=NOTE_HTML,
            instructions=INSTRUCTIONS_HTML,
        ),
        payment_status=PaymentStatus.PENDING,
    )

    assert INSTRUCTIONS_TEXT in text
    assert NOTE_TEXT in text
    assert _after(text, NOTE_TEXT, INSTRUCTIONS_TEXT)
    assert "<div>Pay by transfer to GR00 1234.</div>" in html
    assert "<p>The receipt comes with the parcel" in html


def test_an_empty_note_renders_nothing():
    text, html, _ = _send(
        _pay_way(PaySettlement.COURIER_CASH, note=""),
        payment_status=PaymentStatus.PENDING,
    )

    assert '<div class="email-card"></div>' not in html
    assert "<p>The receipt" not in html
    assert "\n\n\n\n" not in text


@pytest.mark.parametrize("key", ["order.received", "order.payment_confirmed"])
def test_the_sample_preview_shows_a_confirmation_note(key):
    preview = build_preview(registry.get(key), order_id=None, language="en")

    assert preview.error is None
    assert "Sample confirmation note." in preview.text
    assert "<div>Sample confirmation note.</div>" in preview.html


def test_a_note_the_editor_emptied_prints_no_card():
    text, html, _ = _send(
        _pay_way(PaySettlement.COURIER_CASH, note="<p>&nbsp;</p>"),
        payment_status=PaymentStatus.PENDING,
    )

    cards = re.findall(r'<div class="email-card">(.*?)</div>', html, re.DOTALL)
    assert [card for card in cards if not has_visible_content(card)] == []
    assert "\n\n\n\n" not in text


def test_the_text_part_keeps_a_line_for_each_break_and_block():
    text, _, _ = _send(
        _pay_way(
            PaySettlement.COURIER_CASH,
            note=(
                "<p>Line one<br>line two</p><p>Next</p>"
                "<ul><li>first</li><li>second</li></ul>"
            ),
        ),
        payment_status=PaymentStatus.PENDING,
    )

    assert "Line one\nline two\nNext\nfirst\nsecond\n\n" in text


def test_instructions_the_editor_emptied_print_no_payment_card():
    _, html, _ = _send(
        _pay_way(
            PaySettlement.OFFLINE_TRANSFER,
            note="",
            instructions="<p>&nbsp;</p>",
        ),
        payment_status=PaymentStatus.PENDING,
    )

    assert "border-left: 4px solid #2563eb" not in html
