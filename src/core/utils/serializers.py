"""Serializer fields shared across apps."""

import json

from django.utils.translation import gettext_lazy as _
from parler_rest.fields import TranslatedFieldsField
from rest_framework import serializers

from core.utils.i18n import available_language_codes


class TranslatedFieldExtended(TranslatedFieldsField):
    def to_representation(self, value):
        """Every stored translation in a language this deployment serves,
        with null values as empty strings.

        parler-rest returns every stored row (``value.all()``), so a row in
        another code (one written before ``to_internal_value`` checked the
        keys, or a language since removed) would reach the response. The
        API document closes the map to the served languages
        (``core.api.schema.generate_schema_multi_lang``); this keeps the
        answer to it. Filtered here rather than through parler-rest's own
        language list, which queries once per object and skips the
        prefetch."""
        result = super().to_representation(value)
        if not isinstance(result, dict):
            return result
        supported = available_language_codes()
        served = {
            code: fields for code, fields in result.items() if code in supported
        }
        for fields in served.values():
            if isinstance(fields, dict):
                for field_name, field_value in fields.items():
                    if field_value is None:
                        fields[field_name] = ""
        return served

    def to_internal_value(self, data):
        if data is None:
            return {}
        if isinstance(data, str):
            # Multipart bodies carry `translations` as a JSON string, so
            # this parse is on the customer-reachable path (a blog
            # comment, for one). Unguarded, `translations=not-json{`
            # raised `json.JSONDecodeError` out of the serializer and the
            # request answered HTTP 500 — verified.
            try:
                data = json.loads(data)
            except json.JSONDecodeError:
                self.fail("invalid")
        if not isinstance(data, dict):
            self.fail("invalid")
        if not self.allow_empty and len(data) == 0:
            self.fail("empty")

        # Neither this override nor parler-rest's original checked the
        # KEYS, and they are caller-supplied. Two things followed, both
        # verified against `POST /api/v1/blog/comment`:
        # `{"xx": {...}}` was accepted with 201 and stored a translation
        # row no reader should surface (`to_representation` now drops
        # it), and a code longer than the column raised
        # `DataError: value too long for type character varying(15)` —
        # another 500 from a request any signed-in customer can send.
        supported = available_language_codes()
        result, errors = {}, {}
        for lang_code, model_fields in data.items():
            if lang_code not in supported:
                errors[lang_code] = [
                    _("Unsupported language code. Expected one of: %(codes)s.")
                    % {"codes": ", ".join(sorted(supported))}
                ]
                continue
            serializer = self.serializer_class(data=model_fields)
            if serializer.is_valid():
                result[lang_code] = serializer.validated_data
            else:
                errors[lang_code] = serializer.errors

        if errors:
            raise serializers.ValidationError(errors)
        return result
