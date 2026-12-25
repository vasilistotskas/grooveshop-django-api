"""Store brain retrieval: federated keyword search and redacted review summary.

Both reads serve the storefront editor assistant and ``/mcp/admin`` tools:

- :func:`search` runs one federated Meilisearch query over the store's own
  indexes (products, blog posts, released builder pages and content pages),
  drops kinds whose feature is off, and verifies every returned ref against
  ``references.missing`` so stale index hits never reach a caller.
- :func:`review_summary` aggregates approved, published product reviews and
  returns redacted excerpts without author identity.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.db import connection
from django.db.models import Avg, Count, Exists, OuterRef, Q
from meilisearch.errors import MeilisearchApiError

from blog.models.post import BlogPostTranslation
from builder import references
from builder.errors import NotFoundError, SearchUnavailable
from builder.models import BuilderPageText, DocumentKind, ReferenceKind
from core.retry import SEARCH_TRANSIENT_ERRORS
from core.utils.redaction import redact, redaction_texts
from core.utils.translations import parler_options
from meili._client import client
from meili.models import IndexMixin
from page_config.models import ContentPageTranslation
from product.enum.review import ReviewStatus
from product.models.review import ProductReview
from product.models.translation import ProductTranslation
from tenant.features import feature_on

logger = logging.getLogger(__name__)

#: Kinds ``builder/brain/search`` searches, in canonical order.
BRAIN_KINDS: tuple[ReferenceKind, ...] = (
    ReferenceKind.PRODUCT,
    ReferenceKind.BLOG_POST,
    ReferenceKind.PAGE,
    ReferenceKind.CONTENT_PAGE,
)

#: As choices, for the OpenAPI schema (``ENUM_NAME_OVERRIDES``).
KIND_CHOICES = [(kind.value, kind.label) for kind in BRAIN_KINDS]

#: Longest query string ``builder/brain/search`` and ``builder/brain/reviews``
#: accept.
MAX_QUERY_CHARS = 200

#: Default hit limit when ``limit`` is omitted from ``builder/brain/search``.
DEFAULT_SEARCH_LIMIT = 5

_CROP_LENGTH = 40
_CROP_MARKER = "…"


@dataclass(frozen=True, slots=True)
class _KindSpec:
    model: type[IndexMixin]
    feature: str | None
    title_field: str
    text_field: str
    retrieve: tuple[str, ...]


_SPECS: dict[ReferenceKind, _KindSpec] = {
    ReferenceKind.PRODUCT: _KindSpec(
        model=ProductTranslation,
        feature="catalogue",
        title_field="name",
        text_field="description",
        retrieve=("master_id", "name", "description"),
    ),
    ReferenceKind.BLOG_POST: _KindSpec(
        model=BlogPostTranslation,
        feature="blog",
        title_field="title",
        text_field="body",
        retrieve=("master_id", "title", "body"),
    ),
    ReferenceKind.PAGE: _KindSpec(
        model=BuilderPageText,
        feature=None,
        title_field="title",
        text_field="body",
        retrieve=("name", "source", "title", "body"),
    ),
    ReferenceKind.CONTENT_PAGE: _KindSpec(
        model=ContentPageTranslation,
        feature=None,
        title_field="title",
        text_field="body",
        retrieve=("slug", "title", "body"),
    ),
}


def _truncate(text: str, max_chars: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    cut = collapsed[: max_chars - 1].rsplit(" ", 1)[0]
    if not cut:
        cut = collapsed[: max_chars - 1]
    return f"{cut}…"


def _filter_for(kind: ReferenceKind, locale: str) -> list[str]:
    if kind is ReferenceKind.PRODUCT:
        return ProductTranslation.meilisearch.filter(
            language_code=locale, active=True, is_deleted=False
        ).filters
    if kind is ReferenceKind.BLOG_POST:
        return BlogPostTranslation.meilisearch.filter(
            language_code=locale, is_published=True
        ).filters
    if kind is ReferenceKind.PAGE:
        return BuilderPageText.meilisearch.filter(language_code=locale).filters
    return ContentPageTranslation.meilisearch.filter(
        language_code=locale
    ).filters


def _extract_ref_id(
    kind: ReferenceKind, hit: dict[str, Any]
) -> int | str | None:
    if kind in (ReferenceKind.PRODUCT, ReferenceKind.BLOG_POST):
        raw = hit.get("master_id")
        if raw is None:
            return None
        try:
            return int(raw)
        except TypeError, ValueError:
            return None
    if kind is ReferenceKind.PAGE:
        raw = hit.get("name")
        return str(raw) if raw else None
    raw = hit.get("slug")
    return str(raw) if raw else None


def _build_hit(
    kind: ReferenceKind,
    spec: _KindSpec,
    hit: dict[str, Any],
    locale: str,
) -> dict[str, Any] | None:
    ref_id = _extract_ref_id(kind, hit)
    if ref_id is None:
        return None
    title = " ".join(str(hit.get(spec.title_field) or "").split())
    formatted = hit.get("_formatted")
    raw_snippet = (
        formatted.get(spec.text_field) if isinstance(formatted, dict) else None
    )
    if not raw_snippet:
        raw_snippet = hit.get(spec.text_field) or ""
    snippet = _truncate(str(raw_snippet), settings.BUILDER_BRAIN_SNIPPET_CHARS)
    item: dict[str, Any] = {
        "kind": kind.value,
        "ref": {"kind": kind.value, "id": ref_id},
        "title": title,
        "snippet": snippet,
        "locale": locale,
    }
    if kind is ReferenceKind.PAGE:
        item["source"] = str(hit.get("source") or DocumentKind.PAGE.value)
    return item


def search(
    q: str,
    kinds: Sequence[ReferenceKind],
    locale: str,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> dict[str, Any]:
    """Run one federated search over the store's own indexes."""
    schema = getattr(connection, "schema_name", "public")
    if not schema or schema == "public":
        raise NotFoundError()

    active_kinds = [
        kind
        for kind in kinds
        if (feature := _SPECS[kind].feature) is None or feature_on(feature)
    ]
    kind_values = [kind.value for kind in active_kinds]

    if not active_kinds or len(q) < settings.BUILDER_BRAIN_SEARCH_MIN_CHARS:
        return {"kinds": kind_values, "results": []}

    prefix = f"{schema}__"
    queries: list[dict[str, Any]] = []
    for kind in active_kinds:
        spec = _SPECS[kind]
        index_uid = spec.model.get_meili_index_name()
        if not index_uid.startswith(prefix):
            raise NotFoundError()
        queries.append(
            {
                "indexUid": index_uid,
                "q": q,
                "filter": _filter_for(kind, locale),
                "attributesToRetrieve": list(spec.retrieve),
                "attributesToCrop": [spec.text_field],
                "cropLength": _CROP_LENGTH,
                "cropMarker": _CROP_MARKER,
                "attributesToHighlight": [],
            }
        )

    try:
        response = client.tenant_search_client().multi_search(
            queries, federation={"limit": limit, "offset": 0}
        )
    except SEARCH_TRANSIENT_ERRORS as exc:
        logger.warning("Brain search transient failure: %s", exc)
        raise SearchUnavailable() from exc
    except MeilisearchApiError as exc:
        logger.error("Brain search Meilisearch API error: %s", exc)
        raise SearchUnavailable() from exc

    raw_hits = response.get("hits") if isinstance(response, dict) else []
    built: list[dict[str, Any]] = []
    refs_to_check: dict[str, dict[str, list[str]]] = {}
    for hit in raw_hits or ():
        if not isinstance(hit, dict):
            continue
        federation = hit.get("_federation")
        position = (
            federation.get("queriesPosition")
            if isinstance(federation, dict)
            else None
        )
        if not isinstance(position, int) or not (
            0 <= position < len(active_kinds)
        ):
            continue
        kind = active_kinds[position]
        item = _build_hit(kind, _SPECS[kind], hit, locale)
        if item is None:
            continue
        built.append(item)
        refs_to_check.setdefault(kind.value, {})[str(item["ref"]["id"])] = []

    gone = references.missing(
        refs_to_check, references.catalogue_for(refs_to_check)
    )
    results = [
        item
        for item in built
        if str(item["ref"]["id"]) not in gone.get(item["kind"], set())
    ]
    return {"kinds": kind_values, "results": results}


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def _reviewer_redaction_texts(user: Any) -> list[str]:
    raw_values: list[str] = []
    for candidate in (
        user.get_full_name() if hasattr(user, "get_full_name") else "",
        getattr(user, "first_name", ""),
        getattr(user, "last_name", ""),
        getattr(user, "username", ""),
        getattr(user, "email", ""),
    ):
        if candidate:
            raw_values.append(str(candidate))
    email = getattr(user, "email", "") or ""
    if "@" in email:
        local_part = email.split("@", 1)[0]
        if local_part:
            raw_values.append(local_part)
    phone = getattr(user, "phone", None)
    if phone:
        raw_values.append(str(phone))

    expanded: list[str] = []
    for value in raw_values:
        plain = _strip_accents(value)
        for form in (value, plain):
            expanded.extend((form, form.lower(), form.upper(), form.title()))
    return redaction_texts(*expanded)


