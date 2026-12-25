"""The translated texts of a product, and what Meilisearch indexes of them.

``ProductTranslation`` is the index document of the catalogue search: one
row per product and language, with the product's own fields folded in
(``MeiliMeta``, ``get_additional_meili_fields``). ``Product`` itself lives in
``product.models.product``.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Prefetch
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from parler.fields import TranslationsForeignKey
from parler.models import TranslatedFieldsModel

from core.fields.rich_text import RichTextField
from core.models import SeoTranslationModel
from core.utils.html_text import visible_text
from meili.models import IndexMixin
from product.managers.product import likes_count_expression
from product.models.product import Product
from search.transliteration import (
    greeklish_shadow,
    greeklish_shadow_alt,
    greeklish_variants,
)
lazy from promotion.offers import offer_kind_expression


# Suppression is a stubs artefact, not a real override conflict: the two
# bases declare the method with signatures that django-stubs types
# differently, and ty reports the pair rather than a mismatch in the code
# written here.
class ProductTranslation(
    TranslatedFieldsModel, SeoTranslationModel, IndexMixin
):  # ty: ignore[incompatible-method-override]
    master = TranslationsForeignKey(
        "product.Product",
        on_delete=models.CASCADE,
        related_name="translations",
        null=True,
    )
    name = models.CharField(_("Name"), max_length=255, blank=True, default="")
    description = RichTextField(_("Description"), blank=True, default="")
    feed_title = models.CharField(
        _("Feed title"),
        max_length=150,
        blank=True,
        null=True,
        help_text=_(
            "The title shown in Google Merchant Center and the other "
            "product feeds instead of the product name. Up to 150 "
            "characters. Empty → the product name is used."
        ),
    )

    safety_information = RichTextField(
        _("Warnings and safety information"),
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The warnings and safety instructions printed on the product, on "
            "its packaging or in its leaflet, in this language. Leave empty "
            "if the product has none."
        ),
    )

    class Meta:
        app_label = "product"
        db_table = "product_product_translation"
        unique_together = ("language_code", "master")
        verbose_name = _("Product Translation")
        verbose_name_plural = _("Product Translations")

    @classmethod
    def get_meilisearch_queryset(cls):
        """Return optimized queryset for bulk indexing."""
        return (
            cls.objects.select_related(
                "master", "master__category", "master__vat", "master__brand"
            )
            .prefetch_related(
                "master__category__translations",
                "master__product_attributes__attribute_value__attribute__translations",
                "master__product_attributes__attribute_value__translations",
            )
            .annotate(
                _likes_count=likes_count_expression("master_id"),
                _offer_kind=offer_kind_expression("master__"),
            )
        )

    @classmethod
    def get_search_result_queryset(cls):
        """Optimized queryset for hydrating Meilisearch product hits.

        The search-result serializer reads ``obj.master.{slug, price,
        final_price, vat.value, likes_count, review_average, main_image_path}``
        per hit, so the master is prefetched through the Product optimizers
        that annotate ``likes_count`` / ``review_average`` (matching the
        property names — NOT the ``_``-prefixed indexing annotations) and
        prefetch its main image. Without this the enrichment loop runs ~4 DB
        queries per hit on the hottest public endpoint (G0336/G0351).

        The category and its translations are prefetched: two queries for
        the whole page of hits, however many hits share a category.
        """
        master_qs = (
            Product.objects.select_related("vat", "brand")
            .with_counts()
            .with_offer_kind()
            .with_main_image()
            .prefetch_related("category__translations")
        )
        return cls.objects.prefetch_related(
            Prefetch("master", queryset=master_qs)
        )

    def meili_filter(self) -> bool:
        """
        Determine if this translation should be indexed.

        Only index translations for active, non-deleted products.
        """
        if not self.master_id:
            return False
        try:
            return self.master.active and not self.master.is_deleted
        except Product.DoesNotExist:
            return False

    class MeiliMeta(IndexMixin.MeiliMeta):
        # Exactly the fields ``search.views.product`` filters or facets on. Each
        # one is indexed for filtering, so a field nothing filters by
        # (``name``, ``stock``, ``discount_percent``, ``master_id``,
        # ``attributes``, ``category_name``) stays out; it is still
        # indexed as a document field through its searchable, displayed
        # or additional-field entry. ``attribute_values`` carries every
        # attribute's value ids in ONE facet, see ``faceting`` below.
        filterable_fields = (
            "language_code",
            "category",
            "brand",
            "attribute_values",
            "active",
            "is_deleted",
            "in_stock",
            "on_offer",
            "effective_price",
            "likes_count",
            "view_count",
        )
        # Compared with ``<`` / ``>=`` (price and popularity minimums and
        # maximums) and read as ``facetStats`` (the sidebar ranges).
        range_fields = (
            "effective_price",
            "likes_count",
            "view_count",
        )
        # Nothing calls the facet-search endpoint, so its database is not
        # built.
        facet_search = False
        # ``*_greeklish_variants`` bags exist only for the SHORT fields
        # (name/brand/category/attributes) — expanding every description word would
        # bloat the index and pollute ranking for no realistic recall
        # gain.
        searchable_fields = (
            "master_id",
            "sku",
            "gtin",
            "mpn",
            "name",
            "name_greeklish",
            "name_greeklish_alt",
            "name_greeklish_variants",
            "brand_name",
            "brand_name_greeklish",
            "brand_name_greeklish_alt",
            "brand_name_greeklish_variants",
            "category_name",
            "category_name_greeklish",
            "category_name_greeklish_alt",
            "category_name_greeklish_variants",
            "description",
            "description_greeklish",
            "description_greeklish_alt",
            "attribute_names",
            "attribute_names_greeklish",
            "attribute_names_greeklish_alt",
            "attribute_names_greeklish_variants",
            "attribute_values_text",
            "attribute_values_text_greeklish",
            "attribute_values_text_greeklish_alt",
            "attribute_values_text_greeklish_variants",
        )
        displayed_fields = (
            "id",
            "master_id",
            "name",
            "description",
            "language_code",
            "likes_count",
            "final_price",
            "effective_price",
            "view_count",
            "category",
            "category_name",
            "stock",
            "prior_price",
            "announced_discount_percent",
            "active",
            "is_deleted",
            "attributes",
            "attribute_data",
        )
        # The four ``sort`` values of ``search.params``. ``discount_percent``
        # ranks through ``ranking_rules`` below, which needs no sortable
        # entry.
        sortable_fields = (
            "likes_count",
            "effective_price",
            "view_count",
            "created_at",
        )
        # Custom rule tail, in business-priority order: availability
        # dominates (a binary signal - stock QUANTITY is not relevance),
        # then demonstrated shopper preference (click_score, refreshed by
        # search.tasks.update_click_scores), then promotions.
        ranking_rules = [
            "words",
            "typo",
            "proximity",
            "attribute",
            "sort",
            "exactness",
            "in_stock:desc",
            "click_score:desc",
            "discount_percent:desc",
        ]
        synonyms = {
            # English synonyms
            "laptop": ["notebook", "portable computer"],
            "notebook": ["laptop", "portable computer"],
            "phone": ["mobile", "smartphone", "cellphone"],
            "mobile": ["phone", "smartphone", "cellphone"],
            "smartphone": ["phone", "mobile", "cellphone"],
            # Greek synonyms
            "υπολογιστής": ["κομπιούτερ", "pc"],
            "κομπιούτερ": ["υπολογιστής", "pc"],
            "τηλέφωνο": ["κινητό"],
            "κινητό": ["τηλέφωνο"],
        }
        # Same thresholds as BlogPostTranslation — cross-index
        # consistency matters because the storefront shows both result
        # lists for one query side by side.
        # The looser historical {3, 5} setting gave 5-char words a
        # two-typo budget, which let first-character noise match
        # ("aroma" → "xroma"); transliteration-convention matching is
        # the job of the ``*_greeklish_variants`` bags, not typos.
        typo_tolerance = {
            "enabled": True,
            "minWordSizeForTypos": {"oneTypo": 4, "twoTypos": 8},
            "disableOnWords": [],
            # A code matches exactly or not at all: with typos allowed a
            # barcode one digit off finds a different product.
            "disableOnAttributes": ["sku", "gtin", "mpn"],
        }
        # ``attribute_values`` is one facet holding every attribute's
        # value ids, returned in lexicographic order and cut at this cap:
        # a cap below the number of distinct values silently drops ids
        # (20 did, on the demo store). 500 leaves headroom over the
        # ~100 values a store has today.
        faceting = {"maxValuesPerFacet": 500}
        # Past ~20000 hits the engine spends seconds per query counting
        # them (https://www.meilisearch.com/docs/learn/indexing/indexing_best_practices);
        # no listing pages that deep, and a count above the cap is
        # reported as the cap.
        pagination = {"maxTotalHits": 20_000}
        search_cutoff_ms = 1500

    @classmethod
    def get_additional_meili_fields(cls):
        return {
            "master_id": lambda obj: obj.master_id,
            "name_greeklish": lambda obj: greeklish_shadow(obj.name),
            "name_greeklish_alt": lambda obj: greeklish_shadow_alt(obj.name),
            "name_greeklish_variants": lambda obj: greeklish_variants(obj.name),
            # The description is HTML: the index holds the words a
            # reader sees, never the tag and attribute text around them.
            "description": lambda obj: visible_text(obj.description),
            "description_greeklish": lambda obj: greeklish_shadow(
                visible_text(obj.description)
            ),
            "description_greeklish_alt": lambda obj: greeklish_shadow_alt(
                visible_text(obj.description)
            ),
            "likes_count": lambda obj: (
                getattr(obj, "_likes_count", 0) or obj.master.likes_count
            ),
            "view_count": lambda obj: obj.master.view_count,
            "final_price": lambda obj: float(obj.master.final_price.amount),
            "effective_price": lambda obj: (
                None
                if obj.master.effective_price is None
                else float(obj.master.effective_price)
            ),
            "discount_percent": lambda obj: float(obj.master.discount_percent),
            "prior_price": lambda obj: (
                None
                if obj.master.prior_price is None
                else float(obj.master.prior_price)
            ),
            "announced_discount_percent": lambda obj: (
                obj.master.announced_discount_percent
            ),
            "on_offer": lambda obj: obj.indexed_offer_kind() is not None,
            "created_at": lambda obj: (
                obj.master.created_at.isoformat()
                if obj.master.created_at
                else None
            ),
            "category": lambda obj: obj.master.category_id,
            "brand": lambda obj: obj.master.brand_id,
            "sku": lambda obj: obj.master.sku,
            "gtin": lambda obj: obj.master.gtin,
            "mpn": lambda obj: obj.master.mpn,
            "brand_name": lambda obj: cls._brand_name(obj),
            "brand_name_greeklish": lambda obj: greeklish_shadow(
                cls._brand_name(obj)
            ),
            "brand_name_greeklish_alt": lambda obj: greeklish_shadow_alt(
                cls._brand_name(obj)
            ),
            "brand_name_greeklish_variants": lambda obj: greeklish_variants(
                cls._brand_name(obj)
            ),
            "category_name": lambda obj: cls._category_name(obj),
            "category_name_greeklish": lambda obj: greeklish_shadow(
                cls._category_name(obj)
            ),
            "category_name_greeklish_alt": lambda obj: greeklish_shadow_alt(
                cls._category_name(obj)
            ),
            "category_name_greeklish_variants": lambda obj: greeklish_variants(
                cls._category_name(obj)
            ),
            "stock": lambda obj: obj.master.stock,
            "in_stock": lambda obj: obj.master.stock > 0,
            "click_score": lambda obj: obj.master.click_score,
            "active": lambda obj: obj.master.active,
            "is_deleted": lambda obj: obj.master.is_deleted,
            "attributes": lambda obj: list(
                obj.master.product_attributes.values_list(
                    "attribute_value__attribute_id", flat=True
                ).distinct()
            ),
            "attribute_values": lambda obj: list(
                obj.master.product_attributes.values_list(
                    "attribute_value_id", flat=True
                )
            ),
            **cls._attribute_meili_fields(),
        }

    @staticmethod
    def _brand_name(obj) -> str | None:
        brand = obj.master.brand
        return brand.name if brand else None

    @staticmethod
    def _category_name(obj) -> str | None:
        category = obj.master.category
        if not category:
            return None
        return category.safe_translation_getter(
            "name", language_code=obj.language_code, any_language=True
        )

    def indexed_offer_kind(self) -> str | None:
        """``offer_kind`` from the bulk queryset's annotation, else resolved.

        ``get_meilisearch_queryset`` annotates ``_offer_kind`` so a full
        reindex costs no query per document; the single-document task
        loads a bare row and resolves it with one.
        """
        if "_offer_kind" in self.__dict__:
            return self.__dict__["_offer_kind"]
        return self.master.offer_kind

    @staticmethod
    def _attribute_meili_fields():
        _cache = {}

        def _fetch(obj):
            obj_id = id(obj)
            if obj_id not in _cache:
                attrs = list(
                    obj.master.product_attributes.select_related(
                        "attribute_value__attribute"
                    ).prefetch_related(
                        "attribute_value__translations",
                        "attribute_value__attribute__translations",
                    )
                )
                names = []
                values_text = []
                data = []
                for pa in attrs:
                    attr_name = (
                        pa.attribute_value.attribute.safe_translation_getter(
                            "name",
                            language_code=obj.language_code,
                            any_language=True,
                        )
                    )
                    attr_value = pa.attribute_value.safe_translation_getter(
                        "value",
                        language_code=obj.language_code,
                        any_language=True,
                    )
                    if attr_name:
                        names.append(attr_name)
                    if attr_value:
                        values_text.append(attr_value)
                    data.append(
                        {
                            "attribute_id": pa.attribute_value.attribute_id,
                            "attribute_name": attr_name,
                            "value_id": pa.attribute_value_id,
                            "value": attr_value,
                        }
                    )
                _cache[obj_id] = (
                    " ".join(names),
                    " ".join(values_text),
                    data,
                )
            return _cache[obj_id]

        return {
            "attribute_names": lambda obj: _fetch(obj)[0],
            "attribute_names_greeklish": lambda obj: greeklish_shadow(
                _fetch(obj)[0]
            ),
            "attribute_names_greeklish_alt": lambda obj: greeklish_shadow_alt(
                _fetch(obj)[0]
            ),
            "attribute_names_greeklish_variants": lambda obj: (
                greeklish_variants(_fetch(obj)[0])
            ),
            "attribute_values_text": lambda obj: _fetch(obj)[1],
            "attribute_values_text_greeklish": lambda obj: greeklish_shadow(
                _fetch(obj)[1]
            ),
            "attribute_values_text_greeklish_alt": lambda obj: (
                greeklish_shadow_alt(_fetch(obj)[1])
            ),
            "attribute_values_text_greeklish_variants": lambda obj: (
                greeklish_variants(_fetch(obj)[1])
            ),
            "attribute_data": lambda obj: _fetch(obj)[2],
        }

    def __str__(self):
        name = self.name or gettext("Untitled")
        return f"{name} ({self.language_code})"
