"""The bounded inputs the actions share.

A tier B or C action stores its input while a person decides it, so every
field of it is bounded and reads back as it was given (the registry checks
both). These are the shapes several actions take.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.core.validators import MaxLengthValidator
from django.utils.translation import gettext_lazy as _
from parler.models import TranslatableModel
from parler_rest.fields import TranslatedFieldsField
from rest_framework import serializers


class BoundedListField(serializers.ListField):
    """A ``ListField`` that refuses a list past ``max_length`` before it
    checks any item: DRF checks the length only after every item was
    validated, and a list of primary keys asks the database for each."""

    def __init__(self, *, max_length: int, **kwargs: Any) -> None:
        super().__init__(max_length=max_length, **kwargs)
        self.bound = max_length

    def refuse_too_long(self) -> None:
        self.fail("max_length", max_length=self.bound)

    def to_internal_value(self, data: Any) -> list[Any]:
        if isinstance(data, list) and len(data) > self.bound:
            self.refuse_too_long()
        return super().to_internal_value(data)


# A comment, not a docstring: drf-spectacular would tell the AI app a
# docstring as the input's description. An unknown language code is refused,
# since DRF would drop it and the text given would be lost without a word.
class _TextsByLanguage(serializers.Serializer):
    def to_internal_value(self, data: Any) -> Any:
        if isinstance(data, Mapping):
            if not data:
                raise serializers.ValidationError(
                    TranslatedFieldsField.default_error_messages["empty"],
                    code="empty",
                )
            unknown = {
                code: [
                    _("Unsupported language code. Expected one of: %(codes)s.")
                    % {"codes": ", ".join(sorted(self.fields))}
                ]
                for code in data
                if code not in self.fields
            }
            if unknown:
                raise serializers.ValidationError(unknown)
        return super().to_internal_value(data)


def texts_input(
    model: type[TranslatableModel], names: tuple[str, ...]
) -> type[serializers.Serializer]:
    """The input for the texts ``names`` of ``model``'s translations, per
    language of ``settings.LANGUAGES``:
    ``{"el": {"title": ...}, "en": {...}}``.

    Every text is optional and bounded: by the column's own length, or by
    ``STAFF_AGENT_TEXT_MAX_LENGTH`` where the column has none (rich text).
    The column's validators hold as they do in the admin.
    """
    translation = model._parler_meta.root_model
    fields: dict[str, serializers.Field] = {}
    for name in names:
        column = translation._meta.get_field(name)
        fields[name] = serializers.CharField(
            required=False,
            allow_blank=column.blank,
            max_length=column.max_length
            or settings.STAFF_AGENT_TEXT_MAX_LENGTH,
            label=column.verbose_name,
            validators=[
                validator
                for validator in column.validators
                if not isinstance(validator, MaxLengthValidator)
            ],
        )
    texts = type(f"{model.__name__}Texts", (serializers.Serializer,), fields)
    return type(
        f"{model.__name__}Translations",
        (_TextsByLanguage,),
        {
            code: texts(required=False, label=label)
            for code, label in settings.LANGUAGES
        },
    )
