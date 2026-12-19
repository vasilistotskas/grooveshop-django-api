"""The legal texts a buyer was shown, as an order request names them.

``ShownLegalDocumentsSerializer`` is the ``legalDocuments`` part of
``POST /order``: order creation validates it alone first, compares it with
the texts in force and refuses a stale request before anything else is
judged or written (``OrderCreateMixin._legal_acceptance``), and the whole
request (``OrderCreateFromCartSerializer``, which extends it) carries the
same field.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from page_config.legal_documents import CHECKOUT_CONSENT_SLUGS


class ShownLegalDocumentSerializer(serializers.Serializer):
    """The version of a checkout legal text the buyer was shown."""

    slug = serializers.ChoiceField(
        choices=CHECKOUT_CONSENT_SLUGS,
        help_text=_("The legal page's slug."),
    )
    content_hash = serializers.RegexField(
        r"^[0-9a-f]{64}\Z",
        help_text=_(
            "The page's contentHashes entry for the order's language, as "
            "served with the text shown."
        ),
    )


class ShownLegalDocumentsSerializer(serializers.Serializer):
    """The version of each checkout legal text the buyer was shown."""

    legal_documents = ShownLegalDocumentSerializer(
        many=True,
        required=False,
        write_only=True,
        help_text=_(
            "The version of each of the terms of use and the privacy "
            "policy the buyer was shown, each named once. A version that "
            "is no longer the one in force refuses the order with 409 "
            "legal_document_changed. Optional for now; it will be "
            "required."
        ),
    )

    def validate_legal_documents(
        self, value: list[dict[str, str]]
    ) -> dict[str, str]:
        """The version shown of each checkout legal text, by slug."""
        shown = {
            document["slug"]: document["content_hash"] for document in value
        }
        if len(shown) != len(value):
            raise serializers.ValidationError(
                _("Name each legal document once."),
                code="legal_document_repeated",
            )
        if set(shown) != set(CHECKOUT_CONSENT_SLUGS):
            raise serializers.ValidationError(
                _(
                    "Send the version of both the terms of use and the "
                    "privacy policy."
                ),
                code="legal_document_missing",
            )
        return shown
