"""The order confirmation is the contract's durable record.

Art. 8(7) of Directive 2011/83/EU: the confirmation carries the withdrawal
terms, the model withdrawal form and the seller, and the terms of use the
order was placed under, with the EU notice of the legal guarantee. A link is
not enough (CJEU C-49/11), so the body states the terms and the form, the
terms and the notice travel as PDFs (``order.confirmation_documents``).

Runs the real task, templates and WeasyPrint; the mail lands in Django's
test outbox.
"""

from __future__ import annotations

import hashlib
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core import mail
from extra_settings.models import Setting
from pypdf import PdfReader

from order import confirmation_documents
from order.checkout.legal_acceptance import OrderLegalAcceptanceService
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models import Order
from order.tasks.email import send_order_confirmation_email
from page_config.models import ContentPageTranslation
from pay_way.enum.pay_way import PayWayEnum
from pay_way.factories import PayWayFactory
from tests.utils.legal import (
    checkout_acceptance,
    publish_checkout_legal_documents,
)
from tests.utils.mail import multipart_email
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)

pytestmark = pytest.mark.django_db

SELLER = {
    "INVOICE_SELLER_NAME": "Acme Gadgets",
    "INVOICE_SELLER_LEGAL_FORM": "IKE",
    "INVOICE_SELLER_ADDRESS_LINE_1": "Tsimiski 10",
    "INVOICE_SELLER_POSTAL_CODE": "54624",
    "INVOICE_SELLER_CITY": "Thessaloniki",
    "INVOICE_SELLER_VAT_ID": "EL123456789",
    "INVOICE_SELLER_EMAIL": "shop@acme.test",
}

TEXT_SELLER = (
    "SELLER\n"
    "Acme Gadgets, IKE\n"
    "Tsimiski 10\n"
    "54624 Thessaloniki\n"
    "VAT number (ΑΦΜ): EL123456789\n"
    "Email: shop@acme.test\n"
)

PERIOD = (
    "You have the right to withdraw from this contract within {days} days "
    "without giving any reason. The withdrawal period will expire after "
    "{days} days from the day on which you acquire, or a third party other "
    "than the carrier and indicated by you acquires, physical possession "
    "of the goods."
)
STORE_PAYS = "We will bear the cost of returning the goods."
CUSTOMER_PAYS = "You will have to bear the direct cost of returning the goods."

GUARANTEE = (
    "The goods of your order are covered by the legal guarantee of "
    "conformity, for at least two years."
)
NOTICE_SENTENCE = (
    "The official European Union notice of the legal guarantee is attached "
    "to this email."
)
#: The Commission's files as downloaded, by language.
NOTICE_SHA256 = {
    "el": "09e2386c0a7b01d081e76872692e5b0ef46cdd35639cf12feccd14827d7546af",
    "en": "757f1c81e6a576d59d9dbca821e729cec4683e1601104c240d2011a16d3c6162",
}


def _notice_name(order: Order) -> str:
    return f"legal-guarantee-{order.id}.pdf"


@pytest.fixture(autouse=True)
def _store(settings):
    settings.NUXT_BASE_URL = "https://shop.example"
    previous = bind_store_tenant(
        store_tenant("acme", default_locale="en", available_locales=["en"])
    )
    with patch("order.emails.customer.order_email_strip", return_value=None):
        yield
    unbind_store_tenant(previous)
    mail.outbox.clear()


def _write(**values: str) -> None:
    for name, value in values.items():
        Setting.objects.update_or_create(
            name=name,
            defaults={"value_type": Setting.TYPE_STRING, "value_string": value},
        )


def _order(*, paid: bool = False) -> Order:
    pay_way = (
        PayWayFactory.create_online_payment(key=PayWayEnum.STRIPE)
        if paid
        else PayWayFactory.create_offline_payment(key=PayWayEnum.BANK_TRANSFER)
    )
    order = OrderFactory(
        num_order_items=1,
        language_code="en",
        pay_way=pay_way,
        payment_status=PaymentStatus.COMPLETED
        if paid
        else PaymentStatus.PENDING,
    )
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.PENDING, metadata={}
    )
    mail.outbox.clear()
    return Order.objects.get(pk=order.pk)


