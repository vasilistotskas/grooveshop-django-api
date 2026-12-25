"""The documents the receipt of a gift card purchase carries as PDFs.

The purchase is a distance contract, and its receipt the confirmation art.
8(7) of Directive 2011/83/EU requires on a durable medium
(``order.confirmation_documents`` says why PDFs): the model withdrawal form,
and the terms of use the purchase was made under when it recorded them
(``GiftCardPurchase.terms_version``). No notice of the legal guarantee: a
gift card is no goods, and what it buys comes with its own order's.
"""

from __future__ import annotations

from collections.abc import Callable

from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext

from emails.transport import Attachment
from giftcard.models import GiftCardPurchase
from order import confirmation_documents
from page_config.models import LegalDocumentVersion


def withdrawal_form_filename(
    purchase: GiftCardPurchase, *, language: str
) -> str:
    """The name the model withdrawal form of *purchase* travels under."""
    with translation.override(language):
        return gettext("withdrawal-form-gift-card-%(purchase_id)s.pdf") % {
            "purchase_id": purchase.pk
        }


def terms_filename(purchase: GiftCardPurchase, *, language: str) -> str:
    """The name the terms *purchase* was made under travel under."""
    with translation.override(language):
        return gettext("terms-of-use-gift-card-%(purchase_id)s.pdf") % {
            "purchase_id": purchase.pk
        }


def _withdrawal_form(purchase: GiftCardPurchase, language: str) -> Attachment:
    with translation.override(language):
        sent_with = gettext(
            "Sent with the receipt of gift card purchase number "
            "%(purchase_id)s."
        ) % {"purchase_id": purchase.pk}
    return confirmation_documents.withdrawal_form_pdf(
        filename=withdrawal_form_filename(purchase, language=language),
        sent_with=sent_with,
        language=language,
    )


def _terms(
    purchase: GiftCardPurchase, terms: LegalDocumentVersion, language: str
) -> Attachment:
    with translation.override(language):
        in_force_when = gettext(
            "The terms of use in force when gift card purchase number "
            "%(purchase_id)s was made, on %(made)s."
        ) % {
            "purchase_id": purchase.pk,
            "made": date_format(
                timezone.localtime(purchase.created_at), "SHORT_DATE_FORMAT"
            ),
        }
    return confirmation_documents.terms_pdf(
        terms,
        filename=terms_filename(purchase, language=language),
        in_force_when=in_force_when,
        language=language,
    )


def receipt_attachments(purchase: GiftCardPurchase) -> list[Attachment]:
    """What the receipt of *purchase* carries, in the language it is written
    in. One that cannot be made is left out."""
    language = purchase.email_language
    documents: list[tuple[str, Callable[[], Attachment]]] = [
        ("withdrawal form", lambda: _withdrawal_form(purchase, language))
    ]
    terms = purchase.terms_version
    if terms is not None:
        documents.append(("terms", lambda: _terms(purchase, terms, language)))
    return confirmation_documents.made(
        documents, of=f"Gift card purchase {purchase.pk}"
    )
