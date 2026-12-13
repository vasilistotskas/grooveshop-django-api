"""Open slots (``element_group`` in a section's ``extras`` static part).

Storefront #631 gave ``cta_banner`` (v5) and ``hero_showcase`` (v4) an
``extras`` static part whose block is ``element_group@1``: an open container
that takes up to six elements (``badge``, ``button``, ``separator``, ``alert``,
``avatar``, ``image``) at three levels of nesting (section -> extras ->
element). Held to the pinned real catalogue of every design.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.test import override_settings

from builder.block_upgrades import upgrade_node
from builder.storefront import Catalogue, static_child_id
from builder.validation import validate_document
from tests.utils.builder import document, section
from tests.utils.real_catalogues import DESIGNS, catalogue

#: Sections whose pinned catalogue declares the ``extras`` open slot.
OPEN_SLOT_SECTIONS: tuple[str, ...] = ("cta_banner", "hero_showcase")

#: Valid settings for each of the six elements ``element_group`` allows.
ELEMENT_SETTINGS: dict[str, dict[str, Any]] = {
    "badge": {"label": "Νέο", "color": "success"},
    "button": {"label": "Αγορά", "to": {"route": "/products"}},
    "separator": {"label": "ή"},
    "alert": {"title": "Προσοχή", "description": "Διαβάστε πρώτα"},
    "avatar": {"src": 7, "alt": "Η ομάδα"},
    "image": {"image": 11, "decorative": False},
}

#: A real block of kind ``block`` that ``element_group`` does not allow.
DISALLOWED_CHILD = "search"

#: The section version before ``extras`` was added, with the parts it had.
PRIOR_VERSION: dict[str, tuple[int, tuple[str, ...]]] = {
    "cta_banner": (4, ("primaryButton",)),
    "hero_showcase": (
        3,
        ("primaryButton", "secondaryButton", "image", "search"),
    ),
}

SECTION_CASES = [
    (design, section_type)
    for design in DESIGNS
    for section_type in OPEN_SLOT_SECTIONS
]
SECTION_IDS = [
    f"{design}-{section_type}" for design, section_type in SECTION_CASES
]


def _element(cat: Catalogue, type_name: str, **extra: Any) -> dict[str, Any]:
    definition = cat.get(type_name)
    assert definition is not None
    return section(
        definition.versioned_type,
        dict(ELEMENT_SETTINGS[type_name]),
        **extra,
    )


def _open_slot_section(
    cat: Catalogue,
    section_type: str,
    section_id: str,
    *,
    extras_blocks: dict[str, dict[str, Any]] | None = None,
    omit_slots: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build *section_type* at its current version with every declared static
    part except *omit_slots*, placing *extras_blocks* inside ``extras``."""
    definition = cat.get(section_type)
    assert definition is not None
    blocks: dict[str, dict[str, Any]] = {}
    for slot, part_type in definition.static_children.items():
        if slot in omit_slots:
            continue
        part_def = cat.get(part_type)
        assert part_def is not None
        part_node = section(part_def.versioned_type, {})
        if slot == "extras" and extras_blocks is not None:
            part_node = {
                **part_node,
                "blocks": extras_blocks,
                "blockOrder": list(extras_blocks),
            }
        blocks[static_child_id(section_id, slot)] = part_node
    return section(
        definition.versioned_type,
        {"heading": "Προσφορές"},
        blocks=blocks,
        blockOrder=list(blocks),
    )


def _validate(cat: Catalogue, section_id: str, node: dict[str, Any]):
    return validate_document(
        key="template:home",
        data=document((section_id, node)),
        i18n={},
        catalogue=cat,
        feature_on=lambda name: True,
        kept={},
    )