def _send(order: Order):
    assert send_order_confirmation_email.run(order.id) is True
    [message] = mail.outbox
    [(html, _mimetype)] = multipart_email(message).alternatives
    return message, message.body, html


def _pdf_text(content: bytes) -> str:
    return " ".join(
        " ".join((page.extract_text() or "").split())
        for page in PdfReader(BytesIO(content)).pages
    )


@pytest.mark.parametrize("paid", [False, True], ids=["received", "paid"])
def test_the_period_is_the_one_the_order_recorded(paid):
    """The order was placed under 30 days; the store has since shortened
    its window to 20. The confirmation states 30."""
    order = _order(paid=paid)
    Order.objects.filter(pk=order.pk).update(withdrawal_period_days=30)
    Setting.objects.update_or_create(
        name="RETURN_WINDOW_DAYS",
        defaults={"value_type": Setting.TYPE_INT, "value_int": 20},
    )

    _message, text, html = _send(order)

    assert PERIOD.format(days=30) in text
    assert PERIOD.format(days=30) in html
    assert "20 days" not in text
    assert (
        "You can also exercise your right of withdrawal online at "
        '<a href="https://shop.example/en/withdrawal">'
        "https://shop.example/en/withdrawal</a>."
    ) in html
    assert (
        "You can also exercise your right of withdrawal online at "
        "https://shop.example/en/withdrawal."
    ) in text


@pytest.mark.parametrize(
    ("fees", "stated", "absent"),
    [
        ("free", STORE_PAYS, CUSTOMER_PAYS),
        ("customer", CUSTOMER_PAYS, STORE_PAYS),
    ],
)
def test_who_pays_the_return_is_the_store_setting(fees, stated, absent):
    _write(RETURN_FEES=fees)

    _message, text, html = _send(_order())

    assert f"<p>{stated}</p>" in html
    assert f"\n{stated}\n" in text
    assert absent not in html
    assert absent not in text


def test_a_store_that_has_not_said_who_pays_says_nothing_about_it():
    _write(RETURN_FEES="")

    _message, text, html = _send(_order())

    for body in (text, html):
        assert STORE_PAYS not in body
        assert CUSTOMER_PAYS not in body


def test_the_seller_is_printed_from_the_legal_identity():
    _write(**SELLER)

    _message, text, html = _send(_order())

    assert TEXT_SELLER in text
    assert (
        "<h3>Seller</h3>\n    <p>Acme Gadgets, IKE<br>Tsimiski 10<br>"
        "54624 Thessaloniki<br>VAT number (ΑΦΜ): EL123456789<br>"
        "Email: shop@acme.test</p>"
    ) in html


def test_a_seller_left_blank_prints_no_seller_section():
    _message, text, html = _send(_order())

    assert "SELLER" not in text
    assert "<h3>Seller</h3>" not in html


def test_the_model_form_is_attached_addressed_to_the_seller():
    """An order that recorded no terms (one staff created) gets the form
    alone, addressed to the seller as the Directive leaves it to the
    trader to fill in."""
    _write(**SELLER)
    order = _order()

    message, text, _html = _send(order)

    assert [
        (name, mimetype) for name, _content, mimetype in message.attachments
    ] == [
        (f"withdrawal-form-{order.id}.pdf", "application/pdf"),
        (_notice_name(order), "application/pdf"),
    ]
    form = _pdf_text(message.attachments[0][1])
    assert form.startswith(
        "Model withdrawal form (complete and return this form only if you "
        "wish to withdraw from the contract) — To: Acme Gadgets, IKE "
        "Tsimiski 10 54624 Thessaloniki VAT number (ΑΦΜ): EL123456789 "
        "Email: shop@acme.test — I/We (*) hereby give notice that I/We (*) "
        "withdraw from my/our (*) contract of sale of the following goods "
        "(*)/for the provision of the following service (*),"
    )
    assert "(*) Delete as appropriate." in form
    assert "Attached to this email: the model withdrawal form.\n" in text


