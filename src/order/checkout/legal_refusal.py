"""The answer to a purchase whose legal texts its buyer has not read."""

from __future__ import annotations

import logging

from rest_framework import status
from rest_framework.response import Response

from order.checkout.legal_acceptance import (
    LEGAL_DOCUMENT_CHANGED_DETAIL,
    LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
    LegalDocumentChangedError,
)
from order.enum.create_error import (
    LEGAL_DOCUMENT_CHANGED_CODE,
    OrderCreateErrorType,
)
from page_config.models import LegalDocumentUnavailableError

logger = logging.getLogger(__name__)


def legal_document_refusal(
    error: LegalDocumentUnavailableError | LegalDocumentChangedError,
) -> Response:
    """The 409 of a purchase, an order's or a gift card's, whose legal texts
    are not the ones its buyer was shown, or cannot be shown."""
    if isinstance(error, LegalDocumentUnavailableError):
        # A store fault, not the buyer's: the checkout linked a page
        # with no published text in this language, so nothing could
        # be accepted. Logged as an error so the store gets fixed.
        logger.error(
            "Purchase refused: legal page %r has no published text in %r",
            error.slug,
            error.language_code,
        )
        return Response(
            {
                "detail": LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
                "error": {
                    "type": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
                    "document": error.slug,
                },
                "code": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
            },
            status=status.HTTP_409_CONFLICT,
        )

    # Nothing was created: it would have recorded a text its
    # buyer never read. The client shows the texts again and asks
    # again. ``error.type`` stays ``invalid_order_data``
    # (``LEGAL_DOCUMENT_CHANGED_CODE``).
    return Response(
        {
            "detail": LEGAL_DOCUMENT_CHANGED_DETAIL,
            "error": {
                "type": OrderCreateErrorType.INVALID_ORDER_DATA,
                "documents": list(error.documents),
            },
            "code": LEGAL_DOCUMENT_CHANGED_CODE,
        },
        status=status.HTTP_409_CONFLICT,
    )
