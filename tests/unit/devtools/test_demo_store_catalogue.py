"""Contract tests for the demo store's catalogue and the steps that seed it.

``devtools.demo_catalogue`` and ``devtools.demo_store.content`` hold the
rows; ``devtools.demo_store.catalogue`` writes them. A review pointing
at a slug that was renamed, or a wholesale net price above retail, fails
silently at runtime, so these tests hold the dataset's integrity and
check what a second seed run does not repeat: it removes or retires no
category (``TestCategoryTree``), reuses the variant groups, adds no
product attribute, dates no arrival and retires no product
(``TestRicherCatalogueSeed``), and stacks no second price spell.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from django.test import TestCase
from django.utils import timezone

from contact.models import FeedbackCategory
from devtools.demo_catalogue import (
    CATEGORIES,
    CATEGORY_SPECS,
    NEW_ARRIVAL_DAYS,
    PRODUCTS,
    SPEC_OVERRIDES,
    VARIANT_GROUP_NAMES,
    arrival_days_ago,
    specs_for,
    view_count,
)
from devtools.demo_media import LOCK_PATH
from devtools.demo_store import catalogue
from devtools.demo_store import content as store_content
from devtools.management.commands import seed_demo_store
from product.enum.category import CategoryImageTypeEnum
from product.factories import ProductFactory
from product.models import (
    Product,
    ProductAttribute,
    ProductCategory,
    ProductVariantGroup,
)
from product.models.price_spell import ProductPriceSpell
from product.pricing.constants import (
    PROGRESSIVE_REDUCTION_WINDOW,
    REFERENCE_WINDOW,
)
from product.pricing.evaluation import announced_discount_percent
from vat.constants import STANDARD_VAT_RATE
from vat.factories import VatFactory
from vat.models import Vat


class TestCatalogueIntegrity(TestCase):
    def test_product_slugs_are_unique(self):
        slugs = [row.slug for row in PRODUCTS]
        assert len(slugs) == len(set(slugs))

    def test_every_product_references_a_seeded_category(self):
        categories = {row.slug for row in CATEGORIES}
        for row in PRODUCTS:
            assert row.category in categories, row.slug

    def test_every_product_references_a_seeded_brand(self):
        for row in PRODUCTS:
            assert row.brand in store_content.BRANDS, row.slug

    def test_category_parents_resolve_and_come_first(self):
        """MPTT needs the parent saved before the child, and
        ``seed_categories`` relies on the declared order for that.
        """
        seen: set[str] = set()
        for row in CATEGORIES:
            if row.parent is not None:
                assert row.parent in seen, f"{row.slug} precedes its parent"
            seen.add(row.slug)

    def test_the_roots_are_the_boards_four(self):
        """No umbrella: the storefront's mega menu draws one column per
        root, so a single "Phone accessories" root drew one column.
        """
        roots = [row.name_en for row in CATEGORIES if row.parent is None]
        assert roots == ["Charging", "Audio", "Protection", "Mounts & Stands"]

    def test_the_tree_still_has_children_under_a_root(self):
        """A flat list never exercises the descendant-aware category
        filters or the mega menu's second level.
        """
        assert any(row.parent is not None for row in CATEGORIES)

    def test_covers_the_stock_and_discount_edge_cases(self):
        """These are the whole point of the catalogue: before this
        dataset staging had no discounted product (so no
        strike-through pricing and no ``g:sale_price`` in any feed),
        nothing out of stock (no back-in-stock path) and nothing below
        the low-stock threshold.
        """
        discounts = [float(row.discount) for row in PRODUCTS]
        stocks = [row.stock for row in PRODUCTS]
        assert any(value > 0 for value in discounts)
        assert any(value == 0 for value in stocks)
        assert any(0 < value < 10 for value in stocks)

    def test_prices_are_positive(self):
        """``Product.clean`` rejects a discount on a zero price."""
        for row in PRODUCTS:
            assert float(row.price) > 0, row.slug

    def test_no_product_weighs_nothing(self):
        """A zero weight is FALSY on the storefront.

        It does not blank one field: the whole checkout payload fails
        validation, so a single weightless product makes the store
        unbuyable. See ``feedback_zero_measure_falsy_nulls_contract``.
        """
        for row in PRODUCTS:
            assert row.weight_g > 0, row.slug

    def test_every_product_shows_the_thing_it_is(self):
        """Every image key resolves to a committed photograph.

        The catalogue used to map ten powerbank pictures round-robin
        over everything, so a USB-C cable's card showed a powerbank.
        The keys point into ``devtools/demo_assets``; a typo here is a
        broken image on a product page.
        """

        assert LOCK_PATH.exists(), "run `manage.py build_demo_assets`"
        known = set(json.loads(LOCK_PATH.read_text(encoding="utf-8")))

        for row in PRODUCTS:
            assert row.images, row.slug
            for key in row.images:
                assert key in known, f"{row.slug}: unknown asset {key!r}"

        for row in CATEGORIES:
            assert row.image in known, (
                f"{row.slug}: unknown asset {row.image!r}"
            )

    def test_every_row_is_written_in_both_languages(self):
        """The store serves Greek AND English.

        A half-translated catalogue is the thing a prospect actually
        notices: one English page with Greek product names down it.
        """
        for row in PRODUCTS:
            assert row.name_el.strip(), row.slug
            assert row.name_en.strip(), row.slug
            assert row.blurb_el.strip(), row.slug
            assert row.blurb_en.strip(), row.slug
            assert row.name_el != row.name_en, row.slug

        for row in CATEGORIES:
            assert row.name_el.strip(), row.slug
            assert row.name_en.strip(), row.slug
            assert row.description_el.strip(), row.slug
            assert row.description_en.strip(), row.slug

    def test_variant_groups_have_more_than_one_member(self):
        """A group of one renders a variant selector with one choice."""
        counts: dict[str, int] = {}
        for row in PRODUCTS:
            if row.variant_group:
                counts[row.variant_group] = counts.get(row.variant_group, 0) + 1
        assert counts, "no variant groups at all"
        for key, count in counts.items():
            assert count > 1, f"{key} has a single member"

    def test_every_attribute_axis_has_an_english_name(self):
        """``ATTRIBUTE_NAMES_EN`` is what the /en specs panel reads."""
        for row in PRODUCTS:
            for axis in specs_for(row):
                assert axis in store_content.ATTRIBUTE_NAMES_EN, axis

    def test_every_product_carries_five_or_six_specs(self):
        """The specs panel is the same height down a category listing."""
        for row in PRODUCTS:
            specs = specs_for(row)
            assert 5 <= len(specs) <= 6, f"{row.slug}: {len(specs)}"
            for axis, (value_el, value_en) in specs.items():
                assert value_el.strip() and value_en.strip(), (row.slug, axis)

    def test_a_spec_override_names_a_real_product_and_axis(self):
        slugs = {row.slug: row for row in PRODUCTS}
        for slug, overrides in SPEC_OVERRIDES.items():
            assert slug in slugs, slug
            for axis in overrides:
                assert axis in specs_for(slugs[slug]), (slug, axis)

    def test_every_category_has_a_spec_bank(self):
        """``specs_for`` indexes the bank by the category a product sits
        in, so a product in a category with no entry would KeyError."""
        for row in PRODUCTS:
            assert row.category in CATEGORY_SPECS, row.slug


class TestRicherCatalogue(TestCase):
    """The M3 additions: variants, subcategories, arrivals, views."""

    def test_audio_and_mounts_have_subcategories_with_banners(self):
        for root in ("demo-audio", "demo-mounts-stands"):
            children = [row for row in CATEGORIES if row.parent == root]
            assert len(children) >= 2, root
            for child in children:
                assert child.banner, f"{child.slug} has no banner"

    def test_banners_are_committed_assets(self):

        known = set(json.loads(LOCK_PATH.read_text(encoding="utf-8")))
        for row in CATEGORIES:
            if row.banner:
                assert row.banner in known, row.slug

    def test_a_root_with_children_holds_no_product_itself(self):
        """The mega menu opens a root onto its children; a product left
        on the root would be reachable from nowhere else."""
        parents = {row.parent for row in CATEGORIES if row.parent}
        for row in PRODUCTS:
            if row.category in parents:
                assert row.category not in {
                    "demo-audio",
                    "demo-mounts-stands",
                }, row.slug

    def test_the_power_bank_family_is_colour_by_capacity(self):
        members = [
            row for row in PRODUCTS if row.variant_group == "powerbank-voltra"
        ]
        pairs = [
            (row.attributes["Χωρητικότητα"][1], row.attributes["Χρώμα"][1])
            for row in members
        ]
        assert len(pairs) == len(set(pairs)), "two variants are identical"
        capacities = {capacity for capacity, _colour in pairs}
        assert capacities == {
            "10,000 mAh",
            "20,000 mAh",
            "26,800 mAh",
        }
        for capacity in capacities:
            colours = {c for cap, c in pairs if cap == capacity}
            assert {"White", "Black", "Silver"} <= colours, capacity

    def test_the_family_shares_its_photographs(self):
        """No new photograph: a colour variant shows the family's."""
        for row in PRODUCTS:
            if row.variant_group == "powerbank-voltra":
                assert row.images[0].startswith("powerbank-"), row.slug

    def test_the_gan_group_spans_45_65_and_100_watts(self):
        watts = {
            row.attributes["Ισχύς"][1]
            for row in PRODUCTS
            if row.variant_group == "charger-gan"
        }
        assert watts == {"45 W", "65 W", "100 W"}

    def test_new_arrivals_are_staggered_and_reviewable(self):
        days = sorted(NEW_ARRIVAL_DAYS.values())
        assert len(set(days)) == len(days), "two arrivals share a day"
        assert days[0] >= 12, "a buyer needs a week to complete an order"
        assert days[-1] <= 45
        slugs = {row.slug for row in PRODUCTS}
        assert set(NEW_ARRIVAL_DAYS) <= slugs

    def test_every_other_product_is_older_than_the_newest(self):
        for row in PRODUCTS:
            assert 12 <= arrival_days_ago(row.slug) <= 420, row.slug

    def test_arrival_and_views_are_deterministic_and_age_driven(self):
        for row in PRODUCTS:
            assert view_count(row.slug) == view_count(row.slug)
            assert view_count(row.slug) > 0
        newest = min(PRODUCTS, key=lambda r: arrival_days_ago(r.slug))
        oldest = max(PRODUCTS, key=lambda r: arrival_days_ago(r.slug))
        assert view_count(newest.slug) < view_count(oldest.slug)

    def test_product_count_covers_the_new_members(self):
        slugs = {row.slug for row in PRODUCTS}
        for slug in (
            "demo-charger-gan-100w",
            "demo-powerbank-26k-black",
            "demo-powerbank-20k-white",
        ):
            assert slug in slugs


