"""The demo store's pages: builder documents, content pages and the
English legal documents.

``seed_pages`` seeds the builder documents under ``devtools/demo_pages``
once the products and images they name exist; ``publish_content_pages``
publishes and fills the content pages a showcase has to carry;
``seed_legal_english`` writes the English bodies the locale step needs.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from builder import media_services, seeding
from devtools.demo_legal import seed_english_legal_documents
from devtools.demo_media import (
    asset_bytes,
)
from devtools.demo_store import common
from devtools.demo_store.common import bump
from devtools.demo_store.content import (
    CONTENT_PAGES,
    PAGE_IMAGE_ALT,
    PLACEHOLDER_BODY_PREFIX,
)
from page_config.models import ContentPage
from product.models import (
    Product,
)

logger = logging.getLogger(__name__)


_IMAGE_RE = re.compile(r"^\{\{image:([a-z0-9-]+)\}\}$")


_PRODUCT_RE = re.compile(r"^\{\{product:([a-z0-9-]+)\}\}$")


#: The demo store's pages: builder documents (``{key, document, i18n}``,
#: the shape of ``builder/seeds``), exported from production's demo store.
DEMO_PAGES = Path(__file__).resolve().parents[1] / "demo_pages"


DEMO_PAGES_NOTE = "Demo content"


def _resolve_placeholders(
    value, product_ids: dict[str, int], image_ids: dict[str, int]
):
    """Swap the placeholders of a demo page for this store's values.

    A setting that is exactly ``{{image:<key>}}`` becomes the id of that
    demo photograph in this store's media library, and one that is exactly
    ``{{product:<slug>}}`` that product's id here. Both differ per schema,
    and a literal id would bake one store's into another's data.
    """
    if isinstance(value, str):
        if match := _PRODUCT_RE.match(value):
            return product_ids[match.group(1)]
        if match := _IMAGE_RE.match(value):
            return image_ids[match.group(1)]
        return value
    if isinstance(value, list):
        return [
            _resolve_placeholders(item, product_ids, image_ids)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            key: _resolve_placeholders(item, product_ids, image_ids)
            for key, item in value.items()
        }
    return value


def _placeholders(value, pattern: re.Pattern[str]) -> set[str]:
    """The names of every setting of *value* that is exactly one
    placeholder of *pattern*."""
    if isinstance(value, str):
        match = pattern.match(value)
        return {match.group(1)} if match else set()
    if isinstance(value, list):
        return set().union(*(_placeholders(item, pattern) for item in value))
    if isinstance(value, dict):
        return set().union(
            *(_placeholders(item, pattern) for item in value.values())
        )
    return set()


def _product_slugs(value) -> set[str]:
    return _placeholders(value, _PRODUCT_RE)


def _image_keys(value) -> set[str]:
    return _placeholders(value, _IMAGE_RE)


def _library_image(key: str, data: bytes, alt: dict[str, str]) -> int:
    """The id of demo photograph *key* (its bytes *data*) in this store's
    media library, put there with its alt text *alt* the first time: the
    library knows a file it holds by its content."""
    upload = SimpleUploadedFile(f"{key}.avif", data, content_type="image/avif")
    return media_services.store_file(upload, alt=alt).asset.pk


def seed_pages() -> dict[str, int]:
    """Release the demo store's pages and menus through the page builder.

    ``builder.seeding.seed_with_content`` does the writing: one release,
    every document validated against the store's catalogue with its
    references, and NOTHING written on a store an editor has touched, so a
    re-run, or a run on a store restored from production, leaves its pages
    alone; such a store gets no library image either. The products a page
    names must exist (products seed first), and a missing one raises naming
    its slug. Every needed photograph and its alt text are read before any
    image is stored, so a missing asset or alt entry writes nothing.
    """
    seeds = seeding.load_seeds(DEMO_PAGES)
    if not seeding.accepts_content():
        return {"pages_left_alone": len(seeds)}
    slugs = set().union(
        *(
            _product_slugs(seed.data) | _product_slugs(seed.i18n)
            for seed in seeds
        )
    )
    product_ids = dict(
        Product.objects.filter(slug__in=slugs).values_list("slug", "pk")
    )
    if missing := slugs - product_ids.keys():
        raise KeyError(f"Demo pages name missing products: {sorted(missing)}")
    image_keys = sorted(set().union(*(_image_keys(s.data) for s in seeds)))
    uploads = [
        (key, asset_bytes(key), PAGE_IMAGE_ALT[key]) for key in image_keys
    ]
    image_ids = {
        key: _library_image(key, data, alt) for key, data, alt in uploads
    }
    resolved = [
        seeding.Seed(
            key=seed.key,
            data=_resolve_placeholders(seed.data, product_ids, image_ids),
            i18n=_resolve_placeholders(seed.i18n, product_ids, image_ids),
        )
        for seed in seeds
    ]
    if seeding.seed_with_content(resolved, note=DEMO_PAGES_NOTE) is None:
        return {"pages_left_alone": len(resolved)}
    return {"pages_seeded": len(resolved)}


def seed_legal_english() -> dict[str, int]:
    """English bodies for the three legal documents.

    Must run BEFORE ``locales``: ``Tenant`` refuses to serve a locale
    whose legal documents have no body in it, so without this the
    locale step is blocked and every English translation the seeder
    writes stays unreachable.
    """
    if not common.current_tenant_is_demo():
        return {"skipped_not_a_demo_tenant": 1}
    return seed_english_legal_documents()


def _write_seo(
    instance,
    seo: dict[str, tuple[str, str]],
    report: dict[str, int],
) -> None:
    """Write a translated SEO title and description per language.

    ``seo`` maps a language code to ``(title, description)``. A language
    whose translation already carries either value is left alone — an
    operator's own SEO is never overwritten, and a re-run is a no-op.
    The translation row is created when the language has none yet.
    """
    for language, (title, description) in seo.items():
        existing = instance.translations.filter(language_code=language).first()
        if existing is not None and (
            existing.seo_title or existing.seo_description
        ):
            bump(report, "seo_kept")
            continue
        instance.set_current_language(language)
        instance.seo_title = title[:70]
        instance.seo_description = description[:300]
        instance.save()
        bump(report, "seo_written")
    instance.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)


def publish_content_pages() -> dict[str, int]:
    """Publish and fill the content pages a showcase has to carry.

    ``faq``, ``shipping-info`` and ``return-policy`` — see the note
    above ``CONTENT_PAGES`` for why those three and not the others.

    The seeded placeholder body is REPLACED only while it is still the
    placeholder: a merchant who has written real content keeps it, and
    a re-run after that is a no-op.

    The English copy is written where English is absent or empty, the
    same rule ``demo_legal`` applies. It is not decoration: a navigation
    link that points at a content page takes its label from the PAGE's
    translated title rather than from the menu (``build_navigation_menu``
    — storing a copy in the menu would freeze it at seed time), so
    without an English title these two pages put "Συχνές Ερωτήσεις" and
    "Πληροφορίες Αποστολής" in the middle of an otherwise English
    footer.
    """
    report: dict[str, int] = {}
    for slug, content in CONTENT_PAGES.items():
        page = ContentPage.objects.filter(slug=slug).first()
        if page is None:
            # A row this seeder OWNS is created; a row provisioning owns
            # is reported. `faq`, `shipping-info` and `return-policy`
            # come from `page_config.content_pages` at tenant creation, so
            # their absence means the schema is under-provisioned and
            # should be said out loud rather than papered over. The
            # AI-ready page has no such origin — it is showcase content,
            # and this is the only thing that writes it.
            if not content.get("create_if_missing"):
                logger.warning(
                    "Content page %s is missing from this schema", slug
                )
                bump(report, "missing")
                continue
            page = ContentPage(slug=slug)
            page.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
            page.title = content["title"]
            page.body = content["body"]
            page.save()
            bump(report, "created")

        _write_seo(
            page,
            {
                "el": (content["seo_title"], content["seo_description"]),
                "en": (content["seo_title_en"], content["seo_description_en"]),
            },
            report,
        )

        english = page.translations.filter(language_code="en").first()
        if english is None or not (english.body or "").strip():
            page.set_current_language("en")
            page.title = content["title_en"]
            page.body = content["body_en"]
            page.save()
            bump(report, "english_written")
            page.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
        else:
            bump(report, "english_kept")

        translation = page.translations.filter(language_code="el").first()
        if translation is not None:
            body = (translation.body or "").strip()
            if body.startswith(PLACEHOLDER_BODY_PREFIX):
                translation.title = content["title"]
                translation.body = content["body"]
                translation.save()
                bump(report, "body_written")
            else:
                bump(report, "body_kept")

        changed: list[str] = []
        if not page.is_published:
            page.is_published = True
            page.published_at = page.published_at or timezone.now()
            changed += ["is_published", "published_at"]
        if changed:
            page.save(update_fields=changed)
            bump(report, "published")
        else:
            bump(report, "unchanged")
    return report
