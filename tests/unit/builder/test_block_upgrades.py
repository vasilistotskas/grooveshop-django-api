"""The block upgrades exist twice, and both must agree.

The storefront upgrades a node when it reads one (``upgradeNode``); this
module's port writes the same upgrades into what is stored.
``upgrade-cases.json`` is the storefront's list of cases, a pinned copy
(``.github/scripts/sync_upstream_sources.py``) its own spec proves against the
real blocks. Running the port over the same cases means a change on one side
that the other does not make fails one of the two suites.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder.block_upgrades import (
    UPGRADES,
    NoUpgradePath,
    upgrade_node,
    upgrade_translations,
)
from builder.published import localised
from tests.utils.block_upgrades import catalogue
from tests.utils.real_catalogues import DESIGNS, block
from tests.utils.real_catalogues import catalogue as real_catalogue

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).parents[2]
        / "fixtures"
        / "builder"
        / "upgrade-cases.json"
    ).read_text(encoding="utf-8")
)


def block_of(case: dict[str, Any]):
    # A design's own block (``contact_panel``) is in its design's catalogue.
    return block(case["before"]["type"].partition("@")[0])


def catalogue_of(case: dict[str, Any]):
    """The catalogue of a design that draws the case's block: where the
    blocks of the parts its upgrade makes are read."""
    name = case["before"]["type"].partition("@")[0]
    return next(
        real_catalogue(design)
        for design in DESIGNS
        if real_catalogue(design).get(name) is not None
    )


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
            block(upgraded["blocks"][child_id]["type"].partition("@")[0]),
        )
        for child_id in made
    ]

    for current_id, current, before, current_definition in pairs:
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


def _steps_a_case_runs() -> set[tuple[str, int]]:
    """``(block, version)`` of every step some pinned case runs through: from
    the version a case starts at up to the one before it ends."""
    ran: set[tuple[str, int]] = set()
    for case in CASES:
        name, _, before = case["before"]["type"].partition("@")
        after = int(case["after"]["type"].partition("@")[2])
        ran |= {(name, version) for version in range(int(before), after)}
    return ran


#: Steps written before the storefront that serves their version is on its
#: ``main``, so before the pinned cases reach them; each has its cases beside
#: it until then (``test_hero_carousel_slides.py``). The next pin that brings
#: the version fails the test below until its line here goes.
AHEAD_OF_THE_PIN = {("hero_carousel", 3)}


def test_every_upgrade_here_has_a_case():
    steps = {
        (name, version) for name, held in UPGRADES.items() for version in held
    }

    assert steps - _steps_a_case_runs() == AHEAD_OF_THE_PIN


@pytest.mark.parametrize("design", DESIGNS)
def test_every_older_version_a_catalogue_names_has_a_step_here(design):
    """The other way round from the test above: each block the storefront
    serves can be brought here from every version below its current one, so
    ``persist_block_upgrades`` never meets a version it has no step for."""
    missing = [
        f"{definition.type}@{version}"
        for definition in real_catalogue(design).blocks
        for version in range(1, definition.version)
        if version not in UPGRADES.get(definition.type, {})
    ]

    assert missing == []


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