class TestRicherCatalogueSeed:
    """The seeder writes the new rows; a second run adds no attribute,
    dates no arrival and retires no product."""

    @pytest.fixture
    def seeded(self, demo_tenant, monkeypatch):
        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "ensure_asset", lambda key: f"uploads/{key}.avif"
        )
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        catalogue.seed_categories()
        return catalogue.seed_products()

    def test_every_product_has_five_or_six_attributes(self, seeded):

        assert Product.objects.filter(slug__startswith="demo-").count() == len(
            PRODUCTS
        )
        for product in Product.objects.filter(slug__startswith="demo-"):
            count = product.product_attributes.count()
            assert 5 <= count <= 6, f"{product.slug}: {count}"

    def test_every_product_carries_the_standard_vat_rate(self, seeded):

        rates = set(
            Product.objects.filter(slug__startswith="demo-").values_list(
                "vat__value", flat=True
            )
        )
        assert rates == {STANDARD_VAT_RATE}

    def test_a_deleted_demo_product_comes_back_with_the_next_seed(
        self, seeded, monkeypatch
    ):
        """The dataset is code: a product staff deleted (a soft delete) is
        restored by the next run, or the offers that target it stop the
        seed at the promotions step."""

        slug = PRODUCTS[0].slug
        Product.objects.filter(slug=slug).delete()

        catalogue.seed_products()

        product = Product.objects.get(slug=slug)
        assert product.is_deleted is False
        assert product.deleted_at is None

    def test_a_store_without_the_standard_row_is_not_seeded(
        self, demo_tenant, monkeypatch
    ):

        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        Product.objects.filter(slug__startswith="demo-").hard_delete()
        Vat.objects.filter(value=24).delete()

        with pytest.raises(Vat.DoesNotExist):
            catalogue.seed_products()

        assert not Product.objects.filter(slug__startswith="demo-").exists()

    def test_the_power_bank_family_is_one_variant_group(self, seeded):

        slugs = [
            row.slug
            for row in PRODUCTS
            if row.variant_group == "powerbank-voltra"
        ]
        groups = set(
            Product.objects.filter(slug__in=slugs).values_list(
                "variant_group_id", flat=True
            )
        )
        assert len(groups) == 1 and None not in groups
        assert len(slugs) >= 9

    def test_products_arrive_on_staggered_dates_with_views(self, seeded):

        created = list(
            Product.objects.filter(slug__startswith="demo-").values_list(
                "created_at", flat=True
            )
        )
        assert len({value.date() for value in created}) > 30
        newest = Product.objects.get(slug="demo-powerbank-26k-black")
        assert newest.view_count == view_count(newest.slug)
        assert newest.created_at < timezone.now()

    def test_a_second_run_adds_no_attribute_dates_no_arrival_retires_none(
        self, demo_tenant, seeded
    ):

        before = ProductAttribute.objects.count()
        report = catalogue.seed_products()

        assert "arrivals_dated" not in report
        assert "retired" not in report
        assert ProductAttribute.objects.count() == before

    def test_a_changed_spec_replaces_the_old_value(self, demo_tenant, seeded):

        product = Product.objects.get(slug="demo-charger-gan-100w")
        stale = catalogue._attribute_value("Θύρες", "Ports", "9", "9")
        product.product_attributes.create(attribute_value=stale)
        assert product.product_attributes.count() == 7

        catalogue.seed_products()

        assert product.product_attributes.count() == 6

    def test_the_subcategories_get_a_main_image_and_a_banner(self, seeded):

        catalogue.seed_category_images()
        for slug in ("demo-earbuds", "demo-speakers", "demo-car-mounts"):
            category = ProductCategory.objects.get(slug=slug)
            kinds = set(category.images.values_list("image_type", flat=True))
            assert kinds == {
                CategoryImageTypeEnum.MAIN,
                CategoryImageTypeEnum.BANNER,
            }, slug
        again = catalogue.seed_category_images()
        assert set(again) <= {"unchanged"}


