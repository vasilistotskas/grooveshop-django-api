"""The legal texts a buyer was shown, as an order request names them.

``ShownLegalDocumentsSerializer`` is the ``legalDocuments`` part of
``POST /order``: order creation validates it alone first, compares it with
the texts in force and refuses a stale request before anything else is
judged or written (``OrderCreateMixin._legal_acceptance``), and the whole
request (``OrderCreateFromCartSerializer``, which extends it) carries the
same field.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from django.core.validators import RegexValidator
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.utils import html

from core.store_setting_shapes import StrictCharField
from page_config.legal_documents import CHECKOUT_CONSENT_SLUGS


class ShownLegalDocumentListSerializer(serializers.ListSerializer):
    """A list that a form body cannot send without it being judged.

    DRF reads a list of objects from a form or multipart body only as
    indexed keys (``legalDocuments[0]slug``) and treats any other key
    naming the field (a bare ``legalDocuments``, ``legalDocuments[]``) as
    an absent field, which would skip the version check. Such a key is
    handed to validation as it came instead, which refuses it with
    ``not_a_list``.
    """

    def bind(self, field_name: str, parent: serializers.BaseSerializer) -> None:
        super().bind(field_name, parent)
        name = re.escape(field_name)
        self._keys = re.compile(rf"{name}(?:[\[.]|\Z)")
        self._indexed_keys = re.compile(rf"{name}\[[0-9]+\]")

    def get_value(self, dictionary: Mapping[str, Any]) -> Any:
        if html.is_html_input(dictionary):
            for key in dictionary:
                if self._keys.match(key) and not self._indexed_keys.match(key):
                    return dictionary[key]
        return super().get_value(dictionary)


class ShownLegalDocumentSerializer(serializers.Serializer):
    """The version of a checkout legal text the buyer was shown."""

    slug = serializers.ChoiceField(
        choices=CHECKOUT_CONSENT_SLUGS,
        help_text=_("The legal page's slug."),
    )
    content_hash = StrictCharField(
        validators=[RegexValidator(r"^[0-9a-f]{64}\Z", code="invalid")],
        help_text=_(
            "The page's contentHashes entry for the order's language, as "
            "served with the text shown."
        ),
    )

    class Meta:
        list_serializer_class = ShownLegalDocumentListSerializer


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
