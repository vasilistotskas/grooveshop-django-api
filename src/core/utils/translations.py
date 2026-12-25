"""The translation metadata parler puts on a translatable model."""

from typing import Any

from django_stubs_ext.db.models.manager import RelatedManager
from parler.models import ParlerOptions, TranslatableModel


def parler_options(
    model: type[TranslatableModel] | TranslatableModel,
) -> ParlerOptions:
    """``model``'s parler metadata: its translation models and fields.

    Parler declares ``_parler_meta = None`` on its base class and sets it on
    each model with translated fields, so it reads as optional everywhere.
    """
    options = model._parler_meta
    assert options is not None
    return options


def translation_rows(instance: TranslatableModel) -> RelatedManager[Any]:
    """``instance.translations``, for a model that declares ``TranslatedFields``.

    Parler generates the row's class and adds the accessor to the model, so
    no checker sees either. Reads a prefetch like the accessor itself.
    """
    return getattr(instance, parler_options(instance).root_rel_name)