class TestCategoryTree:
    """The board's four roots replace the one umbrella, on a re-seed too."""

    @staticmethod
    def _roots():

        return set(
            ProductCategory.objects.filter(
                slug__startswith="demo-", parent__isnull=True, active=True
            ).values_list("slug", flat=True)
        )

    def _seed_the_old_umbrella_tree(self):
        """What a demo tenant seeded before this change looks like."""

        catalogue.seed_categories()
        umbrella = ProductCategory(slug="demo-accessories", active=True)
        umbrella.save()
        for slug in ("demo-charging", "demo-protection", "demo-audio"):
            child = ProductCategory.objects.get(slug=slug)
            child.parent = umbrella
            child.save()
        return umbrella

    def test_a_fresh_seed_makes_four_roots(self, demo_tenant):
        catalogue.seed_categories()

        assert self._roots() == {
            "demo-charging",
            "demo-audio",
            "demo-protection",
            "demo-mounts-stands",
        }

    def test_a_rerun_lifts_the_children_and_removes_the_umbrella(
        self, demo_tenant
    ):

        self._seed_the_old_umbrella_tree()
        assert "demo-accessories" in self._roots()

        report = catalogue.seed_categories()

        assert report["removed"] == 1
        assert not ProductCategory.objects.filter(
            slug="demo-accessories"
        ).exists()
        assert self._roots() == {
            "demo-charging",
            "demo-audio",
            "demo-protection",
            "demo-mounts-stands",
        }
        assert (
            ProductCategory.objects.get(slug="demo-usb-c-cables")
            .get_ancestors()
            .count()
            == 1
        )

    def test_an_umbrella_that_still_holds_a_product_is_retired_not_deleted(
        self, demo_tenant
    ):

        umbrella = self._seed_the_old_umbrella_tree()
        ProductFactory(category=umbrella, num_images=0, num_reviews=0)

        report = catalogue.seed_categories()

        assert report["retired"] == 1
        assert not ProductCategory.objects.get(slug="demo-accessories").active

    def test_a_second_rerun_changes_nothing_structural(self, demo_tenant):
        self._seed_the_old_umbrella_tree()
        catalogue.seed_categories()

        report = catalogue.seed_categories()

        assert "removed" not in report
        assert "retired" not in report


