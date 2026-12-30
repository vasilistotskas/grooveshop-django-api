"""The storefront's elements (``badge``, ``separator``, ``alert``, ``avatar``)
as the pinned catalogues state them: each at version 1, a block and never a
section, with the settings the storefront translates.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from builder.stored import Kept
from builder.storefront import parse_catalogue
from builder.validation import validate_document
from tests.utils.builder import document, section
from tests.utils.real_catalogues import DESIGNS, catalogue, payload

#: Each element and the settings it translates.
ELEMENTS: dict[str, tuple[str, ...]] = {
    "badge": ("/avatar/alt", "/avatar/text", "/label"),
    "separator": ("/avatar/alt", "/avatar/text", "/label"),
    "alert": ("/avatar/alt", "/avatar/text", "/description", "/title"),
    "avatar": ("/alt", "/text"),
}

#: What each element holds: an alert its buttons, the others nothing.
CHILDREN: dict[str, frozenset[str]] = {"alert": frozenset({"button"})}

#: A picture of the store an element shows, by its setting.
MEDIA = {"field": "ref", "kind": "media", "onMissing": "empty"}

#: Settings each element accepts, for a node that must pass.
SETTINGS: dict[str, dict[str, Any]] = {
    "badge": {"label": "Νέο", "color": "success"},
    "separator": {"label": "ή"},
    "alert": {"title": "Προσοχή", "description": "Διαβάστε πρώτα"},
    "avatar": {"src": 7, "alt": "Η ομάδα"},
}

CASES = [(design, name) for design in DESIGNS for name in ELEMENTS]
IDS = [f"{design}-{name}" for design, name in CASES]


def _validate(design: str, data: dict[str, Any], *, parent_takes: bool = False):
    """*data* held to the *design*'s catalogue. With *parent_takes*, the
    ``stats_strip`` section is given the elements as children, to hold a
    node of each as a block."""
    raw = copy.deepcopy(payload(design))
    if parent_takes:
        grid = next(b for b in raw["blocks"] if b["type"] == "stats_strip")
        grid["children"]["allowed"] = [*grid["children"]["allowed"], *ELEMENTS]
    return validate_document(
        key="template:home",
        data=data,
        i18n={},
        catalogue=parse_catalogue(raw),
        feature_on=lambda name: True,
        kept=Kept(),
    )


@pytest.mark.parametrize(("design", "name"), CASES, ids=IDS)
def test_an_element_is_a_plain_block_at_version_one(design, name):
    definition = catalogue(design).get(name)

    assert definition is not None
    assert definition.version == 1
    assert definition.accepts == {1}
    assert definition.kinds == {"block"}
    assert definition.translatable == ELEMENTS[name]
    assert definition.children_allowed == CHILDREN.get(name, frozenset())
    assert not definition.static_children
    assert not definition.link_refs
    assert not definition.refs


@pytest.mark.parametrize("design", DESIGNS)
def test_the_only_record_an_element_names_is_a_media_asset(design):
    cat = catalogue(design)
    data = {}
    for name in ELEMENTS:
        definition = cat.get(name)
        assert definition is not None
        data[name] = dict(definition.data)

    assert data == {
        "badge": {"/avatar/src": MEDIA},
        "separator": {"/avatar/src": MEDIA},
        "alert": {"/avatar/src": MEDIA},
        "avatar": {"/src": MEDIA},
    }


@pytest.mark.parametrize(("design", "name"), CASES, ids=IDS)
def test_an_element_is_a_block_and_no_section(design, name):
    issues, _ = _validate(
        design, document(("a", section(f"{name}@1", SETTINGS[name])))
    )

    assert [(i.path, i.code) for i in issues] == [
        ("/sections/a/type", "not_a_section")
    ]


@pytest.mark.parametrize(("design", "name"), CASES, ids=IDS)
def test_an_element_inside_a_section_that_takes_it_is_accepted(design, name):
    grid = section(
        _strip_type(design),
        {},
        blocks={"e": section(f"{name}@1", SETTINGS[name])},
        blockOrder=["e"],
    )

    issues, validated = _validate(
        design, document(("a", grid)), parent_takes=True
    )

    assert issues == []
    assert validated is not None
    media = {"media": {"7": ["/sections/a/blocks/e/settings/src"]}}
    assert validated.refs == (media if name == "avatar" else {})


def _alert(*blocks: dict[str, Any]) -> dict[str, Any]:
    """A free section holding an alert that holds *blocks*."""
    held = {f"b{number}": block for number, block in enumerate(blocks)}
    alert = section(
        "alert@1", SETTINGS["alert"], blocks=held, blockOrder=list(held)
    )
    return section("free_section@1", {}, blocks={"e": alert}, blockOrder=["e"])


@pytest.mark.parametrize("design", DESIGNS)
def test_an_alert_holds_up_to_three_buttons_and_nothing_else(design):
    button = section("button@1", {"label": "Ωράριο", "to": {"route": "/"}})
    badge = section("badge@1", SETTINGS["badge"])

    def codes(*blocks: dict[str, Any]) -> list[tuple[str, str]]:
        issues, _ = _validate(design, document(("a", _alert(*blocks))))
        return [(i.path, i.code) for i in issues]

    assert codes(button, button, button) == []
    assert codes(button, button, button, button) == [
        ("/sections/a/blocks/e/blocks", "too_many_blocks")
    ]
    assert codes(badge) == [
        ("/sections/a/blocks/e/blocks/b0/type", "child_not_allowed")
    ]


@pytest.mark.parametrize("design", DESIGNS)
def test_an_element_refuses_a_setting_it_does_not_have(design):
    grid = section(
        _strip_type(design),
        {},
        blocks={"e": section("badge@1", {"label": "x", "nope": 1})},
        blockOrder=["e"],
    )

    issues, _ = _validate(design, document(("a", grid)), parent_takes=True)

    assert [(i.path, i.code) for i in issues] == [
        ("/sections/a/blocks/e/settings", "invalid_settings")
    ]


@pytest.mark.parametrize("design", DESIGNS)
def test_a_type_the_catalogue_does_not_list_is_still_refused(design):
    issues, _ = _validate(
        design, document(("a", section("gizmo@1", {"label": "x"})))
    )

    assert [(i.path, i.code) for i in issues] == [
        ("/sections/a/type", "unknown_block_type")
    ]


@pytest.mark.parametrize(("design", "name"), CASES, ids=IDS)
def test_a_version_the_element_does_not_have_is_refused(design, name):
    issues, _ = _validate(
        design, document(("a", section(f"{name}@2", SETTINGS[name])))
    )

    assert [(i.path, i.code) for i in issues] == [
        ("/sections/a/type", "unknown_block_version")
    ]


def _strip_type(design: str) -> str:
    """``stats_strip`` at the version the design's catalogue states."""
    definition = catalogue(design).get("stats_strip")
    assert definition is not None
    return f"stats_strip@{definition.version}"


@pytest.mark.parametrize("design", DESIGNS)
def test_no_block_offers_more_parts_than_a_save_takes(design, settings):
    """The editor offers up to a block's own limit; a save past the
    platform's is refused, with the merchant's rows in it."""
    assert {
        block["type"]: limit
        for block in payload(design)["blocks"]
        if (limit := block.get("limits", {}).get("maxBlocks") or 0)
        > settings.BUILDER_MAX_BLOCKS_PER_NODE
    } == {}
