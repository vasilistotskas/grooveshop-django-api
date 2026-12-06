"""
Meilisearch integration for Django.

This package provides seamless integration between Django models and Meilisearch,
enabling full-text search with automatic indexing via signals.

Quick Start:
    1. Add 'meili' to INSTALLED_APPS
    2. Configure MEILISEARCH settings
    3. Inherit from IndexMixin in your models
    4. Define MeiliMeta class with index configuration

Example:
    from meili import IndexMixin

    class Product(IndexMixin):
        name = models.CharField(max_length=255)
        price = models.DecimalField(...)

        class MeiliMeta:
            filterable_fields = ("name", "price", "category")
            searchable_fields = ("name", "description")
            sortable_fields = ("price", "created_at")

    # Search products
    results = Product.meilisearch.filter(price__gte=100).search("laptop")

Async Tasks:
    from meili.tasks import reindex_model_task

    # Reindex all products asynchronously
    reindex_model_task.delay("product", "product")
"""

lazy from meili.models import IndexMixin
lazy from meili.querysets import IndexQuerySet

__all__ = [
    "IndexMixin",
    "IndexQuerySet",
]