@pytest.mark.parametrize("design", DESIGNS)
def test_element_group_and_elements_match_the_open_slot_contract(design):
    cat = catalogue(design)
    group = cat.get("element_group")

    assert group is not None
    assert group.version == 1
    assert group.kinds == {"block"}
    assert group.max_blocks == 6
    assert group.children_allowed == frozenset(ELEMENT_SETTINGS)
    assert group.schema["properties"] == {}
    assert group.schema["additionalProperties"] is False
    for name in ELEMENT_SETTINGS:
        element = cat.get(name)
        assert element is not None
        assert not element.children_allowed
        assert not element.static_children


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_extras_accepts_all_six_allowed_element_types(design, section_type):
    cat = catalogue(design)
    extras_blocks = {
        f"el_{name}": _element(cat, name) for name in ELEMENT_SETTINGS
    }
    node = _open_slot_section(
        cat, section_type, "s", extras_blocks=extras_blocks
    )

    issues, validated = _validate(cat, "s", node)

    assert issues == []
    assert validated is not None
    extras_id = static_child_id("s", "extras")
    assert validated.refs == {
        "media": {
            "7": [
                f"/sections/s/blocks/{extras_id}/blocks/el_avatar/settings/src"
            ],
            "11": [
                f"/sections/s/blocks/{extras_id}/blocks/el_image/settings/image"
            ],
        }
    }


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_extras_refuses_a_seventh_element(design, section_type):
    cat = catalogue(design)
    extras_blocks = {f"b{index}": _element(cat, "badge") for index in range(7)}
    node = _open_slot_section(
        cat, section_type, "s", extras_blocks=extras_blocks
    )

    issues, validated = _validate(cat, "s", node)

    extras_id = static_child_id("s", "extras")
    assert validated is None
    assert [(i.path, i.code) for i in issues] == [
        (f"/sections/s/blocks/{extras_id}/blocks", "too_many_blocks")
    ]


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_extras_refuses_a_block_outside_its_allowed_children(
    design, section_type
):
    cat = catalogue(design)
    disallowed = cat.get(DISALLOWED_CHILD)
    assert disallowed is not None
    extras_blocks = {"wrong": section(disallowed.versioned_type, {})}
    node = _open_slot_section(
        cat, section_type, "s", extras_blocks=extras_blocks
    )

    issues, validated = _validate(cat, "s", node)

    extras_id = static_child_id("s", "extras")
    assert validated is None
    assert [(i.path, i.code) for i in issues] == [
        (
            f"/sections/s/blocks/{extras_id}/blocks/wrong/type",
            "child_not_allowed",
        )
    ]


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_an_element_inside_extras_cannot_hold_children(design, section_type):
    cat = catalogue(design)
    nested = _element(
        cat,
        "badge",
        blocks={"deep": _element(cat, "badge")},
        blockOrder=["deep"],
    )
    node = _open_slot_section(
        cat, section_type, "s", extras_blocks={"el": nested}
    )

    issues, validated = _validate(cat, "s", node)

    extras_id = static_child_id("s", "extras")
    assert validated is None
    assert [(i.path, i.code) for i in issues] == [
        (
            f"/sections/s/blocks/{extras_id}/blocks/el/blocks",
            "max_depth_exceeded",
        )
    ]

    # Even with a higher depth ceiling, elements declare no allowed children.
    with override_settings(BUILDER_MAX_DEPTH=4):
        deeper_issues, deeper_validated = _validate(cat, "s", node)

    assert deeper_validated is None
    assert [(i.path, i.code) for i in deeper_issues] == [
        (
            f"/sections/s/blocks/{extras_id}/blocks/el/blocks/deep/type",
            "child_not_allowed",
        )
    ]


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_a_section_missing_its_extras_part_is_refused(design, section_type):
    cat = catalogue(design)
    node = _open_slot_section(
        cat, section_type, "s", omit_slots=frozenset({"extras"})
    )

    issues, validated = _validate(cat, "s", node)

    assert validated is None
    assert [(i.path, i.code) for i in issues] == [
        ("/sections/s/blocks", "static_child_missing")
    ]


@pytest.mark.parametrize(
    ("design", "section_type"), SECTION_CASES, ids=SECTION_IDS
)
def test_upgrading_from_the_prior_version_appends_an_empty_enabled_extras_part(
    design, section_type
):
    cat = catalogue(design)
    definition = cat.get(section_type)
    assert definition is not None
    prior_version, prior_slots = PRIOR_VERSION[section_type]
    node_id = "hero" if section_type == "hero_showcase" else "ask"
    prior_blocks: dict[str, dict[str, Any]] = {}
    for slot in prior_slots:
        part_def = cat.get(definition.static_children[slot])
        assert part_def is not None
        part_node = section(part_def.versioned_type, {})
        if slot == "search":
            part_node["disabled"] = True
        prior_blocks[static_child_id(node_id, slot)] = part_node
    prior_order = list(prior_blocks)
    before = section(
        f"{section_type}@{prior_version}",
        {"heading": "Καλώς ήρθατε"},
        blocks=prior_blocks,
        blockOrder=prior_order,
    )

    upgraded = upgrade_node(before, definition, node_id, cat)

    extras_id = static_child_id(node_id, "extras")
    assert upgraded["type"] == definition.versioned_type
    assert upgraded["blocks"][extras_id] == {
        "type": "element_group@1",
        "settings": {},
    }
    assert "disabled" not in upgraded["blocks"][extras_id]
    assert upgraded["blockOrder"] == [*prior_order, extras_id]

    issues, validated = _validate(cat, node_id, upgraded)
    assert issues == []
    assert validated is not None
