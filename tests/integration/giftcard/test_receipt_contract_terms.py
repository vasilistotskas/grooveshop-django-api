"""The receipt of a gift card purchase is the contract's durable record.

Art. 8(7) of Directive 2011/83/EU: the withdrawal terms and the seller in the
body, the model withdrawal form and the terms of use the purchase was made
under as PDFs (``giftcard.receipt_documents``). Runs the real task, templates
and WeasyPrint.
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import connection
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from pypdf import PdfReader
from rest_framework import status
from rest_framework.test import APIClient

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCardPurchase
from giftcard.tasks import send_gift_card_purchase_receipt
from page_config.models import (
    ContentPage,
    ContentPageTranslation,
    LegalDocumentVersion,
)
from tests.utils.gift_card_story import BUYER
from tests.utils.legal import (
    publish_checkout_legal_documents,
    shown_legal_documents,
)
from tests.utils.mail import multipart_email
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("money_store"),
]

PERIOD = (
    "You have the right to withdraw from this contract within 30 days "
    "without giving any reason. The withdrawal period will expire after 30 "
    "days from the day of the conclusion of the contract."
)
BOTH = (
    "Attached to this email: the model withdrawal form and the terms of use "
    "your purchase was made under."
)


def _write(name: str, value: str) -> None:
    Setting.objects.update_or_create(
        name=name,
        defaults={"value_type": Setting.TYPE_STRING, "value_string": value},
    )


def _purchase(*, recorded: bool = True) -> GiftCardPurchase:
    publish_checkout_legal_documents()
    purchase = GiftCardPurchaseFactory(
        amount=Money(Decimal(50), "EUR"),
        buyer_email=BUYER,
        language_code="en",
        status=GiftCardPurchaseStatus.PAID,
        terms_version=LegalDocumentVersion.objects.in_force("terms", "en")
        if recorded
        else None,
    )
    GiftCardPurchase.objects.filter(pk=purchase.pk).update(
        withdrawal_period_days=30
    )
    mail.outbox.clear()
    return purchase


def _receipt(purchase):
    result = send_gift_card_purchase_receipt.run(purchase.pk)
    assert result["status"] == "success"
    [message] = mail.outbox
    [(html, _mimetype)] = multipart_email(message).alternatives
    return message, message.body, html


def _pdf_text(attachment) -> str:
    pages = PdfReader(BytesIO(attachment[1])).pages
    return " ".join(" ".join(page.extract_text() for page in pages).split())


def test_the_receipt_states_the_terms_and_carries_the_documents():
    _write("INVOICE_SELLER_NAME", "Acme Gadgets")
    purchase = _purchase()

    message, text, html = _receipt(purchase)

    for body in (text, html):
        assert PERIOD in body
        assert BOTH in body
        assert "https://shop.example/en/withdrawal" in body
        assert "Acme Gadgets" in body
        assert "goods back" not in body
        assert "legal guarantee" not in body
    assert f"Purchase number: {purchase.pk}\n" in text
    form, terms = message.attachments
    assert [form[0], terms[0]] == [
        f"withdrawal-form-gift-card-{purchase.pk}.pdf",
        f"terms-of-use-gift-card-{purchase.pk}.pdf",
    ]
    form_text, terms_text = _pdf_text(form), _pdf_text(terms)
    assert "Acme Gadgets" in form_text
    assert (
        f"Sent with the receipt of gift card purchase number {purchase.pk}."
        in form_text
    )
    assert "terms text in en" in terms_text
    assert f"when gift card purchase number {purchase.pk} was made" in (
        terms_text
    )


def test_the_terms_are_the_ones_recorded_not_todays():
    purchase = _purchase()
    ContentPageTranslation.objects.filter(
        master__slug="terms", language_code="en"
    ).update(body="<p>New terms</p>")

    message, _text, _html = _receipt(purchase)

    terms_text = _pdf_text(message.attachments[1])
    assert "terms text in en" in terms_text
    assert "New terms" not in terms_text


def test_a_purchase_that_recorded_no_terms_names_and_carries_none():
    message, text, _html = _receipt(_purchase(recorded=False))

    assert len(message.attachments) == 1
    assert "Attached to this email: the model withdrawal form." in text
    assert "terms of use" not in text


def test_a_document_that_fails_is_left_out_and_not_named(caplog):
    purchase = _purchase()

    with patch(
        "order.confirmation_documents.resolve_relative_urls",
        side_effect=ValueError("broken"),
    ):
        message, text, _html = _receipt(purchase)

    assert [a[0] for a in message.attachments] == [
        f"withdrawal-form-gift-card-{purchase.pk}.pdf"
    ]
    assert "terms of use" not in text
    assert (
        f"Gift card purchase {purchase.pk} confirmation: the terms PDF could "
        "not be made and is left out"
    ) in [record.getMessage() for record in caplog.records]


SENT = (
    "The gift card has been emailed to the recipient.",
    (
        "The recipient receives the card code by email and can redeem it at "
        "checkout, across as many orders as they like, until the balance runs "
        "out."
    ),
)


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_the_receipt_promises_the_card_only_while_gift_cards_are_on(on):
    """A paid purchase is confirmed either way; with them off nothing is sent
    to the recipient."""
    purchase = _purchase()
    Setting.objects.filter(name="GIFT_CARDS_ENABLED").update(value_bool=on)

    _message, text, html = _receipt(purchase)

    assert [sentence in body for body in (text, html) for sentence in SENT] == [
        on
    ] * 4


HOW_ONLINE = {
    ("en", True): (
        "For the online feature, sign in to the account you bought the card "
        "with, give purchase number {n} and leave the email address empty."
    ),
    ("en", False): (
        "The online feature asks for purchase number {n} and the email "
        "address of this receipt."
    ),
    ("el", True): (
        "Για την ηλεκτρονική λειτουργία, συνδεθείτε στον λογαριασμό με τον "
        "οποίο αγοράσατε την κάρτα, δώστε τον αριθμό αγοράς {n} και αφήστε "
        "κενή τη διεύθυνση email."
    ),
    ("el", False): (
        "Η ηλεκτρονική λειτουργία ζητά τον αριθμό αγοράς {n} και τη διεύθυνση "
        "email αυτής της επιβεβαίωσης."
    ),
}


@pytest.mark.parametrize("language", ["en", "el"])
@pytest.mark.parametrize("signed_in", [True, False], ids=["account", "guest"])
def test_the_receipt_says_what_opens_the_purchase_online(language, signed_in):
    """What each sentence tells the buyer to send is what the lookup takes."""
    connection.tenant.available_locales = ["en", "el"]
    purchase = _purchase(recorded=False)
    buyer = UserAccountFactory(email=BUYER) if signed_in else None
    GiftCardPurchase.objects.filter(pk=purchase.pk).update(
        buyer=buyer, language_code=language
    )

    _message, text, html = _receipt(purchase)

    for body in (text, html):
        assert [
            key
            for key, sentence in HOW_ONLINE.items()
            if sentence.format(n=purchase.pk) in body
        ] == [(language, signed_in)]
    GiftCardFactory(purchase=purchase)
    client = APIClient()
    asked = {"purchaseId": purchase.pk}
    if signed_in:
        client.force_authenticate(user=buyer)
    else:
        asked["email"] = BUYER
    response = client.post(
        reverse("giftcard:giftcard-withdrawal-lookup"), asked, format="json"
    )
    assert response.status_code == status.HTTP_200_OK


class TestThePurchaseRequest:
    @pytest.fixture(autouse=True)
    def _texts(self):
        publish_checkout_legal_documents()

    @pytest.fixture
    def pay(self):
        with (
            patch(
                "giftcard.views.PayWayService.is_provider_configured",
                return_value=True,
            ),
            patch("giftcard.views.payment.get_payment_provider") as provider,
        ):
            provider.return_value.process_payment.return_value = (
                True,
                {"payment_id": "pi_terms", "client_secret": "s"},
            )
            yield provider.return_value.process_payment

    def _post(self, **fields):
        return APIClient().post(
            reverse("giftcard:giftcard-purchase"),
            {
                "amount": "50.00",
                "buyerEmail": BUYER,
                "recipientEmail": "friend@example.com",
                "paymentProvider": "stripe",
                **fields,
            },
            format="json",
            headers={"X-Language": "en"},
        )

    def test_the_terms_shown_are_recorded(self, pay):
        response = self._post(legalDocuments=shown_legal_documents("en"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        purchase = GiftCardPurchase.objects.get()
        assert purchase.terms_version == (
            LegalDocumentVersion.objects.in_force("terms", "en")
        )

    @pytest.mark.parametrize("shown", [{}, {"legalDocuments": None}])
    def test_a_purchase_that_names_no_text_is_refused(self, pay, shown):
        response = self._post(**shown)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(response.json()["fields"]) == ["legalDocuments"]
        assert not GiftCardPurchase.objects.exists()
        pay.assert_not_called()

    def test_a_text_that_changed_refuses_before_anything_is_written(self, pay):
        shown = shown_legal_documents("en")
        ContentPageTranslation.objects.filter(
            master__slug="terms", language_code="en"
        ).update(body="<p>New terms</p>")

        response = self._post(legalDocuments=shown)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert (response.json()["code"], response.json()["error"]) == (
            "legal_document_changed",
            {"type": "invalid_order_data", "documents": ["terms"]},
        )
        assert not GiftCardPurchase.objects.exists()
        pay.assert_not_called()

    def test_a_text_the_store_cannot_show_refuses(self, pay):
        shown = shown_legal_documents("en")
        ContentPage.objects.filter(slug="privacy").update(is_published=False)

        response = self._post(legalDocuments=shown)

        assert response.status_code == status.HTTP_409_CONFLICT
        assert (response.json()["code"], response.json()["error"]) == (
            "legal_document_unavailable",
            {"type": "legal_document_unavailable", "document": "privacy"},
        )
        assert not GiftCardPurchase.objects.exists()

    def test_naming_one_text_alone_is_refused(self, pay):
        response = self._post(legalDocuments=shown_legal_documents("en")[:1])

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "legal_document_missing" in response.content.decode()
        assert not GiftCardPurchase.objects.exists()
