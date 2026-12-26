"""The demo store's pages: ``devtools/demo_pages`` and ``seed_pages``.

The pages are builder documents exported from production's demo store, with
what differs per store (a product's id, an image's id in the media library)
left as a placeholder the seeder resolves. The dataset is checked against the pinned
snapshot of the storefront's real catalogue for the demo store's design, so
a block change that breaks a demo page fails here rather than on a rebuilt
demo store; the seed itself is validated again, references included, by
``seed_with_content``.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from django.test import TestCase

from builder import seeding
from builder.models import BuilderDocument, MediaAsset, kind_of_key
from builder.stored import Kept
from builder.validation import validate_document
from devtools import demo_media
from devtools.demo_catalogue import PRODUCTS
from devtools.demo_store import content as store_content
from devtools.demo_store import pages
from product.factories.product import ProductFactory
from tests.utils.real_catalogues import catalogue

#: The demo store is any store marked ``is_demo``: its schema names no
#: design, so it is served the default design's catalogue.
CATALOGUE = catalogue("default")
LOCK = json.loads(
    (
        Path(demo_media.__file__).resolve().parent
        / "demo_assets"
        / "manifest.lock.json"
    ).read_text(encoding="utf-8")
)
SEEDS = seeding.load_seeds(pages.DEMO_PAGES)
#: Stand-in library ids, one per photograph the pages show.
IMAGE_IDS = {
    key: 900 + index
    for index, key in enumerate(sorted(store_content.PAGE_IMAGE_ALT))
}


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    return []


def _values_of(name: str, value) -> list:
    """Every value of a setting called *name*, at any depth."""
    if isinstance(value, list):
        return [found for item in value for found in _values_of(name, item)]
    if isinstance(value, dict):
        own = [value[name]] if name in value else []
        return own + [
            found for item in value.values() for found in _values_of(name, item)
        ]
    return []


def _resolved(seed: seeding.Seed) -> seeding.Seed:
    """The seed as a store would get it, with stand-in values."""
    ids = {slug: 1 for slug in pages._product_slugs(seed.data)}
    images = {key: 1 for key in pages._image_keys(seed.data)}
    return seeding.Seed(
        key=seed.key,
        data=pages._resolve_placeholders(seed.data, ids, images),
        i18n=pages._resolve_placeholders(seed.i18n, ids, images),
    )


class TestTheDataset(TestCase):
    def test_the_pages_and_menus_of_the_showcase_are_all_there(self):
        assert {seed.key for seed in SEEDS} == {
            "template:home",
            "template:about",
            "template:contact",
            "template:feedback",
            "group:footer",
            "group:mobile",
        }

    def test_every_key_names_a_kind_of_document(self):
        for seed in SEEDS:
            assert kind_of_key(seed.key) is not None, seed.key

    def test_every_page_is_valid_against_the_real_catalogue(self):
        for seed in SEEDS:
            page = _resolved(seed)
            issues, validated = validate_document(
                key=page.key,
                data=page.data,
                i18n=page.i18n,
                catalogue=CATALOGUE,
                feature_on=lambda name: True,
                kept=Kept(),
            )
            assert issues == [], (seed.key, issues)
            assert validated is not None

    def test_no_value_of_one_store_is_left_in(self):
        """A media path names its schema and a product id its row: both
        would be another store's. They must be placeholders."""
        for seed in SEEDS:
            for value in _strings(seed.data) + _strings(seed.i18n):
                assert not value.startswith("media/"), (seed.key, value)
            for value in _values_of("product", seed.data):
                assert pages._PRODUCT_RE.match(str(value)), seed.key

    def test_every_image_is_a_committed_asset_with_its_alt_text(self):
        keys = set().union(*(pages._image_keys(s.data) for s in SEEDS))

        assert keys == store_content.PAGE_IMAGE_ALT.keys()
        for key in keys:
            assert key in LOCK, key
            alt = store_content.PAGE_IMAGE_ALT[key]
            assert alt.keys() == {"el", "en"}, key
            assert all(text.strip() for text in alt.values()), key

    def test_no_image_is_named_any_other_way(self):
        """An image setting holds a library id: a page that still wrote a
        path, or a placeholder inside a longer text, would fail the
        catalogue or show nothing."""
        for seed in SEEDS:
            for value in _strings(seed.data) + _strings(seed.i18n):
                assert "{{image:" not in value or pages._IMAGE_RE.match(
                    value
                ), (seed.key, value)
                assert "{{asset:" not in value, (seed.key, value)

    def test_every_product_placeholder_is_a_demo_product(self):
        slugs = {row.slug for row in PRODUCTS}
        named = set().union(
            *(pages._product_slugs(seed.data) for seed in SEEDS)
        )
        assert named
        assert named <= slugs


