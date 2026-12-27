from __future__ import annotations

import pytest

from blog.factories.post import BlogPostFactory
from core.utils.generators import SlugifyConfig, unique_slugify
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models.brand import Brand
from tests.utils.model_fields import model_field


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Κούπα καφέ 12", "koupa-kafe-12"),
        ("ΚΟΥΠΑ", "koupa"),
        ("Κου\u0301πα", "koupa"),
        ("Coffee Mug", "coffee-mug"),
    ],
)
def test_a_greek_title_keeps_its_words(title, slug):
    brand = Brand(name=title)

    # Any text column does: what is taken is looked for in ``slug_field``.
    assert (
        unique_slugify(
            SlugifyConfig(instance=brand, slug_field="name", title_field="name")
        )
        == slug
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("factory", "title_field"),
    [
        (ProductFactory, "name"),
        (ProductCategoryFactory, "name"),
        (BlogPostFactory, "title"),
    ],
)
def test_an_address_fits_its_field(factory, title_field):
    """A "ξ" is two Latin letters, so 255 of them are 510."""
    made = []
    for _each in range(2):
        row = factory()
        row.set_current_language("el")
        setattr(row, title_field, "ξ" * 255)
        row.slug = ""
        row.save()
        row.refresh_from_db()
        made.append(row.slug)

    first, second = made
    assert first == ("ks" * 128)[:255]
    # The next of that name has its ending, and still fits.
    assert second[:250] == first[:249] + "-"
    assert len(second) == 255


@pytest.mark.django_db
def test_an_address_is_not_cut_at_a_hyphen():
    """What is cut off can leave one at the end."""
    longest = model_field(Brand, "name").max_length
    assert longest is not None
    brand = Brand(name=f"{'a' * (longest - 1)} b")

    slug = unique_slugify(
        SlugifyConfig(instance=brand, slug_field="name", title_field="name")
    )

    assert slug == "a" * (longest - 1)
