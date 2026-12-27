"""The demo store's catalogue seeders: brands, categories, products,
tags, reviews, feedback, the wholesale programme, the blog, the promotions
and the price history.

The data they read is in ``content`` and ``devtools.demo_catalogue``;
reviews, blog, promotions and price history are datasets of their own
(``devtools.demo_reviews``, ``demo_blog``, ``demo_promotions``,
``demo_price_history``) that these functions hand the parts they must
not own (how a translation is written, how an asset reaches tenant
storage).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from measurement.measures import Weight

from b2b.models import BusinessProfile, CustomerGroup, PriceListItem
from contact.models import Feedback
from devtools.demo_blog import seed_blog as _seed_blog
from devtools.demo_catalogue import (
    CATEGORIES,
    PRODUCTS,
    VARIANT_GROUP_NAMES,
    arrival_days_ago,
    arrival_hour,
    specs_for,
    view_count,
)
from devtools.demo_media import (
    ensure_asset,
    ensure_assets,
    storage_name,
)
from devtools.demo_price_history import (
    seed_price_history as _seed_price_history,
)
from devtools.demo_promotions import seed_promotions as _seed_promotions
from devtools.demo_reviews import seed_reviews as _seed_reviews
from devtools.demo_store import common
from devtools.demo_store.common import bump, translate
from devtools.demo_store.content import (
    ATTRIBUTE_NAMES_EN,
    BRANDS,
    BUSINESS_PROFILES,
    CUSTOMER_GROUPS,
    DEMO_MARKER,
    FEEDBACK,
    PRICE_LIST_NET,
    PRODUCT_BLURB,
    PRODUCT_BLURB_EN,
    TAG_PRODUCT_RULES,
    TAGS,
)
from product.enum.category import CategoryImageTypeEnum
from product.models import (
    Attribute,
    AttributeValue,
    Brand,
    Product,
    ProductAttribute,
    ProductCategory,
    ProductCategoryImage,
    ProductImage,
    ProductVariantGroup,
)
from tag.models import Tag, TaggedItem
from vat.constants import STANDARD_VAT_RATE
from vat.models import Vat

# ── media ────────────────────────────────────────────────────────────
# The demo tenant's images come from ``devtools/demo_assets``, which is
# committed and built by ``manage.py build_demo_assets``. Until
# 2026-09-18 this was ten powerbank photographs mapped round-robin over
# the whole catalogue, so a USB-C cable's card showed a powerbank, and
# the files had to be copied onto the volume by hand. ``ensure_asset``
# writes them through ``default_storage``, which is tenant-scoped, so a
# seed in any environment produces its own media.


def seed_brands() -> dict[str, int]:
    """Create the brand registry and assign a brand to every product.

    ``Brand``'s only consumer is the catalog feeds' ``g:brand``, which
    falls back to the store name when a product has none — so with zero
    rows the brand path is never exercised.
    """
    report: dict[str, int] = {}
    brands: dict[str, Brand] = {}
    for name in BRANDS:
        brand, created = Brand.objects.get_or_create(name=name)
        brands[name] = brand
        bump(report, "created" if created else "unchanged")

    # Prod-cloned products carry no brand; give them the house brand so
    # the feed's non-fallback branch is covered for them too.
    house = brands["Groove"]
    for product in Product.objects.filter(brand__isnull=True):
        product.brand = house
        product.save(update_fields=["brand"])
        bump(report, "assigned_existing")
    return report


def seed_categories() -> dict[str, int]:
    """Create the demo category tree, in both languages.

    NEW roots, deliberately — the board's four, side by side: the
    prod-cloned roots stay flat rather than being reparented, because
    mutating cloned production rows to manufacture tree depth is not
    worth the cosmetic gain.

    An existing demo row is UPDATED rather than skipped. The names and
    the copy are what a re-run is for, and a seed that skipped what it
    found could never fix a translation.
    """
    report: dict[str, int] = {}
    by_slug: dict[str, ProductCategory] = {}
    # CATEGORIES is ordered parents-first so MPTT never sees an unsaved
    # parent.
    for row in CATEGORIES:
        category = ProductCategory.objects.filter(slug=row.slug).first()
        created = category is None
        if created:
            category = ProductCategory(slug=row.slug)

        category.active = True
        category.parent = by_slug.get(row.parent) if row.parent else None
        translate(
            category,
            "el",
            name=row.name_el,
            description=f"<p>{row.description_el}</p>",
        )
        translate(
            category,
            "en",
            name=row.name_en,
            description=f"<p>{row.description_en}</p>",
        )
        category.save()
        by_slug[row.slug] = category
        bump(report, "created" if created else "updated")

    # A ``demo-`` category the tree no longer lists goes, for the same
    # reason its products are retired: without this the previous tree's
    # categories stayed live beside the new one, so the storefront's
    # categories band offered "Chargers & Cables" next to the "Charging"
    # that replaced it, each with its own image, and the one-umbrella
    # tree's "Phone Accessories" root stayed above the four roots that
    # replaced it.
    #
    # DELETED when nothing points at it, DEACTIVATED when products do:
    # a retired product keeps its category, and a demo store that loses
    # its order history is a worse demo. Deepest first, so a parent is
    # childless by the time it is looked at; each row is re-read because
    # every delete shifts the MPTT bounds of the rest.
    stale_ids = list(
        ProductCategory.objects.filter(slug__startswith=f"{DEMO_MARKER}-")
        .exclude(slug__in=[row.slug for row in CATEGORIES])
        .order_by("-level", "-id")
        .values_list("id", flat=True)
    )
    for category_id in stale_ids:
        category = ProductCategory.objects.get(id=category_id)
        if category.products.exists() or category.get_children().exists():
            if category.active:
                ProductCategory.objects.filter(id=category_id).update(
                    active=False
                )
                bump(report, "retired")
        else:
            deleted, _ = category.delete()
            if deleted:
                bump(report, "removed")

    return report


def seed_category_images() -> dict[str, int]:
    """Give every demo category its own MAIN image, and a BANNER where
    the dataset names one.

    The categories band and the category cards render
    ``mainImagePath`` through ``ImgWithFallback``, so a category with
    no image shows the placeholder.
    """
    report: dict[str, int] = {}
    for row in CATEGORIES:
        category = ProductCategory.objects.filter(slug=row.slug).first()
        if category is None:
            continue
        wanted = {CategoryImageTypeEnum.MAIN: row.image}
        if row.banner:
            wanted[CategoryImageTypeEnum.BANNER] = row.banner
        for image_type, key in wanted.items():
            name = ensure_asset(key)
            image, created = ProductCategoryImage.objects.get_or_create(
                category=category,
                image_type=image_type,
                defaults={"image": name, "active": True},
            )
            if created:
                bump(report, "created")
            elif image.image != name:
                image.image = name
                image.active = True
                image.save(update_fields=["image", "active", "updated_at"])
                bump(report, "updated")
            else:
                bump(report, "unchanged")
    return report


def _attribute_value(
    attribute_name_el: str,
    attribute_name_en: str,
    value_el: str,
    value_en: str,
    cache: dict[tuple[str, str], Any] | None = None,
):
    """The AttributeValue for one (attribute, value) pair, both languages.

    Matched on the GREEK label, which is the store's authoring
    language. Parler has no unique constraint across translations, so
    looking a row up in "whatever language happens to be active" would
    create a second Colour attribute the first time the seed ran with
    English active.
    """
    key = (attribute_name_el, value_el)
    if cache is not None and key in cache:
        return cache[key]

    attribute = None
    for candidate in Attribute.objects.all():
        name = candidate.safe_translation_getter("name", language_code="el")
        if name == attribute_name_el:
            attribute = candidate
            break
    if attribute is None:
        attribute = Attribute(
            active=True,
            # Colour, Length, Capacity and Power are what a shopper
            # chooses BETWEEN; every other axis describes one product.
            is_variant=attribute_name_el
            in ("Χρώμα", "Μήκος", "Χωρητικότητα", "Ισχύς"),
        )
        translate(attribute, "el", name=attribute_name_el)
        attribute.save()
    _ensure_english(attribute, name=attribute_name_en)

    for candidate in attribute.values.all():
        current = candidate.safe_translation_getter("value", language_code="el")
        if current == value_el:
            _ensure_english(candidate, value=value_en)
            if cache is not None:
                cache[key] = candidate
            return candidate

    value = AttributeValue(attribute=attribute, active=True)
    translate(value, "el", value=value_el)
    value.save()
    _ensure_english(value, value=value_en)
    if cache is not None:
        cache[key] = value
    return value


def _ensure_english(instance, **fields) -> bool:
    """Write the English translation when it is absent or empty.

    English used to be written only on the path that CREATED the row,
    so an attribute or value that already existed — from a run before
    these English labels were in the dataset — kept only Greek forever.
    The PDP's variant selector on `/en` offered "Χρώμα: Μαύρο / Λευκό /
    Μέντα" to an English reader; measured on demo-staging 2026-09-21.

    Absent-or-empty rather than unconditional: a merchant who has
    written their own English keeps it, and a re-run is a no-op.
    """
    existing = instance.translations.filter(language_code="en").first()
    if existing is not None and all(
        (getattr(existing, name, "") or "").strip() for name in fields
    ):
        return False
    translate(instance, "en", **fields)
    instance.save()
    # Back to the authoring language: the caller goes on reading Greek
    # off this instance, and parler keeps the active language on the
    # object rather than per call.
    instance.set_current_language(settings.PARLER_DEFAULT_LANGUAGE_CODE)
    return True


def _stamp_arrival(product, slug: str, today) -> bool:
    """Date the product's arrival and give it the views that age earns.

    A queryset ``update()``: ``created_at`` is ``auto_now_add`` and the
    model's history signal would otherwise record a save. The day is
    anchored to local midnight, so a second run on the same day writes
    the same values and reports nothing.
    """
    created_at = today - timedelta(days=arrival_days_ago(slug))
    created_at += timedelta(hours=arrival_hour(slug))
    changed = (
        Product.objects.filter(pk=product.pk)
        .exclude(created_at=created_at, view_count=view_count(slug))
        .update(created_at=created_at, view_count=view_count(slug))
    )
    return bool(changed)


def seed_products() -> dict[str, int]:
    """Create the demo catalogue: rows, copy, photographs, attributes.

    Slugs and SKUs are explicit rather than generated, so a re-run
    matches the existing rows instead of appending a second copy with a
    numeric suffix.
    """
    report: dict[str, int] = {}
    # ``Vat.value`` is unique and the store's migrations seed the standard
    # row; a store without it fails here rather than seeding unrated products.
    vat = Vat.objects.get(value=STANDARD_VAT_RATE)

    categories = {c.slug: c for c in ProductCategory.objects.all()}
    brands = {b.name: b for b in Brand.objects.all()}
    prefix = f"{DEMO_MARKER}-"

    groups: dict[str, ProductVariantGroup] = {}
    value_cache: dict[tuple[str, str], Any] = {}
    today = timezone.localtime().replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    def group_for(key: str) -> ProductVariantGroup:
        # Found by its public Greek name, so a re-seed reuses the group
        # instead of minting a new one per run; both languages are
        # rewritten every time so an edited name lands in place.
        if key not in groups:
            name_el, name_en = VARIANT_GROUP_NAMES[key]
            group = ProductVariantGroup.objects.filter(
                translations__language_code="el", translations__name=name_el
            ).first()
            if group is None:
                group = ProductVariantGroup(active=True)
            translate(group, "el", name=name_el)
            group.save()
            translate(group, "en", name=name_en)
            group.save()
            groups[key] = group
        return groups[key]

    # Written once per seed rather than once per product: several rows
    # share a photograph on purpose — a 1m and a 2m black cable ARE the
    # same object — and copying it four times would be four writes of
    # one file.
    ensure_assets(key for row in PRODUCTS for key in row.images)

    for index, row in enumerate(PRODUCTS):
        product = Product.objects.filter(slug=row.slug).first()
        created = product is None
        if created:
            product = Product(slug=row.slug)

        product.sku = f"{DEMO_MARKER.upper()}-{row.slug[len(prefix) :]}"[:100]
        product.category = categories.get(row.category)
        product.brand = brands.get(row.brand)
        product.price = Decimal(row.price)
        product.discount_percent = Decimal(row.discount)
        product.stock = row.stock
        product.active = True
        # The dataset is code: a demo product staff deleted comes back with
        # the rest, or the offers that target it stop the seed.
        product.is_deleted = False
        product.deleted_at = None
        product.vat = vat
        # A `Weight`, not a dict: the field is a MeasurementField and
        # hands the raw value to a FloatField. Never zero, either — a
        # zero weight is FALSY on the storefront and 422s the whole
        # checkout payload rather than the one field.
        product.weight = Weight(g=row.weight_g)
        # Exercises the price-drop alert opt-in on a subset rather than
        # everywhere, so both branches have rows.
        product.price_drop_alerts_enabled = index % 4 == 0
        # Cleared, not left alone, when a row has no group: a product taken
        # out of one would otherwise keep offering a selector of itself.
        product.variant_group = (
            group_for(row.variant_group) if row.variant_group else None
        )

        translate(
            product,
            "el",
            name=row.name_el,
            description=PRODUCT_BLURB.format(blurb=row.blurb_el),
        )
        translate(
            product,
            "en",
            name=row.name_en,
            description=PRODUCT_BLURB_EN.format(blurb=row.blurb_en),
        )
        product.save()

        # The photographs this product actually is. The first is main.
        wanted = [storage_name(key) for key in row.images]
        current = [image.image.name for image in product.images.order_by("id")]
        if current != wanted:
            product.images.all().delete()
            for position, name in enumerate(wanted):
                ProductImage.objects.create(
                    product=product, image=name, is_main=position == 0
                )

        wanted_values = []
        for attribute_el, (value_el, value_en) in specs_for(row).items():
            attribute_en = ATTRIBUTE_NAMES_EN.get(attribute_el, attribute_el)
            value = _attribute_value(
                attribute_el, attribute_en, value_el, value_en, value_cache
            )
            wanted_values.append(value)
            ProductAttribute.objects.get_or_create(
                product=product, attribute_value=value
            )
        # A spec this product no longer carries goes, or a corrected
        # value (a 20 W charger fixed to 30 W) would show both.
        product.product_attributes.exclude(
            attribute_value__in=wanted_values
        ).delete()

        bump(report, "created" if created else "updated")
        if _stamp_arrival(product, row.slug, today):
            bump(report, "arrivals_dated")

    # A ``demo-`` product the catalogue no longer lists is DEACTIVATED,
    # not deleted: order lines and reviews point at it, and a demo store
    # that loses its order history is a worse demo. Deactivating takes
    # it off the storefront, which is the whole ask — the previous
    # catalogue's rows stayed live beside the new one, still carrying
    # the powerbank photograph that started all this.
    stale = Product.objects.filter(
        slug__startswith=prefix, active=True
    ).exclude(slug__in=[row.slug for row in PRODUCTS])
    retired = stale.update(active=False, variant_group=None)
    if retired:
        bump(report, "retired", retired)

    # Groups nothing points at any more: the ones earlier runs minted per
    # seed before `group_for` reused them, and any a catalogue change
    # emptied.
    _, deleted = ProductVariantGroup.objects.filter(
        variants__isnull=True
    ).delete()
    emptied = deleted.get(ProductVariantGroup._meta.label, 0)
    if emptied:
        bump(report, "variant_groups_removed", emptied)

    return report


def seed_tags() -> dict[str, int]:
    """Create the tag vocabulary and attach it to products.

    Only products: ``TaggedItem`` serves its object as a product
    (``CONTENT_OBJECT_SERIALIZERS``), and a blog post has tags of its own
    (``BlogPost.tags``).

    ``ContentType`` is looked up by ``app_label``/``model`` rather than
    through ``get_for_model``: contenttypes is in BOTH SHARED_APPS and
    TENANT_APPS, so each schema has its own table, and the manager's
    process-wide cache can hand back another schema's row id.
    """
    report: dict[str, int] = {}
    tags: dict[str, Tag] = {}
    for label in TAGS:
        tag = Tag.objects.filter(translations__label=label).first()
        if tag is None:
            tag = Tag(active=True)
            translate(tag, label=label)
            tag.save()
            bump(report, "tags_created")
        else:
            bump(report, "tags_unchanged")
        tags[label] = tag

    product_ct = ContentType.objects.get(app_label="product", model="product")
    for label, fragments in TAG_PRODUCT_RULES.items():
        tag = tags[label]
        for fragment in fragments:
            product_ids = Product.objects.filter(
                slug__startswith=fragment
            ).values_list("id", flat=True)
            for product_id in product_ids:
                _, created = TaggedItem.objects.get_or_create(
                    tag=tag, content_type=product_ct, object_id=product_id
                )
                bump(report, "product_links" if created else "links_unchanged")
    return report


def seed_reviews() -> dict[str, int]:
    """The demo store's reviews — see ``src/devtools/demo_reviews.py``.

    Dozens of dedicated reviewer accounts with COMPLETED orders for what
    they review, so the reviews count as verified purchases.
    """
    return _seed_reviews()


def seed_feedback() -> dict[str, int]:
    """Create feedback submissions across every category and rating.

    ``FEEDBACK_ENABLED`` is on but the table is empty, so the admin
    review surface and the rating aggregate have nothing to show.
    """
    report: dict[str, int] = {}
    for name, email, category, rating, message in FEEDBACK:
        _, created = Feedback.objects.get_or_create(
            message=message,
            defaults={
                "name": name,
                "email": email,
                "category": category,
                "rating": rating,
            },
        )
        bump(report, "created" if created else "unchanged")
    return report


def seed_b2b() -> dict[str, int]:
    """Populate the wholesale programme.

    Adds the second customer group (so group-level fallback pricing and
    item-level override are both reachable), price-list rows over most
    of the demo catalogue, and the two profile statuses the tenant was
    missing — REJECTED and SUSPENDED — so the approval workflow has
    every state represented.
    """
    report: dict[str, int] = {}
    for name, discount, min_order in CUSTOMER_GROUPS:
        _, created = CustomerGroup.objects.get_or_create(
            name=name,
            defaults={
                "discount_percent": Decimal(discount),
                "min_order_value": Decimal(min_order),
                "is_active": True,
            },
        )
        bump(report, "groups_created" if created else "groups_unchanged")

    groups = {g.name: g for g in CustomerGroup.objects.all()}
    user_model = get_user_model()
    for email, company, vat_id, status, group_name in BUSINESS_PROFILES:
        user, _ = user_model.objects.get_or_create(
            email=email, defaults={"is_active": True}
        )
        _, created = BusinessProfile.objects.get_or_create(
            user=user,
            defaults={
                "company_name": company,
                "vat_id": vat_id,
                "status": status,
                "customer_group": (
                    groups.get(group_name) if group_name else None
                ),
                "tax_office": "ΔΟΥ Θεσσαλονίκης",
                "activity": "Λιανικό εμπόριο",
                "billing_street": "Τσιμισκή",
                "billing_street_number": "100",
                "billing_city": "Θεσσαλονίκη",
                "billing_zipcode": "54622",
            },
        )
        bump(report, "profiles_created" if created else "profiles_unchanged")

    # Price-list rows go on EVERY group: a wholesale cart resolves the
    # buyer's group first, so rows on one group only would leave the
    # other falling through to its flat discount for every line.
    products = {p.slug: p for p in Product.objects.all()}
    for group in groups.values():
        for slug, net_price in PRICE_LIST_NET.items():
            product = products.get(slug)
            if product is None:
                continue
            _, created = PriceListItem.objects.get_or_create(
                group=group,
                product=product,
                defaults={"net_price": Decimal(net_price)},
            )
            bump(report, "items_created" if created else "items_unchanged")
    return report


def seed_blog() -> dict[str, int]:
    """The demo blog — see ``src/devtools/demo_blog.py`` for the dataset.

    ``translate`` and ``ensure_asset`` are handed over rather than
    imported there, so that module stays a dataset plus one function
    and this one keeps owning how a translation is written and how an
    asset reaches tenant storage.
    """
    return _seed_blog(translate, ensure_asset)


def seed_price_history() -> dict[str, int]:
    """Back-date the marked-down products' prices — see ``demo_price_history``."""
    return _seed_price_history()


def seed_promotions() -> dict[str, int]:
    """The demo store's offers — see ``src/devtools/demo_promotions.py``.

    ``translate`` is handed over rather than imported there for the
    same reason as the blog: that module stays a dataset plus one
    function, and this one keeps owning how a translation is written.

    The demo flag decides whether offers this dataset does not own are
    retired: on a showcase store the seed is the whole list, anywhere
    else an operator's own promotions are none of its business.
    """
    return _seed_promotions(translate, common.current_tenant_is_demo())
