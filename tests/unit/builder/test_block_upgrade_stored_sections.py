"""A stored section upgrades into a document its real catalogue accepts."""

from __future__ import annotations

import pytest

from builder.block_upgrades import (
    upgrade_document,
)
from builder.stored import Kept
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    static_child_id,
)
from builder.validation import validate_document
from tests.utils.real_catalogues import DESIGNS
from tests.utils.real_catalogues import catalogue as real_catalogue

#: A UUID, the longest id, the storefront's shared vector, and the two
#: lengths where one slot's id stays plain and the other's is hashed.
HERO_IDS = [
    "0f8fad5b-d9cb-469f-a165-70867728950e",
    "h" * NODE_ID_MAX_LENGTH,
    "hero_showcase_" + "x" * 46,
    "a" * 49,
    "a" * 50,
]


@pytest.mark.parametrize("section_id", HERO_IDS)
@pytest.mark.parametrize(
    "design",
    [d for d in DESIGNS if real_catalogue(d).get("hero_showcase") is not None],
)
def test_a_stored_hero_upgrades_into_a_document_its_catalogue_accepts(
    design, section_id
):
    catalogue = real_catalogue(design)
    data = {
        "sections": {
            section_id: {
                "type": "hero_showcase@1",
                "settings": {
                    "heading": "Γεια",
                    "ctaText": "Αγορά",
                    "ctaLink": {"route": "/products"},
                    "secondaryCtaText": "Προσφορές",
                    "secondaryCtaLink": {"href": "https://example.com"},
                },
            }
        },
        "order": [section_id],
    }
    i18n = {
        "en": {
            section_id: {
                "/heading": "Hi",
                "/ctaText": "Shop",
                "/secondaryCtaText": "Offers",
            }
        }
    }

    upgraded, overlay, _ = upgrade_document(
        "template:home", data, i18n, catalogue
    )
    issues, _ = validate_document(
        key="template:home",
        data=upgraded,
        i18n=overlay,
        catalogue=catalogue,
        feature_on=lambda name: True,
        kept=Kept(),
    )

    assert issues == []
    primary = static_child_id(section_id, "primaryButton")
    secondary = static_child_id(section_id, "secondaryButton")
    assert overlay == {
        "en": {
            section_id: {"/heading": "Hi"},
            primary: {"/label": "Shop"},
            secondary: {"/label": "Offers"},
        }
    }


def test_a_stored_faq_upgrades_into_a_document_its_catalogue_accepts():
    catalogue = real_catalogue("default")
    items = {
        f"q{index}": {
            "type": "faq_item@1",
            "settings": {
                "question": f"Ερώτηση {index}",
                "answer": f"Απάντηση {index}",
            },
        }
        for index in (1, 2, 3)
    }
    data = {
        "sections": {
            "faq": {
                "type": "faq@2",
                "settings": {"heading": "Συχνές ερωτήσεις"},
                "blocks": items,
                "blockOrder": ["q1", "q2", "q3"],
            }
        },
        "order": ["faq"],
    }
    i18n = {"en": {"faq": {"/heading": "Frequently asked questions"}}}

    upgraded, overlay, moved = upgrade_document(
        "template:home", data, i18n, catalogue
    )
    issues, _ = validate_document(
        key="template:home",
        data=upgraded,
        i18n=overlay,
        catalogue=catalogue,
        feature_on=lambda name: True,
        kept=Kept(),
    )

    assert issues == []
    assert moved == {"faq@2": 1}
    section = upgraded["sections"]["faq"]
    assert section["type"] == "faq@3"
    assert section["blockOrder"] == ["q1", "q2", "q3", "faq-contactButton"]
    assert section["blocks"]["faq-contactButton"] == {
        "type": "button@1",
        "settings": {},
    }
    assert overlay == i18n


def test_a_stored_search_bar_upgrades_into_a_document_its_catalogue_accepts():
    catalogue = real_catalogue("default")
    data = {
        "sections": {
            "search": {
                "type": "search_bar@1",
                "settings": {"title": "Αναζήτηση"},
            }
        },
        "order": ["search"],
    }
    i18n = {"en": {"search": {"/title": "Search"}}}

    upgraded, overlay, moved = upgrade_document(
        "template:home", data, i18n, catalogue
    )
    issues, _ = validate_document(
        key="template:home",
        data=upgraded,
        i18n=overlay,
        catalogue=catalogue,
        feature_on=lambda name: True,
        kept=Kept(),
    )

    assert issues == []
    assert moved == {"search_bar@1": 1}
    assert upgraded["sections"]["search"] == {
        "type": "search_bar@2",
        "settings": {"title": "Αναζήτηση"},
        "blocks": {"search-search": {"type": "search@1", "settings": {}}},
        "blockOrder": ["search-search"],
    }
    assert overlay == i18n


def test_a_stored_contact_panel_upgrades_into_a_document_its_catalogue_accepts():
    catalogue = real_catalogue("default")
    data = {
        "sections": {
            "contact": {
                "type": "contact_panel@2",
                "settings": {
                    "heading": "Επικοινωνία",
                    "hint": "Απαντάμε σε μία εργάσιμη",
                },
            }
        },
        "order": ["contact"],
    }
    i18n = {"en": {"contact": {"/heading": "Contact"}}}

    upgraded, overlay, moved = upgrade_document(
        "template:home", data, i18n, catalogue
    )
    issues, _ = validate_document(
        key="template:home",
        data=upgraded,
        i18n=overlay,
        catalogue=catalogue,
        feature_on=lambda name: True,
        kept=Kept(),
    )

    assert issues == []
    assert moved == {"contact_panel@2": 1}
    assert upgraded["sections"]["contact"] == {
        "type": "contact_panel@3",
        "settings": {
            "heading": "Επικοινωνία",
            "hint": "Απαντάμε σε μία εργάσιμη",
        },
        "blocks": {
            "contact-primaryButton": {"type": "button@1", "settings": {}}
        },
        "blockOrder": ["contact-primaryButton"],
    }
    assert overlay == i18n
