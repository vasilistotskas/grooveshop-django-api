"""Provisioning and daily sync both discover the new indexed models."""

from __future__ import annotations

from builder.models import BuilderPageText
from meili.management.commands import meilisearch_sync_all_indexes
from meili.models import IndexMixin
from page_config.models import ContentPageTranslation


def test_provisioning_and_the_daily_sync_reach_the_new_indexes():
    subclasses = set(IndexMixin.__subclasses__())
    assert BuilderPageText in subclasses
    assert ContentPageTranslation in subclasses

    discovered = set(
        meilisearch_sync_all_indexes.Command()._discover_indexable_models()
    )
    assert BuilderPageText in discovered
    assert ContentPageTranslation in discovered
