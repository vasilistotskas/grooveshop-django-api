from __future__ import annotations

import pytest

from core.utils.generators import SlugifyConfig, unique_slugify
from product.models.brand import Brand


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