def test_the_terms_attached_are_the_version_the_order_recorded():
    """The page is edited after the order: the PDF still holds the text
    the order was placed under."""
    order = _order()
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))
    ContentPageTranslation.objects.filter(
        master__slug="terms", language_code="en"
    ).update(body="<p>Rewritten after the order</p>")

    message, text, _html = _send(order)

    names = [name for name, _content, _mimetype in message.attachments]
    assert names == [
        f"withdrawal-form-{order.id}.pdf",
        f"terms-of-use-{order.id}.pdf",
        _notice_name(order),
    ]
    terms = _pdf_text(message.attachments[1][1])
    assert terms == (
        f"terms (en) The terms of use in force when order #{order.id} was "
        f"placed, on {order.created_at:%m/%d/%Y}. terms text in en 1 / 1"
    )
    assert (
        "Attached to this email: the model withdrawal form and the terms "
        "of use your order was placed under.\n"
    ) in text


def _links(content: bytes) -> list[str]:
    return [
        annotation.get_object()["/A"]["/URI"]
        for page in PdfReader(BytesIO(content)).pages
        for annotation in page.get("/Annots", [])
    ]


def test_a_link_in_the_terms_leads_to_the_store():
    """A path in the accepted text is resolved on the store, which a PDF
    has no address of its own for; the recorded text keeps it as typed."""
    order = _order()
    publish_checkout_legal_documents()
    body = '<p>See <a href="/pages/returns">returns</a>.</p>'
    ContentPageTranslation.objects.filter(
        master__slug="terms", language_code="en"
    ).update(body=body)
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))

    message, _text, _html = _send(order)

    assert _links(message.attachments[1][1]) == [
        "https://shop.example/pages/returns"
    ]
    order.refresh_from_db()
    assert order.terms_version.body == body


FORM_SENTENCE = (
    "You may use the attached model withdrawal form, but it is not obligatory."
)


def _failing(template: str):
    """``_pdf`` with *template* failing as a broken renderer would."""
    real = confirmation_documents._pdf

    def render(name, context):
        if name == template:
            raise RuntimeError("renderer failed")
        return real(name, context)

    return patch("order.confirmation_documents._pdf", side_effect=render)


def test_the_confirmation_goes_without_a_document_that_fails(caplog):
    """The terms fail to render: the mail still goes, with the form, and
    its body names the form alone."""
    order = _order()
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))

    with _failing("legal/terms_document.html"):
        message, text, html = _send(order)

    assert [name for name, _content, _mimetype in message.attachments] == [
        f"withdrawal-form-{order.id}.pdf",
        _notice_name(order),
    ]
    assert "Attached to this email: the model withdrawal form.\n" in text
    assert "<p>Attached to this email: the model withdrawal form.</p>" in html
    assert FORM_SENTENCE in text
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "order.confirmation_documents"
    ] == [
        (
            f"Order #{order.id} confirmation: the terms PDF could not be "
            "made and is left out"
        )
    ]


def test_the_confirmation_goes_when_nothing_renders():
    order = _order()
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))

    with patch(
        "order.confirmation_documents._pdf",
        side_effect=RuntimeError("renderer failed"),
    ):
        message, text, html = _send(order)

    # The notice is the Commission's file, not rendered here.
    assert [name for name, _content, _mimetype in message.attachments] == [
        _notice_name(order)
    ]
    for body in (text, html):
        assert "Attached to this email" not in body
        assert FORM_SENTENCE not in body
        assert PERIOD.format(days=order.withdrawal_period_days) in body
    assert (
        "To exercise the right of withdrawal, you must inform us, at the "
        "details below, of your decision to withdraw from this contract by "
        "an unequivocal statement (e.g. a letter sent by post or email).\n"
    ) in text


