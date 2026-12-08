"""Every indexed model pins the shared {4, 8} typo tolerance."""

from __future__ import annotations

from django.apps import apps

from blog.models.post import BlogPostTranslation
from builder.models import BuilderPageText
from meili.models import IndexMixin
from page_config.models import ContentPageTranslation
from product.models.translation import ProductTranslation


def test_every_indexed_model_pins_the_shared_typo_tolerance():
    models = {
        model for model in apps.get_models() if issubclass(model, IndexMixin)
    }
    assert models == {
        ProductTranslation,
        BlogPostTranslation,
        BuilderPageText,
        ContentPageTranslation,
    }
    for model in models:
        typo = model.MeiliMeta.typo_tolerance
        assert typo is not None, f"{model.__name__} missing typo_tolerance"
        assert typo["enabled"] is True
        assert typo["minWordSizeForTypos"] == {"oneTypo": 4, "twoTypos": 8}
