import random
import string
from collections.abc import Callable
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db.models import CharField, Model
from django.utils.text import slugify

from core.greeklish import greek_to_greeklish


def default_random_string_generator(size: int = 5) -> str:
    chars = string.ascii_lowercase + string.digits
    return "".join(random.choices(chars, k=size))


@dataclass
class SlugifyConfig:
    instance: Model
    slug_field: str = "slug"
    title_field: str = "title"
    invalid_slug: str = "create"
    size: int = 5
    max_attempts: int = 10
    random_string_generator: Callable[[int], str] = field(
        default_factory=lambda: default_random_string_generator
    )


def _cut(slug: str, length: int) -> str:
    return slug[:length].rstrip("-")


def unique_slugify(config: SlugifyConfig) -> str:
    """Give the instance a free slug made from its title, and return it. It
    fits its field: a Greek letter can be two Latin ones ("ξ" is "ks")."""
    ModelClass: type[Model] = type(config.instance)
    slug_field = ModelClass._meta.get_field(config.slug_field)
    assert isinstance(slug_field, CharField) and slug_field.max_length
    longest = slug_field.max_length
    # ``slugify`` drops what is not ASCII: "Κούπα 12" would be "12".
    title = getattr(config.instance, config.title_field, None) or ""
    base_slug = slugify(greek_to_greeklish(title))
    if base_slug == config.invalid_slug or not base_slug:
        base_slug = f"{config.invalid_slug}-{config.random_string_generator(config.size)}"

    slug = _cut(base_slug, longest)
    attempt = 0

    while attempt < config.max_attempts:
        lookup = {f"{config.slug_field}__iexact": slug}
        if not ModelClass._default_manager.filter(**lookup).exists():
            setattr(config.instance, config.slug_field, slug)
            return slug

        ending = f"-{config.random_string_generator(config.size)}"
        slug = _cut(base_slug, longest - len(ending)) + ending
        attempt += 1

    raise ValidationError(
        f"Unable to generate a unique slug for {ModelClass.__name__} after {config.max_attempts} attempts."
    )
