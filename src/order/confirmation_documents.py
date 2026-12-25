"""The documents an order confirmation carries as PDFs.

Article 8(7) of Directive 2011/83/EU (art. 3δ ν. 2251/1994) requires the
confirmation of a distance contract on a durable medium, with the
information of art. 6(1), the model withdrawal form included. An email is
a durable medium; a link to a web page is not (CJEU C-49/11, Content
Services). So the confirmation (``order.received`` or
``order.payment_confirmed``) states the withdrawal terms in its body
(``order.emails.customer._contract_terms_context``) and travels with three PDFs:

- the model withdrawal form of Annex I(B), the Directive's own words in the
  email's language (``order.withdrawals.model_form``), with the store's
  legal identity where the form leaves the trader's details;
- the terms of use the order was last placed under: the
  ``LegalDocumentVersion`` it points at (``Order.terms_version``), the exact
  text it recorded, not the page as it reads today. An order that recorded none (one staff created)
  has no terms to send;
- the harmonised notice of the legal guarantee of conformity (art. 6(1)(l)
  and 22a, Implementing Regulation (EU) 2025/1960), the Commission's own
  file in the email's language, unchanged.

PDFs rather than more body text: the form is printed and filled in by
hand, and a store's terms can run long enough for a mail client to clip
the message, where an attachment stays whole. The form and the terms are
rendered with WeasyPrint, as the retail receipts are
(``order.accounting.invoicing``).

The confirmation is never held back by a document: each PDF is made on its
own, one that fails is logged and left out, and the email goes with the
others. Its body names only the documents that travel with it
(``order.emails.customer._contract_terms_context`` reads the attachments).

The receipt of a gift card purchase confirms a distance contract too:
``giftcard.receipt_documents`` makes its form and terms with the same
:func:`withdrawal_form_pdf`, :func:`terms_pdf` and :func:`made`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
lazy from weasyprint import HTML
lazy from weasyprint.urls import URLFetcher

from core.utils.i18n import get_order_language
from core.utils.sanitize import resolve_relative_urls
from core.utils.tenant_urls import get_tenant_base_url
from emails.transport import Attachment
from order.models import Order
from order.withdrawals.model_form import MODEL_WITHDRAWAL_FORMS
from page_config.models import LegalDocumentVersion
from tenant import legal_identity

logger = logging.getLogger(__name__)

PDF_MIMETYPE = "application/pdf"

#: The Commission's notice of the legal guarantee, by language: its files as
#: published, never edited (Annex I of Implementing Regulation (EU)
#: 2025/1960: "None of the elements of the harmonised notice can be
#: edited"). Page 1 of each is the colour version, page 2 the black and
#: white one. From the "PDF" archive on
#: commission.europa.eu/publications/high-resolution-vector-files-eu-notice-and-label-product-guarantees_en
LEGAL_GUARANTEE_NOTICES: dict[str, Path] = {
    language: Path(__file__).parent
    / "legal_guarantee"
    / f"notice_{language}.pdf"
    for language in ("el", "en")
}


def _pdf(template: str, context: dict[str, object]) -> bytes:
    """Render *template* to PDF bytes, fetching nothing.

    A stored legal text is the merchant's HTML: an image or a stylesheet
    in it would make the worker fetch whatever address it names. A fetcher
    that allows no protocol renders the text and leaves those out.
    """
    return HTML(
        string=render_to_string(template, context),
        url_fetcher=URLFetcher(allowed_protocols=()),
    ).write_pdf()


def withdrawal_form_pdf(
    *, filename: str, sent_with: str, language: str
) -> Attachment:
    """The model withdrawal form, in *language*, addressed to the store.
    *sent_with* is the line that says which confirmation it came with."""
    with translation.override(language):
        content = _pdf(
            "legal/withdrawal_form.html",
            {
                "form": MODEL_WITHDRAWAL_FORMS[language],
                "language": language,
                "seller_lines": legal_identity.identity_lines(
                    legal_identity.merchant_legal_identity()
                ),
                "sent_with": sent_with,
            },
        )
    return Attachment(filename=filename, content=content, mimetype=PDF_MIMETYPE)


def terms_pdf(
    terms: LegalDocumentVersion,
    *,
    filename: str,
    in_force_when: str,
    language: str,
) -> Attachment:
    """*terms* word for word. *in_force_when* is the line that says what was
    placed under them, and when."""
    with translation.override(language):
        content = _pdf(
            "legal/terms_document.html",
            {
                "terms": terms,
                # Sanitised again on the way out, as the admin shows it:
                # the stored text is evidence, kept as it was accepted,
                # and is printed, never trusted. A link is stored as
                # typed, and a PDF has no address to resolve a path
                # against, so a path is made absolute on the store.
                "body": resolve_relative_urls(
                    terms.body, get_tenant_base_url()
                ),
                "language": terms.language_code,
                "in_force_when": in_force_when,
            },
        )
    return Attachment(filename=filename, content=content, mimetype=PDF_MIMETYPE)


def made(
    documents: list[tuple[str, Callable[[], Attachment]]], *, of: str
) -> list[Attachment]:
    """The *documents* that could be made, each on its own: one that fails
    is logged, with the confirmation it is *of*, and left out."""
    attachments = []
    for document, build in documents:
        try:
            attachments.append(build())
        # Any failure of the renderer: the confirmation, which states the
        # withdrawal terms in its body, goes out without this document
        # rather than not at all.
        except Exception:
            logger.exception(
                "%s confirmation: the %s PDF could not be made and is left out",
                of,
                document,
            )
    return attachments


def withdrawal_form_filename(order: Order, *, language: str) -> str:
    """The name the model withdrawal form of *order* travels under."""
    with translation.override(language):
        return gettext("withdrawal-form-%(order_id)s.pdf") % {
            "order_id": order.id
        }


def terms_filename(order: Order, *, language: str) -> str:
    """The name the terms *order* was placed under travel under."""
    with translation.override(language):
        return gettext("terms-of-use-%(order_id)s.pdf") % {"order_id": order.id}


def legal_guarantee_notice_filename(order: Order, *, language: str) -> str:
    """The name the notice of the legal guarantee travels under."""
    with translation.override(language):
        return gettext("legal-guarantee-%(order_id)s.pdf") % {
            "order_id": order.id
        }


def legal_guarantee_notice_attachment(
    order: Order, *, language: str
) -> Attachment:
    """The Commission's notice of the legal guarantee in *language*."""
    return Attachment(
        filename=legal_guarantee_notice_filename(order, language=language),
        content=LEGAL_GUARANTEE_NOTICES[language].read_bytes(),
        mimetype=PDF_MIMETYPE,
    )


