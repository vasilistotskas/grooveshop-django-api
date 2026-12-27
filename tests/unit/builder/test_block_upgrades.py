"""The storefront and this service run the same upgrades.

A block's upgrade is written once, as steps that are data, which the
catalogue states. The storefront runs them when it reads a node
(``upgradeNode``) and ``builder.upgrade_steps`` runs them on what is stored.
``upgrade-cases.json`` is the storefront's list of cases, a pinned copy
(``.github/scripts/sync_upstream_sources.py``) its own spec proves against the
real blocks; the same cases run here, so a step that one side runs otherwise
fails one of the two suites. A case with a ``block`` states its own: a step no
real block needs yet, an update of Nuxt UI among them.
"""

from __future__ import annotations

from functools import cache
from typing import Any

import pytest

from builder.block_upgrades import (
    NoUpgradePath,
    upgrade_node,
    upgrade_translations,
)
from builder.published import localised
from builder.storefront import BlockDefinition, Catalogue, parse_catalogue
from builder.upgrade_steps import run_steps
from tests.utils.block_upgrades import CASES, catalogue
from tests.utils.real_catalogues import DESIGNS, block, payload
from tests.utils.real_catalogues import catalogue as real_catalogue


def name_of(case: dict[str, Any]) -> str:
    return case["before"]["type"].partition("@")[0]


@cache
def _with_own_block(index: int) -> Catalogue:
    """The default design's catalogue with the block the case at *index*
    states in the place of the real one."""
    served, own = payload("default"), CASES[index]["block"]
    return parse_catalogue(
        {
            **served,
            "blocks": [
                {**real, **own} if real["type"] == own["type"] else real
                for real in served["blocks"]
            ],
        }
    )


def catalogue_of(case: dict[str, Any]) -> Catalogue:
    """The catalogue of a design that draws the case's block (a design's own,
    ``contact_panel``, is in its design's alone): where the blocks of the parts
    its upgrade makes are read."""
    if "block" in case:
        return _with_own_block(CASES.index(case))
    return next(
        real_catalogue(design)
        for design in DESIGNS
        if real_catalogue(design).get(name_of(case)) is not None
    )


def block_of(case: dict[str, Any]) -> BlockDefinition:
    definition = catalogue_of(case).get(name_of(case))
    assert definition is not None
    return definition


def id_of(case: dict[str, Any]) -> str:
    """The node's id, which its static parts' ids derive from."""
    return case.get("id", "node")


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_a_node_upgrades_as_the_storefront_upgrades_it(case):
    upgraded = upgrade_node(
        case["before"], block_of(case), id_of(case), catalogue_of(case)
    )

    assert upgraded == case["after"]


TRANSLATED = [case for case in CASES if "translations" in case]


@pytest.mark.parametrize("case", TRANSLATED, ids=lambda case: case["name"])
def test_translations_move_as_the_storefront_moves_them(case):
    moved = upgrade_translations(
        case["before"],
        id_of(case),
        block_of(case),
        case["translations"],
        catalogue_of(case),
    )
    expected = {
        node_id: entries
        for node_id, entries in {
            id_of(case): case["translationsAfter"],
            **case.get("partTranslationsAfter", {}),
        }.items()
        if entries
    }

    assert moved == expected


@pytest.mark.parametrize("case", TRANSLATED, ids=lambda case: case["name"])
def test_a_language_reads_what_it_read_across_an_upgrade(case):
    """Before: the overlay merged, then upgraded at render. After: the stored
    node upgraded, then the moved overlay merged: in the node and in every
    part its upgrade made."""
    definition, node_id = block_of(case), id_of(case)
    node, translations = case["before"], case["translations"]
    design = catalogue_of(case)
    moved = upgrade_translations(
        node, node_id, definition, translations, design
    )
    read = upgrade_node(
        {**node, "settings": localised(node["settings"], translations)},
        definition,
        node_id,
        design,
    )
    upgraded = upgrade_node(node, definition, node_id, design)
    made = [
        child_id
        for child_id in upgraded.get("blocks") or {}
        if child_id not in (node.get("blocks") or {})
    ]
    pairs = [(node_id, upgraded, read, definition)] + [
        (
            child_id,
            upgraded["blocks"][child_id],
            read["blocks"][child_id],
            design.get(upgraded["blocks"][child_id]["type"].partition("@")[0]),
        )
        for child_id in made
    ]

    for current_id, current, before, current_definition in pairs:
        assert current_definition is not None
        after = localised(current["settings"], moved.get(current_id, {}))
        for pointer in current_definition.translatable:
            name = pointer.removeprefix("/")
            assert after.get(name) == before["settings"].get(name), (
                current_id,
                pointer,
            )


def test_an_empty_translation_goes_as_the_editor_takes_it_out():
    node = {
        "type": "offers_preview@2",
        "settings": {"eyebrow": "Προσφορές", "offers": {"limit": 3}},
    }
    definition = block("offers_preview")

    moved = upgrade_translations(
        node, "n", definition, {"/eyebrow": ""}, real_catalogue("default")
    )

    assert moved == {}


def test_the_translations_of_a_node_already_current_stay_as_they_are():
    node = {"type": "testimonials@3", "settings": {"heading": "Λένε"}}
    definition = block("testimonials")
    translations = {"/heading": "They say", "/stale": "kept"}

    moved = upgrade_translations(
        node, "n", definition, translations, real_catalogue("default")
    )

    assert moved["n"] is translations


@pytest.mark.parametrize("design", DESIGNS)
def test_every_older_version_a_catalogue_names_can_be_brought_on(design):
    """Each block the storefront serves states the steps from every version
    below its own, and each is a step this release runs, so
    ``persist_block_upgrades`` never meets one it cannot. Steps that find
    nothing to work on change nothing or draw the default: they never fail."""
    served = real_catalogue(design)
    icons = tuple(icon.name for icon in served.icons)
    for definition in served.blocks:
        assert list(definition.upgrade) == list(range(1, definition.version))
        for steps in definition.upgrade.values():
            run_steps({"settings": {}}, steps, "node", icons)


def test_a_node_at_its_current_version_is_left_alone():
    node = {"type": "offers_preview@2", "settings": {"offers": {"limit": 1}}}

    block = catalogue(offers_preview=2)

    assert upgrade_node(node, block.get("offers_preview"), "n", block) is node


def test_a_version_nothing_reaches_is_refused_rather_than_guessed_at():
    block = catalogue(about_content=2)

    with pytest.raises(NoUpgradePath, match="no upgrade from about_content@1"):
        upgrade_node(
            {"type": "about_content@1", "settings": {}},
            block.get("about_content"),
            "n",
            block,
        )
