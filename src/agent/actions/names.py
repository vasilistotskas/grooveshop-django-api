"""A row's name in every language, as a read or a write answers it: the
shape the writes take, ``{"el": {"name": ...}, "en": {...}}``.
"""

from __future__ import annotations

from parler.models import TranslatableModel
from parler_rest.utils import create_translated_fields_serializer

from core.utils.serializers import TranslatedFieldExtended


def translated(
    model: type[TranslatableModel], names: tuple[str, ...]
) -> TranslatedFieldExtended:
    """The read-only field of ``model``'s texts ``names``, per language."""
    return TranslatedFieldExtended(
        shared_model=model,
        serializer_class=create_translated_fields_serializer(
            model, related_name="translations", meta={"fields": list(names)}
        ),
    )
