"""``hero_carousel`` 3 to 4: what the step writes passes a save.

Its cases are the storefront's (``upgrade-cases.json``); this holds the largest
carousel version 3 allowed to what the catalogue takes at version 4.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.block_upgrades import upgrade_document
from builder.stored import Kept
from builder.storefront import NODE_ID_MAX_LENGTH, Catalogue
from builder.validation import validate_document
from tests.utils.real_catalogues import DESIGNS
from tests.utils.real_catalogues import catalogue as real_catalogue

HOME = "template:home"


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
        kept=Kept(),
    )
    return [(issue.path, issue.code) for issue in issues]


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
    catalogue = real_catalogue(design)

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
