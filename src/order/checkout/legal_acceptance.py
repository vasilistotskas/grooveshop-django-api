"""What the buyer of an order accepted: the checkout legal documents in
force, resolved before the order is placed and stored on it.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from core.utils.i18n import active_language_code
from order.enum.legal_acceptance import LegalAcceptanceSource
from order.models.legal_acceptance import OrderLegalAcceptance
from order.models.order import Order
from page_config.legal_documents import CHECKOUT_CONSENT_SLUGS, TERMS_SLUG
from page_config.models import LegalDocumentVersion
from tenant.internal import is_internal_caller


@dataclass(frozen=True, slots=True)
class LegalAcceptance:
    """What the buyer of an order accepted, resolved before it is placed:
    how, and the version of each checkout legal document in force, one per
    ``CHECKOUT_CONSENT_SLUGS`` in its order."""

    source: LegalAcceptanceSource
    documents: tuple[LegalDocumentVersion, ...]

    @property
    def terms(self) -> LegalDocumentVersion:
        """The version of the terms of use among the documents."""
        return self.documents[CHECKOUT_CONSENT_SLUGS.index(TERMS_SLUG)]


LEGAL_DOCUMENT_UNAVAILABLE_DETAIL = _(
    "The store's terms of use or privacy policy cannot be shown right "
    "now, so the order cannot be placed. Please contact the store."
)
"""Why a checkout is refused for ``LegalDocumentUnavailableError``: a
store fault, not the buyer's, said at order creation, before the order
or any payment exists."""


LEGAL_DOCUMENT_CHANGED_DETAIL = _(
    "The store's terms of use or privacy policy changed after you read "
    "them. Read them again and place the order."
)
"""Why a checkout is refused for ``LegalDocumentChangedError``."""


class LegalDocumentChangedError(Exception):
    """The buyer was shown another version of a checkout legal text than
    the one in force: the order would record a text they never read.

    ``documents`` names each such text by slug, in
    ``CHECKOUT_CONSENT_SLUGS`` order. Raised at order creation, before the
    order is created and so before any payment.
    """

    def __init__(self, documents: tuple[str, ...]):
        self.documents = documents
        super().__init__(f"Legal pages changed since shown: {documents!r}")


class OrderLegalAcceptanceService:
    """Which legal texts an order was placed under."""

    @staticmethod
    def documents_in_force(
        language_code: str,
    ) -> tuple[LegalDocumentVersion, ...]:
        """The version of each checkout legal document a buyer reads in
        *language_code* now.

        Raises ``LegalDocumentUnavailableError`` when one has no
        published text in that language: the buyer was shown a broken
        link, so nothing can be accepted. Checked at order creation,
        before the order is created and so before any payment.
        """
        return tuple(
            LegalDocumentVersion.objects.in_force(slug, language_code)
            for slug in CHECKOUT_CONSENT_SLUGS
        )

    @classmethod
    def accept(
        cls, request, *, shown: Mapping[str, str] | None
    ) -> LegalAcceptance:
        """The acceptance behind *request*, in the language its order is
        placed in (``active_language_code``, as ``Order.language_code``).

        *shown* is the version of each checkout legal text the buyer was
        shown, by slug (``legalDocuments``, validated to name each of
        ``CHECKOUT_CONSENT_SLUGS`` once), or None when the request does
        not say. A version that is not the one in force raises
        ``LegalDocumentChangedError``, naming every such text.
        """
        documents = cls.documents_in_force(active_language_code())
        if shown is not None:
            changed = tuple(
                slug
                for slug, document in zip(
                    CHECKOUT_CONSENT_SLUGS, documents, strict=True
                )
                if shown[slug] != document.content_hash
            )
            if changed:
                raise LegalDocumentChangedError(changed)
        return LegalAcceptance(
            source=cls.source_for_request(request),
            documents=documents,
        )

    @staticmethod
    def source_for_request(request) -> LegalAcceptanceSource:
        """How the buyer behind *request* accepted the documents.

        The agent gateway proves itself with its shared secret
        (``X-Internal-Gateway``), as for the agent attribution: its
        checkouts link the documents for the agent to present. Every
        other caller is the storefront's checkout consent.
        """
        if is_internal_caller(
            request.headers.get("X-Internal-Gateway", ""),
            secret=settings.AGENT_GATEWAY_INTERNAL_SECRET,
        ):
            return LegalAcceptanceSource.AGENT_CHECKOUT
        return LegalAcceptanceSource.CHECKOUT_CONSENT

    @staticmethod
    def record(
        order: Order, acceptance: LegalAcceptance
    ) -> list[OrderLegalAcceptance]:
        """Store *acceptance* on *order*, in its creation transaction, or
        in the one that resumes it: a text already recorded stays as it was
        first accepted, and the order points at the terms of this
        placement (``Order.terms_version``)."""
        recorded = [
            OrderLegalAcceptance.objects.get_or_create(
                order=order,
                document=document,
                defaults={"source": acceptance.source},
            )[0]
            for document in acceptance.documents
        ]
        order.terms_version = acceptance.terms
        order.save(update_fields=["terms_version"])
        return recorded
