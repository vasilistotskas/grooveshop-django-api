"""The translation metadata parler puts on a translatable model."""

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