@pytest.mark.django_db
class TestSeedPages:
    @pytest.fixture
    def written(self):
        captured: dict[str, list[seeding.Seed]] = {}

        def fake(seeds, *, note):
            captured["seeds"] = seeds
            captured["note"] = note
            return mock.Mock()

        with (
            mock.patch.object(seeding, "seed_with_content", side_effect=fake),
            mock.patch.object(
                pages,
                "_library_image",
                side_effect=lambda key, _data, _alt: IMAGE_IDS[key],
            ) as library,
        ):
            captured["library"] = library
            yield captured

    def test_placeholders_become_this_stores_values(self, written):
        product = ProductFactory(slug="demo-powerbank-20k")

        report = pages.seed_pages()

        assert report == {"pages_seeded": len(SEEDS)}
        assert written["note"] == pages.DEMO_PAGES_NOTE
        text = json.dumps([seed.data for seed in written["seeds"]])
        assert "{{" not in text
        assert f'"product": {product.pk}' in text
        assert f'"image": {IMAGE_IDS["hero-audio"]}' in text
        assert sorted(
            call.args[0] for call in written["library"].call_args_list
        ) == sorted(IMAGE_IDS)

    def test_a_store_with_pages_of_its_own_is_left_alone(self, written):
        ProductFactory(slug="demo-powerbank-20k")

        with mock.patch.object(seeding, "seed_with_content", return_value=None):
            report = pages.seed_pages()

        assert report == {"pages_left_alone": len(SEEDS)}

    def test_a_touched_store_gets_no_library_image(self, written):
        seeding.seed_store()
        BuilderDocument.objects.filter(key="template:home").update(
            draft_revision=2
        )

        report = pages.seed_pages()

        assert report == {"pages_left_alone": len(SEEDS)}
        written["library"].assert_not_called()
        assert "seeds" not in written

    def test_a_photograph_is_one_library_image_with_its_alt_text(self):
        photograph = (
            "hero-audio",
            demo_media.asset_bytes("hero-audio"),
            store_content.PAGE_IMAGE_ALT["hero-audio"],
        )
        first = pages._library_image(*photograph)
        second = pages._library_image(*photograph)

        assert first == second
        assert MediaAsset.objects.count() == 1
        asset = MediaAsset.objects.get(pk=first)
        assert asset.uploaded_by_staff_id is None
        for code, text in store_content.PAGE_IMAGE_ALT["hero-audio"].items():
            assert asset.safe_translation_getter("alt", language_code=code) == (
                text
            )

    def test_a_missing_product_is_named(self, written):
        with pytest.raises(KeyError, match="demo-powerbank-20k"):
            pages.seed_pages()

        written["library"].assert_not_called()

    def test_a_missing_asset_writes_no_library_image(self, monkeypatch):
        ProductFactory(slug="demo-powerbank-20k")
        missing = max(store_content.PAGE_IMAGE_ALT)
        without_last = {k: v for k, v in LOCK.items() if k != missing}
        monkeypatch.setattr(demo_media, "_lock_cache", without_last)

        with pytest.raises(demo_media.AssetMissing, match=missing):
            pages.seed_pages()

        assert MediaAsset.objects.count() == 0
