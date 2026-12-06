"""Unit tests for ``builder.page_text`` and ``BuilderPageText`` indexing."""

from __future__ import annotations

from unittest import mock

import pytest

from builder import page_text, published, storefront
from builder.models import BuilderPageText
from tests.utils.builder import FakeCatalogue


@pytest.fixture
def fake_catalogue() -> storefront.Catalogue:
    return storefront.parse_catalogue(FakeCatalogue().get("x").json())


def _source(
    data: dict, i18n: dict | None = None, number: int = 1
) -> published.Source:
    return published.Source(data=data, i18n=i18n or {}, number=number)


def test_text_comes_from_translatable_settings_only(fake_catalogue):
    source = _source(
        {
            "settings": {"seoTitle": "About Us"},
            "sections": {
                "h1": {
                    "type": "hero@2",
                    "settings": {
                        "title": "Welcome",
                        "productId": 42,
                        "link": {"href": "https://secret.example/do-not-index"},
                    },
                }
            },
            "order": ["h1"],
        }
    )

    title, body = page_text.extract("page:about", source, "el", fake_catalogue)

    assert title == "About Us"
    assert "Welcome" in body
    assert "secret.example" not in body
    assert "42" not in body


def test_rich_text_is_stripped_of_html(fake_catalogue):
    source = _source(
        {
            "sections": {
                "h1": {
                    "type": "hero@2",
                    "settings": {
                        "title": "Hero",
                        "body": "<p>Γεια <strong>σου</strong></p>",
                    },
                }
            },
            "order": ["h1"],
        }
    )

    title, body = page_text.extract("page:greet", source, "el", fake_catalogue)

    assert title == "greet"
    assert "Γεια σου" in body
    assert "<" not in body


def test_english_reads_the_overlay_and_greek_the_default(fake_catalogue):
    source = _source(
        data={
            "settings": {"seoTitle": "Αρχική"},
            "sections": {
                "h1": {
                    "type": "hero@2",
                    "settings": {"title": "Καλώς ήρθατε"},
                }
            },
            "order": ["h1"],
        },
        i18n={
            "en": {
                "@document": {"/seoTitle": "Home"},
                "h1": {"/title": "Welcome"},
            }
        },
    )

    el_title, el_body = page_text.extract(
        "template:home", source, "el", fake_catalogue
    )
    en_title, en_body = page_text.extract(
        "template:home", source, "en", fake_catalogue
    )

    assert el_title == "Αρχική"
    assert el_body == "Καλώς ήρθατε"
    assert en_title == "Home"
    assert en_body == "Welcome"


def test_disabled_sections_and_blocks_are_left_out(fake_catalogue):
    source = _source(
        {
            "sections": {
                "visible": {
                    "type": "hero@2",
                    "settings": {"title": "Visible Hero"},
                    "blocks": {
                        "b1": {
                            "type": "slide@1",
                            "settings": {"caption": "Shown Slide"},
                        },
                        "b2": {
                            "type": "slide@1",
                            "disabled": True,
                            "settings": {"caption": "Hidden Slide"},
                        },
                    },
                    "blockOrder": ["b1", "b2"],
                },
                "hidden": {
                    "type": "hero@2",
                    "disabled": True,
                    "settings": {"title": "Hidden Hero"},
                },
            },
            "order": ["visible", "hidden"],
        }
    )

    _, body = page_text.extract("page:promo", source, "el", fake_catalogue)

    assert "Visible Hero" in body
    assert "Shown Slide" in body
    assert "Hidden Slide" not in body
    assert "Hidden Hero" not in body


def test_a_block_missing_from_the_pinned_catalogue_adds_no_text_and_does_not_fail(
    fake_catalogue,
):
    source = _source(
        {
            "sections": {
                "s1": {
                    "type": "unknown_section@1",
                    "settings": {"title": "Ignored"},
                    "blocks": {
                        "b1": {
                            "type": "item@1",
                            "settings": {"label": "Child Still Walked"},
                        }
                    },
                    "blockOrder": ["b1"],
                }
            },
            "order": ["s1"],
        }
    )

    title, body = page_text.extract("page:custom", source, "el", fake_catalogue)

    assert title == "custom"
    assert "Ignored" not in body
    assert body == "Child Still Walked"


def test_extraction_never_raises_on_unexpected_settings_shapes(fake_catalogue):
    source = _source(
        {
            "settings": "not-a-dict",
            "sections": {
                "s1": {
                    "type": "hero@2",
                    "settings": {"title": 123, "body": ["a", 456, "b"]},
                    "blocks": "not-a-dict",
                    "blockOrder": "not-a-list",
                }
            },
            "order": ["s1"],
        }
    )

    title, body = page_text.extract("page:odd", source, "el", fake_catalogue)

    assert title == "odd"
    assert isinstance(body, str)


def test_pinned_catalogue_is_the_designs_file_else_default():
    with mock.patch(
        "builder.storefront.requests.get",
        side_effect=AssertionError("must never call storefront"),
    ) as fake_get:
        webside = storefront.pinned_catalogue("webside")
        fallback = storefront.pinned_catalogue("some_other_store")
        default = storefront.pinned_catalogue("default")

    fake_get.assert_not_called()
    assert webside is not default
    assert fallback is default


def test_page_document_carries_greeklish_shadows_of_its_title():
    row = BuilderPageText(
        id=1,
        document_key="page:delivery",
        name="delivery",
        source="page",
        language_code="el",
        title="Παράδοση",
        body="Γρήγορη αποστολή σε όλη την Ελλάδα.",
    )
    doc = row.meili_serialize()

    searchable = set(BuilderPageText.MeiliMeta.searchable_fields)
    greeklish_title_fields = [
        f for f in searchable if f.startswith("title_greeklish")
    ]
    assert greeklish_title_fields
    assert any(
        "paradosi" in str(doc.get(field, "")).lower()
        for field in greeklish_title_fields
    )
