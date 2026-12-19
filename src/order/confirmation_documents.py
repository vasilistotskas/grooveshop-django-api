"""The documents an order confirmation carries as PDFs.

Article 8(7) of Directive 2011/83/EU (art. 3δ ν. 2251/1994) requires the
confirmation of a distance contract on a durable medium, with the
information of art. 6(1), the model withdrawal form included. An email is
a durable medium; a link to a web page is not (CJEU C-49/11, Content
Services). So the confirmation (``order.received`` or
``order.payment_confirmed``) states the withdrawal terms in its body
(``order.emails._contract_terms_context``) and travels with two PDFs:

- the model withdrawal form of Annex I(B), the Directive's own words in the
  email's language (``order.withdrawals.model_form``), with the store's
  legal identity where the form leaves the trader's details;
- the terms of use the order was last placed under: the
  ``LegalDocumentVersion`` it recorded (``placed_under_terms``), the exact
  text, not the page as it reads today. An order that recorded none (one staff created)
  has no terms to send, and gets the form alone.

PDFs rather than more body text: the form is printed and filled in by
hand, and a store's terms can run long enough for a mail client to clip
the message, where an attachment stays whole. They are rendered with
WeasyPrint, as the retail receipts are (``order.accounting.invoicing``).

The confirmation is never held back by a document: each PDF is rendered
on its own, one that fails is logged and left out, and the email goes
with the others. Its body names only the documents that travel with it
(``order.emails._contract_terms_context`` reads the attachments).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from django.db.models import Case, When
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext
lazy from weasyprint import HTML
lazy from weasyprint.urls import URLFetcher

from core.utils.i18n import get_order_language
from core.utils.sanitize import resolve_relative_urls
from core.utils.tenant_urls import get_tenant_base_url
from emails.transport import Attachment
from order.models import Order
from order.withdrawals.model_form import MODEL_WITHDRAWAL_FORMS
from page_config.legal_documents import TERMS_SLUG
from page_config.models import LegalDocumentVersion
from tenant import legal_identity

logger = logging.getLogger(__name__)

PDF_MIMETYPE = "application/pdf"


def placed_under_terms(order: Order) -> LegalDocumentVersion | None:
    """The terms of use *order* was last placed under, or ``None`` for an
    order that recorded none (and for a preview sample, which was never
    placed).

    ``Order.terms_version`` from this release on. Transition, for the
    deploy only: an order placed before this release, or by a pod of the
    release still serving while this one rolls out, has its acceptance rows
    but no pointer, and may still be paid and confirmed after the deploy.
    Its terms are read from those rows: the latest in the order's language,
    the language of its last placement (``Order.language_code``, set with
    the acceptance at creation and at every resume), by time and then id.
    The next release backfills the pointer from the same rows, once no
    writer that leaves it empty is serving, and removes this read.
    """
    if order.terms_version_id is not None or order._state.adding:
        return order.terms_version
    acceptance = (
        order.legal_acceptances.select_related("document")
        .filter(document__page__slug=TERMS_SLUG)
        .order_by(
            Case(
                When(document__language_code=order.language_code, then=0),
                default=1,
            ),
            "-accepted_at",
            "-id",
        )
        .first()
    )
    return acceptance.document if acceptance else None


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


def withdrawal_form_attachment(order: Order, *, language: str) -> Attachment:
    """The model withdrawal form, in *language*, addressed to the store."""
    with translation.override(language):
        content = _pdf(
            "legal/withdrawal_form.html",
            {
                "form": MODEL_WITHDRAWAL_FORMS[language],
                "language": language,
                "seller_lines": legal_identity.identity_lines(
                    legal_identity.merchant_legal_identity()
                ),
                "order": order,
            },
        )
    return Attachment(
        filename=withdrawal_form_filename(order, language=language),
        content=content,
        mimetype=PDF_MIMETYPE,
    )


def terms_attachment(
    order: Order, terms: LegalDocumentVersion, *, language: str
) -> Attachment:
    """*terms*, the version *order* recorded, with the order it binds."""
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
                "order": order,
            },
        )
    return Attachment(
        filename=terms_filename(order, language=language),
        content=content,
        mimetype=PDF_MIMETYPE,
    )


def confirmation_attachments(order: Order) -> list[Attachment]:
    """What the confirmation of *order* carries: the model withdrawal form,
    and the terms the order was placed under when it recorded them. In the
    language the confirmation is written in (``emails.recipients.
    customer_of``)."""
    language = get_order_language(order)
    documents: list[tuple[str, Callable[[], Attachment]]] = [
        (
            "withdrawal form",
            lambda: withdrawal_form_attachment(order, language=language),
        )
    ]
    terms = placed_under_terms(order)
    if terms is not None:
        documents.append(
            (
                "terms",
                lambda: terms_attachment(order, terms, language=language),
            )
        )
    attachments = []
    for document, build in documents:
        try:
            attachments.append(build())
        # Any failure of the renderer: the confirmation, which states the
        # withdrawal terms in its body, goes out without this document
        # rather than not at all.
        except Exception:
            logger.exception(
                "Order #%s confirmation: the %s PDF could not be rendered "
                "and is left out",
                order.id,
                document,
            )
    return attachments
