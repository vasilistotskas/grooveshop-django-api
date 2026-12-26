"""What a button does: it follows a link or it acts, never both.

``action-cases.json`` is the storefront's list of a button's settings, a pinned
copy (``.github/scripts/sync_upstream_sources.py``) that its own test runs
through the block's schema. Here each is saved as the part of a real section,
in every design that is served one.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder.stored import Kept
from builder.storefront import static_child_id
from builder.validation import validate_document
from tests.utils.builder import document, section
from tests.utils.real_catalogues import DESIGNS, catalogue

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "builder"
        / "action-cases.json"
    ).read_text(encoding="utf-8")
)
BUTTON = static_child_id("a", "primaryButton")


def saved(design: str, settings: dict[str, Any]):
    """The problems and the outcome of a banner whose button holds these."""
    served = catalogue(design)
    banner = served.get("cta_banner")
    assert banner is not None
    parts = {}
    for slot, kind in banner.static_children.items():
        part = served.get(kind)
        assert part is not None
        parts[static_child_id("a", slot)] = section(part.versioned_type)
    parts[BUTTON]["settings"] = settings
    return validate_document(
        key="template:home",
        data=document(
            (
                "a",
                section(
                    banner.versioned_type, blocks=parts, blockOrder=list(parts)
                ),
            )
        ),
        i18n={},
        catalogue=served,
        feature_on=lambda _name: True,
        kept=Kept(),
    )


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_a_save_judges_a_button_as_the_storefront_does(design, case):
    _issues, validated = saved(design, case["settings"])

    assert (validated is not None) is case["valid"]


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("addToCart", "product"),
        ("addToFavourites", "product"),
        ("copyCode", "promotion"),
    ],
)
def test_what_a_button_acts_on_is_a_reference(design, kind, target):
    _issues, validated = saved(design, {"action": {"kind": kind, target: 5}})

    assert validated is not None
    assert validated.refs == {
        target: {"5": [f"/sections/a/blocks/{BUTTON}/settings/action/{target}"]}
    }


@pytest.mark.parametrize("design", DESIGNS)
def test_a_link_cannot_lead_to_an_offer(design):
    """An offer has no page of its own."""
    link = {"to": {"ref": {"kind": "promotion", "id": 5}}}

    issues, _validated = saved(design, link)

    assert [issue.code for issue in issues] == ["invalid_settings"]
