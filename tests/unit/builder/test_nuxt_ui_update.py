"""An update of Nuxt UI, pretended, over a page a store has.

The storefront's elements are Nuxt UI's components, so an update that takes a
property away gives the element's block a new version, whose steps the
storefront's generator writes. Here the element ``empty`` moves as the shared
case that begins with "an update of Nuxt UI" states: a property gone, a text, a
value and a part of the style under new names, and a new place for elements.
The storefront proves the same steps on the page it reads
(``test/unit/app/builder/nuxt-ui-upgrades.spec.ts``).
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from builder.block_upgrades import NoUpgradePath, upgrade_document
from builder.short_form import full_blocks
from builder.stored import Kept
from builder.storefront import Catalogue, parse_catalogue
from builder.validation import validate_document
from tests.utils.block_upgrades import CASES
from tests.utils.builder import document, section
from tests.utils.real_catalogues import catalogue, payload

CASE = next(c for c in CASES if c["name"].startswith("an update of Nuxt UI"))
PAGE = "page:notice"


def _updated(**changes: Any) -> Catalogue:
    """The default design's catalogue after the update."""
    served = payload("default")
    empty = copy.deepcopy(
        next(raw for raw in full_blocks(served) if raw["type"] == "empty")
    )
    properties = empty["schema"]["properties"]
    del properties["avatar"], empty["data"]
    properties["caption"] = properties.pop("title")
    properties["variant"]["enum"] = ["solid", "outline", "soft", "faint"]
    parts = properties["style"]["propertyNames"]["enum"]
    parts[parts.index("header")] = "head"
    empty["static"]["bottom"] = "element_slot"
    empty |= {**CASE["block"], "accepts": [CASE["block"]["version"]], **changes}
    return parse_catalogue(
        {
            **served,
            "hash": "updated",
            "blocks": [
                empty if raw["type"] == "empty" else raw
                for raw in served["blocks"]
            ],
        }
    )


def _page(element: dict[str, Any]) -> dict[str, Any]:
    """A page with *element* in the section a store lays out itself."""
    return document(
        (
            "free",
            section(
                "free_section@1",
                blocks={CASE["id"]: element},
                blockOrder=[CASE["id"]],
            ),
        )
    )


def _issues(
    data: dict[str, Any], i18n: dict[str, Any], served: Catalogue
) -> list[tuple[str, str]]:
    issues, _ = validate_document(
        key=PAGE,
        data=data,
        i18n=i18n,
        catalogue=served,
        feature_on=lambda _name: True,
        kept=Kept(),
    )
    return [(issue.code, issue.path) for issue in issues]


STORED = _page(CASE["before"])
OVERLAY = {"en": {CASE["id"]: CASE["translations"]}}


def test_a_page_saved_before_the_update_is_brought_on_whole():
    before, after = catalogue("default"), _updated()
    assert _issues(STORED, OVERLAY, before) == []

    upgraded, overlay, moved = upgrade_document(PAGE, STORED, OVERLAY, after)

    assert upgraded == _page(CASE["after"])
    assert overlay == {"en": {CASE["id"]: CASE["translationsAfter"]}}
    assert moved == {"empty@1": 1}
    assert _issues(upgraded, overlay, after) == []


def test_a_write_at_the_older_version_is_told_so():
    """An AI app that read the catalogue before the update."""
    path = f"/sections/free/blocks/{CASE['id']}/type"

    assert ("block_version_outdated", path) in _issues(STORED, {}, _updated())


def test_a_write_at_the_newer_version_waits_for_the_catalogue():
    """While this service still holds the storefront's older catalogue, or
    after the storefront was rolled back."""
    path = f"/sections/free/blocks/{CASE['id']}/type"
    page = _page(CASE["after"])

    assert ("unknown_block_version", path) in _issues(
        page, {}, catalogue("default")
    )
    # The steps leave such a node as it is, so the run refuses it the same way.
    assert upgrade_document(PAGE, page, {}, catalogue("default")) == (
        page,
        {},
        {},
    )


def test_a_kind_of_step_this_release_does_not_know_stops_the_run_alone():
    """A storefront ahead of this release: its catalogue is read and every
    page at its own version is saved; only what is stored stays as it is."""
    ahead = _updated(upgrade={"1": [{"do": "split", "at": "/title"}]})

    assert _issues(_page(CASE["after"]), {}, ahead) == []
    with pytest.raises(NoUpgradePath, match="'split'"):
        upgrade_document(PAGE, STORED, OVERLAY, ahead)