class TestProductVariantGroups:
    """A re-seed keeps one group per key and nothing a product has left."""

    @pytest.fixture
    def seed(self, demo_tenant, monkeypatch):
        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        return catalogue.seed_products

    @staticmethod
    def _group(key):

        group = ProductVariantGroup(active=True)
        group.set_current_language("el")
        group.name = key
        group.save()
        return group

    @staticmethod
    def _catalogue_groups():
        return {row.variant_group for row in PRODUCTS} - {None}

    def test_a_reseed_reuses_the_groups(self, seed):

        seed()
        first = set(ProductVariantGroup.objects.values_list("pk", flat=True))
        seed()

        assert (
            set(ProductVariantGroup.objects.values_list("pk", flat=True))
            == first
        )
        assert len(first) == len(self._catalogue_groups())

    def test_groups_carry_the_public_names_in_both_languages(self, seed):

        seed()

        assert self._catalogue_groups() == set(VARIANT_GROUP_NAMES)
        for name_el, name_en in VARIANT_GROUP_NAMES.values():
            group = ProductVariantGroup.objects.get(
                translations__language_code="el", translations__name=name_el
            )
            assert group.get_translation("el").name == name_el
            assert group.get_translation("en").name == name_en

    def test_groups_earlier_runs_left_empty_are_removed(self, seed):

        orphan = self._group("usbc-black")

        report = seed()

        assert not ProductVariantGroup.objects.filter(pk=orphan.pk).exists()
        assert report["variant_groups_removed"] == 1

    def test_a_product_that_left_its_group_no_longer_offers_it(self, seed):
        """The 20W white charger's only sibling left the catalogue."""

        old = self._group("charger-20w")
        for slug in ("demo-charger-20w-white", "demo-charger-20w-mint"):
            Product.objects.create(
                slug=slug,
                price=1,
                active=True,
                variant_group=old,
                vat=VatFactory(value=0),
            )

        seed()

        white = Product.objects.get(slug="demo-charger-20w-white")
        mint = Product.objects.get(slug="demo-charger-20w-mint")
        assert white.variant_group is None
        assert mint.active is False
        assert mint.variant_group is None
        assert not ProductVariantGroup.objects.filter(pk=old.pk).exists()


