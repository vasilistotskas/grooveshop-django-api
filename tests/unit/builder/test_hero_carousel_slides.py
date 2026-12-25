"""``hero_carousel`` 3 to 4: its flat lists of pictures become slides.

No storefront serves version 4 yet, so the pinned catalogues and
``upgrade-cases.json`` do not hold it. ``hero-carousel-4-cases.json`` is the
carousel's cases from the storefront's pull request (#837). The pin that brings
them into ``upgrade-cases.json`` takes that file, and ``carousel_at_4`` here,
away.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder.block_upgrades import upgrade_document, upgrade_node
from builder.storefront import NODE_ID_MAX_LENGTH, Catalogue, parse_catalogue
from builder.validation import validate_document
from tests.utils.real_catalogues import DESIGNS, payload
from tests.utils.real_catalogues import catalogue as real_catalogue

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).parents[2]
        / "fixtures"
        / "builder"
        / "hero-carousel-4-cases.json"
    ).read_text(encoding="utf-8")
)
HOME = "template:home"


def carousel_at_4(design: str) -> Catalogue:
    """The pinned catalogue of *design* with the carousel as version 4 states
    it: no lists, no link, and up to 18 slides."""
    pinned = payload(design)
    (carousel,) = (b for b in pinned["blocks"] if b["type"] == "hero_carousel")
    settings = carousel["schema"]["properties"]
    changed = {
        **carousel,
        "version": 4,
        "accepts": [4],
        "schema": {
            **carousel["schema"],
            "properties": {
                name: settings[name] for name in ("autoplayMs", "aspect")
            },
        },
        "linkRefs": [],
        "data": {},
        "limits": {"maxBlocks": 18},
    }
    return parse_catalogue(
        {
            **pinned,
            "blocks": [
                changed if block is carousel else block
                for block in pinned["blocks"]
            ],
        }
    )


def page(node: dict[str, Any], node_id: str = "node") -> dict[str, Any]:
    return {"settings": {}, "sections": {node_id: node}, "order": [node_id]}


def problems(
    data: dict[str, Any], catalogue: Catalogue
) -> list[tuple[str, str]]:
    issues, _ = validate_document(
        key=HOME,
        data=data,
        i18n={},
        catalogue=catalogue,
        feature_on=lambda _name: True,
        kept={},
    )
    return [(issue.path, issue.code) for issue in issues]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_it_upgrades_as_the_storefront_upgrades_it(case):
    catalogue = carousel_at_4("default")
    definition = catalogue.get("hero_carousel")
    assert definition is not None

    assert (
        upgrade_node(case["before"], definition, "node", catalogue)
        == case["after"]
    )


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize("hidden", [0, 8])
def test_the_fullest_carousel_a_store_could_hold_passes_a_save(design, hidden):
    """Ten pictures, the last for a phone alone, beside eight hidden slides,
    under the longest id: what the run writes is held to the catalogue like a
    save."""
    slides = {
        f"s{index}": {
            "type": "hero_slide@4",
            "settings": {},
            "disabled": True,
        }
        for index in range(hidden)
    }
    node_id = "c" * NODE_ID_MAX_LENGTH
    catalogue = carousel_at_4(design)

    upgraded, _, moved = upgrade_document(
        HOME,
        page(
            {
                "type": "hero_carousel@3",
                "settings": {
                    "artworks": list(range(1, 10)),
                    "mobileArtworks": list(range(11, 21)),
                    "link": {"route": "/products"},
                },
                "blocks": slides,
                "blockOrder": list(slides),
            },
            node_id,
        ),
        {},
        catalogue,
    )

    carousel = upgraded["sections"][node_id]
    assert moved == {"hero_carousel@3": 1}
    assert len(carousel["blocks"]) == hidden + 10
    assert carousel["blockOrder"] == list(carousel["blocks"])
    # The hidden slides are only a count here: they lack their static parts.
    for slide_id in slides:
        del carousel["blocks"][slide_id]
        carousel["blockOrder"].remove(slide_id)
    assert problems(upgraded, catalogue) == []


@pytest.mark.parametrize("design", DESIGNS)
def test_a_run_before_version_4_is_served_leaves_the_lists(design):
    """``persist_block_upgrades`` between this release and the storefront's:
    an older carousel is brought to version 3, and one at 3 is not touched."""
    catalogue = real_catalogue(design)
    settings = {"artworks": [2, 3], "link": {"route": "/products"}}
    current = page({"type": "hero_carousel@3", "settings": settings})
    older = page(
        {"type": "hero_carousel@2", "settings": {**settings, "images": []}}
    )

    assert upgrade_document(HOME, current, {}, catalogue) == (current, {}, {})
    assert upgrade_document(HOME, older, {}, catalogue) == (
        current,
        {},
        {"hero_carousel@2": 1},
    )
