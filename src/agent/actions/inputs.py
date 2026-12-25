"""The bounded inputs the actions share.

A tier B or C action stores its input while a person decides it, so every
field of it is bounded and reads back as it was given (the registry checks
both). These are the shapes several actions take.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import Any

from django.conf import settings
from django.core.validators import MaxLengthValidator
from django.db.models import Field, Model, QuerySet
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from parler.models import TranslatableModel
from parler_rest.fields import TranslatedFieldsField
from rest_framework import serializers
from rest_framework.fields import empty
from rest_framework.relations import PrimaryKeyRelatedField

from core.fields.plain_text import PlainTextField, normalize_plain_text
from core.fields.rich_text import RichTextField, stored_rich_text
from core.utils.translations import parler_options, translation_rows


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


def has_visible_character(text: str) -> bool:
    """Whether *text* shows anything: spaces, controls and format characters
    (a zero-width space, a direction mark) do not."""
    return any(unicodedata.category(char)[0] not in "CZ" for char in text)


class _StoredCharField(serializers.CharField):
    """A text validated as its column validates it, then turned into what
    saving it would store, so the person approves what will be written.

    ``stored`` is the column's own function; it is applied until it changes
    nothing more, so the save that follows changes nothing either.
    """

    def __init__(self, *, stored: Callable[[str], str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stored = stored

    def run_validation(self, data: Any = empty) -> str:
        given = super().run_validation(data)
        value = given
        while (changed := self.stored(value).strip()) != value:
            value = changed
        if has_visible_character(given) and not value:
            raise serializers.ValidationError(
                _("This text would be saved as empty."), code="saved_empty"
            )
        # Normalising can lengthen it (a link gains its ``rel``), and what
        # a proposal stores is bounded.
        if self.max_length is not None and len(value) > self.max_length:
            raise serializers.ValidationError(
                self.error_messages["max_length"].format(
                    max_length=self.max_length
                ),
                code="max_length",
            )
        return value


def _as_stored(column: Field) -> Callable[[str], str] | None:
    """What *column*'s save does to a text, or ``None`` when it keeps it."""
    if isinstance(column, RichTextField):
        return stored_rich_text
    if isinstance(column, PlainTextField):
        return normalize_plain_text
    return None


# A comment, not a docstring: drf-spectacular would tell the AI app a
# docstring as the input's description. An unknown language code or text
# name is refused, since DRF would drop it and what was given would be lost
# without a word; a language with no text would change nothing.
class _TextsByLanguage(serializers.Serializer):
    def to_internal_value(self, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return super().to_internal_value(data)
        empty_message = TranslatedFieldsField.default_error_messages["empty"]
        if not data:
            raise serializers.ValidationError(empty_message, code="empty")
        problems: dict[str, Any] = {}
        for code, texts in data.items():
            if code not in self.fields:
                problems[code] = [
                    _("Unsupported language code. Expected one of: %(codes)s.")
                    % {"codes": ", ".join(sorted(self.fields))}
                ]
            elif isinstance(texts, Mapping):
                language = self.fields[code]
                assert isinstance(language, serializers.Serializer)
                known = language.fields
                if not texts:
                    problems[code] = [empty_message]
                elif unknown := [name for name in texts if name not in known]:
                    problems[code] = {
                        name: [_("There is no such text.")] for name in unknown
                    }
        if problems:
            raise serializers.ValidationError(problems)
        return super().to_internal_value(data)


class LabelledChoiceField(serializers.ChoiceField):
    """A choice of some of an enum's values: ``labels`` names every value,
    so the approval page can name the one a row holds now."""

    def __init__(
        self, *, labels: Mapping[str, StrOrPromise], **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.labels = labels


def locked[M: Model](queryset: QuerySet[M], chosen: M, name: str) -> M:
    """*chosen*, the object the input field *name* named, read again from
    *queryset* under a row lock: it may have changed or gone since the
    input was checked. A gone one answers as an unknown id does."""
    found = queryset.select_for_update().filter(pk=chosen.pk).first()
    if found is None:
        raise serializers.ValidationError(
            {
                name: [
                    PrimaryKeyRelatedField.default_error_messages[
                        "does_not_exist"
                    ].format(pk_value=chosen.pk)
                ]
            },
            code="does_not_exist",
        )
    return found


def missing_text(
    translations: Mapping[str, Mapping[str, Any]],
    name: str,
    message: StrOrPromise,
    *,
    has: Iterable[str] = (),
) -> dict[str, dict[str, list[StrOrPromise]]] | None:
    """The first language of *translations* left without the text *name*
    an object needs, as a field error, or ``None``.

    Given blank is refused, and a language the object does not have yet
    (any, for a new one) needs it.
    """
    for language, texts in translations.items():
        if (name in texts or language not in has) and not has_visible_character(
            str(texts.get(name, ""))
        ):
            return {language: {name: [message]}}
    return None


def set_texts(
    instance: TranslatableModel,
    translations: Mapping[str, Mapping[str, Any]],
) -> None:
    """Set each language's texts on a new *instance*; its ``save`` writes
    them. A saved one takes ``save_texts``."""
    for language, texts in translations.items():
        instance.set_current_language(language)
        for name, text in texts.items():
            setattr(instance, name, text)


def save_texts(
    instance: TranslatableModel,
    translations: Mapping[str, Mapping[str, Any]],
) -> None:
    """Write the texts given to a saved *instance*, and no others.

    Saving a whole translation row would run every column's ``pre_save``
    again, normalising a plain text or a body the change does not name, which
    nobody asked for or approved.
    """
    rows = {row.language_code: row for row in translation_rows(instance).all()}
    for language, texts in translations.items():
        row = rows.get(language)
        if row is None:
            translation_rows(instance).create(language_code=language, **texts)
            continue
        for name, text in texts.items():
            setattr(row, name, text)
        row.save(update_fields=list(texts))


def texts_now(
    instance: TranslatableModel,
    translations: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """What setting *translations* would overwrite: the same languages and
    texts as they are stored, ``None`` for a language *instance* lacks."""
    rows = {row.language_code: row for row in translation_rows(instance).all()}
    return {
        language: {
            name: getattr(rows.get(language), name, None) for name in texts
        }
        for language, texts in translations.items()
    }


def texts_to_publish(
    instance: TranslatableModel, names: tuple[str, ...]
) -> list[tuple[str, str]]:
    """The texts *names* that *instance* holds, for ``Action.publishes``: a
    label ("Greek / Name") and the text, language by language."""
    rows = {row.language_code: row for row in translation_rows(instance).all()}
    model = parler_options(instance).root_model
    return [
        (f"{language} / {model._meta.get_field(name).verbose_name}", text)
        for code, language in settings.LANGUAGES
        if code in rows
        for name in names
        if (text := getattr(rows[code], name))
    ]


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
    translation = parler_options(model).root_model
    fields: dict[str, serializers.Field] = {}
    for name in names:
        column = translation._meta.get_field(name)
        stored = _as_stored(column)
        fields[name] = (
            partial(_StoredCharField, stored=stored)
            if stored
            else serializers.CharField
        )(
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