class TestFeedback(TestCase):
    def test_categories_are_valid_and_fully_covered(self):
        valid = {choice[0] for choice in FeedbackCategory.choices}
        used = {row[2] for row in store_content.FEEDBACK}
        assert used <= valid
        assert used == valid, valid - used

    def test_ratings_are_within_validator_bounds(self):
        """``Feedback.rating`` is 1..5 — a different scale from
        ``ProductReview.rate``.
        """
        for row in store_content.FEEDBACK:
            assert 1 <= row[3] <= 5, row


class TestB2B(TestCase):
    def test_price_list_products_exist(self):
        slugs = {row.slug for row in PRODUCTS}
        for slug in store_content.PRICE_LIST_NET:
            assert slug in slugs, slug

    def test_wholesale_net_undercuts_retail(self):
        """A price-list row at or above retail makes the wholesale
        binding invisible in the cart, which is the one thing the B2B
        pricing path needs to demonstrate.
        """
        retail = {row.slug: float(row.price) for row in PRODUCTS}
        for slug, net in store_content.PRICE_LIST_NET.items():
            assert float(net) < retail[slug], slug

    def test_profiles_cover_the_missing_statuses(self):
        statuses = {row[3] for row in store_content.BUSINESS_PROFILES}
        assert {"REJECTED", "SUSPENDED"} <= statuses

    def test_profile_groups_resolve(self):
        groups = {row[0] for row in store_content.CUSTOMER_GROUPS}
        for row in store_content.BUSINESS_PROFILES:
            assert row[4] is None or row[4] in groups, row