def test_the_form_alone_failing_leaves_the_terms():
    order = _order()
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))

    with _failing("legal/withdrawal_form.html"):
        message, text, html = _send(order)

    assert [name for name, _content, _mimetype in message.attachments] == [
        f"terms-of-use-{order.id}.pdf",
        _notice_name(order),
    ]
    assert (
        "Attached to this email: the terms of use your order was placed "
        "under.\n"
    ) in text
    assert FORM_SENTENCE not in html


@pytest.mark.parametrize("language", ["el", "en"])
def test_the_commissions_notice_travels_unchanged(language):
    """Byte for byte the Commission's file in the order's language: none of
    the notice's elements may be edited (Regulation (EU) 2025/1960)."""
    order = _order()
    Order.objects.filter(pk=order.pk).update(language_code=language)
    order.refresh_from_db()

    message, _text, _html = _send(order)

    name, content, mimetype = message.attachments[-1]
    assert hashlib.sha256(content).hexdigest() == NOTICE_SHA256[language]
    assert mimetype == "application/pdf"
    assert (
        name
        == {
            "el": f"νόμιμη-εγγύηση-{order.id}.pdf",
            "en": _notice_name(order),
        }[language]
    )


def test_every_language_of_the_store_has_a_notice(settings):
    assert sorted(confirmation_documents.LEGAL_GUARANTEE_NOTICES) == sorted(
        code for code, _name in settings.LANGUAGES
    )


@pytest.mark.parametrize("paid", [False, True], ids=["received", "paid"])
def test_the_body_reminds_of_the_legal_guarantee(paid):
    _message, text, html = _send(_order(paid=paid))

    assert f"LEGAL GUARANTEE\n{GUARANTEE} {NOTICE_SENTENCE}\n" in text
    assert (
        f"<h3>Legal guarantee</h3>\n    <p>{GUARANTEE} {NOTICE_SENTENCE}</p>"
    ) in html


def test_a_notice_that_cannot_be_read_is_not_named(caplog, tmp_path):
    order = _order()
    missing = {"en": tmp_path / "gone.pdf"}

    with patch.object(
        confirmation_documents, "LEGAL_GUARANTEE_NOTICES", missing
    ):
        message, text, html = _send(order)

    assert [name for name, _content, _mimetype in message.attachments] == [
        f"withdrawal-form-{order.id}.pdf"
    ]
    assert f"LEGAL GUARANTEE\n{GUARANTEE}\n" in text
    assert f"<p>{GUARANTEE}</p>" in html
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "order.confirmation_documents"
    ] == [
        (
            f"Order #{order.id} confirmation: the legal guarantee notice PDF "
            "could not be made and is left out"
        )
    ]


def test_a_resumed_order_carries_the_terms_it_was_finally_placed_under():
    """Placed in Greek, resumed in English: the order holds both
    acceptances, and its confirmation carries the later one."""
    order = _order()
    OrderLegalAcceptanceService.record(order, checkout_acceptance("el"))
    OrderLegalAcceptanceService.record(order, checkout_acceptance("en"))
    assert order.legal_acceptances.count() == 4

    message, _text, _html = _send(order)

    assert _pdf_text(message.attachments[1][1]).startswith("terms (en)")


def test_a_resumed_order_back_in_its_first_language_carries_that_terms():
    """English, Greek, then English again: the third placement reuses the
    first English row, so the rows' times say Greek; the order points at
    the English terms it was finally placed under."""
    order = _order()
    for language in ("en", "el", "en"):
        OrderLegalAcceptanceService.record(order, checkout_acceptance(language))
    assert order.legal_acceptances.count() == 4

    message, _text, _html = _send(order)

    assert _pdf_text(message.attachments[1][1]).startswith("terms (en)")