def review_summary(
    *,
    product_id: int | None = None,
    q: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    """Aggregate approved, published reviews and return redacted excerpts."""
    visible_products = references.VISIBLE[ReferenceKind.PRODUCT]()
    if product_id is not None and not (
        visible_products.filter(pk=product_id).exists()
    ):
        raise NotFoundError()

    translation_model = parler_options(ProductReview).root_model
    base = ProductReview.objects.filter(
        status=ReviewStatus.TRUE,
        is_published=True,
        product__in=visible_products,
    )
    if product_id is not None:
        base = base.filter(product_id=product_id)
    if q is not None or locale is not None:
        match_q = Q(master=OuterRef("pk"))
        if q is not None:
            match_q &= Q(comment__icontains=q)
        if locale is not None:
            match_q &= Q(language_code=locale)
        base = base.filter(Exists(translation_model.objects.filter(match_q)))

    agg = base.aggregate(
        count=Count("id"),
        avg_rate=Avg("rate"),
        star_1=Count("id", filter=Q(rate__in=(1, 2))),
        star_2=Count("id", filter=Q(rate__in=(3, 4))),
        star_3=Count("id", filter=Q(rate__in=(5, 6))),
        star_4=Count("id", filter=Q(rate__in=(7, 8))),
        star_5=Count("id", filter=Q(rate__in=(9, 10))),
    )
    count = agg["count"] or 0
    average = (
        round(float(agg["avg_rate"]) / 2, 1)
        if count and agg["avg_rate"] is not None
        else None
    )
    distribution = {
        "1": agg["star_1"] or 0,
        "2": agg["star_2"] or 0,
        "3": agg["star_3"] or 0,
        "4": agg["star_4"] or 0,
        "5": agg["star_5"] or 0,
    }

    translations = (
        translation_model.objects.filter(master__in=base)
        .exclude(comment__isnull=True)
        .exclude(comment="")
    )
    if q is not None:
        translations = translations.filter(comment__icontains=q)
    if locale is not None:
        translations = translations.filter(language_code=locale)
    translations = translations.select_related("master__user").order_by(
        "-master__published_at", "-master_id"
    )[: settings.BUILDER_BRAIN_REVIEW_EXCERPTS]

    excerpts: list[dict[str, Any]] = []
    for row in translations:
        review = row.master
        texts = _reviewer_redaction_texts(review.user)
        cleaned = redact(row.comment or "", texts, emails=True, phones=True)
        snippet = _truncate(cleaned, settings.BUILDER_BRAIN_SNIPPET_CHARS)
        timestamp = review.published_at or review.created_at
        excerpts.append(
            {
                "rating": review.rate / 2,
                "text": snippet,
                "locale": row.language_code,
                "month": timestamp.strftime("%Y-%m"),
                "product": {
                    "kind": ReferenceKind.PRODUCT.value,
                    "id": review.product_id,
                },
            }
        )

    return {
        "count": count,
        "average": average,
        "distribution": distribution,
        "excerpts": excerpts,
    }