def withdrawal_form_attachment(order: Order, *, language: str) -> Attachment:
    """The model withdrawal form that travels with *order*."""
    with translation.override(language):
        sent_with = gettext(
            "Sent with the confirmation of order #%(order_id)s."
        ) % {"order_id": order.id}
    return withdrawal_form_pdf(
        filename=withdrawal_form_filename(order, language=language),
        sent_with=sent_with,
        language=language,
    )


def terms_attachment(
    order: Order, terms: LegalDocumentVersion, *, language: str
) -> Attachment:
    """*terms*, the version *order* recorded, with the order it binds."""
    with translation.override(language):
        in_force_when = gettext(
            "The terms of use in force when order #%(order_id)s was placed, "
            "on %(placed)s."
        ) % {
            "order_id": order.id,
            "placed": date_format(
                timezone.localtime(order.created_at), "SHORT_DATE_FORMAT"
            ),
        }
    return terms_pdf(
        terms,
        filename=terms_filename(order, language=language),
        in_force_when=in_force_when,
        language=language,
    )


def confirmation_attachments(order: Order) -> list[Attachment]:
    """What the confirmation of *order* carries: the model withdrawal form,
    the terms the order was placed under when it recorded them, and the
    notice of the legal guarantee. In the language the confirmation is
    written in (``emails.recipients.customer_of``)."""
    language = get_order_language(order)
    documents: list[tuple[str, Callable[[], Attachment]]] = [
        (
            "withdrawal form",
            lambda: withdrawal_form_attachment(order, language=language),
        )
    ]
    terms = order.terms_version
    if terms is not None:
        documents.append(
            (
                "terms",
                lambda: terms_attachment(order, terms, language=language),
            )
        )
    documents.append(
        (
            "legal guarantee notice",
            lambda: legal_guarantee_notice_attachment(order, language=language),
        )
    )
    return made(documents, of=f"Order #{order.id}")