class TestPriceHistory:
    """The seeded markdowns are announced by the platform's own rule."""

    @pytest.fixture
    def seeded(self, demo_tenant, monkeypatch):
        monkeypatch.setattr(catalogue, "ensure_assets", lambda keys: {})
        monkeypatch.setattr(
            catalogue, "ensure_asset", lambda key: f"uploads/{key}.avif"
        )
        monkeypatch.setattr(
            catalogue, "storage_name", lambda key: f"uploads/{key}.avif"
        )
        catalogue.seed_categories()
        catalogue.seed_products()
        return catalogue.seed_price_history()

    @staticmethod
    def _marked_down():

        slugs = [r.slug for r in PRODUCTS if Decimal(r.discount) > 0]
        return Product.objects.filter(slug__in=slugs)

    def test_marked_down_products_announce_their_markdown(self, seeded):

        assert seeded["rebuilt"] == self._marked_down().count() > 0
        for product in self._marked_down():
            full = Product(
                price=product.price,
                vat=product.vat,
                discount_percent=Decimal(0),
            ).final_price.amount
            assert product.prior_price == full, product.slug
            assert product.effective_price == product.final_price.amount
            announced = announced_discount_percent(
                product.prior_price, product.effective_price
            )
            assert announced == int(product.discount_percent), product.slug

    def test_history_is_lawful_and_inside_the_windows(self, seeded):

        for product in self._marked_down():
            full, current = product.price_spells.order_by("valid_from")
            started = product.reduction_started_at
            assert current.valid_from == started
            assert started - full.valid_from >= REFERENCE_WINDOW
            assert timezone.now() - started < PROGRESSIVE_REDUCTION_WINDOW

    def test_a_second_run_stacks_nothing(self, seeded):

        before = list(
            ProductPriceSpell.objects.order_by("id").values_list(
                "id", "valid_from"
            )
        )
        report = catalogue.seed_price_history()
        catalogue.seed_products()

        assert report == {"unchanged": seeded["rebuilt"]}
        assert before == list(
            ProductPriceSpell.objects.order_by("id").values_list(
                "id", "valid_from"
            )
        )
        for product in self._marked_down():
            assert product.price_spells.count() == 2
            assert product.prior_price is not None

    def test_an_unmarked_product_announces_nothing(self, seeded):

        slugs = [r.slug for r in PRODUCTS if Decimal(r.discount) == 0]
        assert slugs
        for product in Product.objects.filter(slug__in=slugs):
            assert product.prior_price is None, product.slug
            assert product.price_spells.count() == 1

    def test_the_step_is_registered_after_products_and_promotions(self):
        names = seed_demo_store.STEP_NAMES
        assert names.index("price-history") > names.index("promotions")
        assert names.index("price-history") > names.index("products")
