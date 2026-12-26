"""A section's fixed parts, as ``builder.validation`` and the catalogue hold
them.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.stored import Kept
from builder.storefront import STATIC_SLOT, parse_catalogue, static_child_id
from builder.validation import NODE_ID, validate_document
from core.storefront import StorefrontUnavailable
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    default_blocks,
    default_document_kinds,
    default_icons,
    document,
    section,
)
from tests.utils.builder_validation import codes


class TestStaticChildren:
    """A section's fixed parts (``static``): each slot holds one node of its
    block, under the id derived from the section's, hideable, never gone."""

    SHOWCASE = {
        "type": "showcase",
        "version": 1,
        "accepts": [],
        "schema": {"type": "object"},
        "translatable": [],
        "linkRefs": [],
        "kinds": ["section"],
        "static": {"primaryButton": "button", "secondaryButton": "button"},
    }
    BUTTON = {
        "type": "button",
        "version": 1,
        "accepts": [],
        "schema": {
            "type": "object",
            "properties": {"label": {"type": "string", "maxLength": 100}},
            "additionalProperties": False,
        },
        "translatable": ["/label"],
        "linkRefs": [],
        "kinds": ["block"],
    }

    def catalogue(self, *blocks: dict[str, Any]):
        return parse_catalogue(
            {
                "hash": HASH,
                "icons": default_icons(),
                "blocks": [*default_blocks(), *blocks],
                "documentKinds": default_document_kinds(),
                "templates": ["home"],
                **PAGE_ADDRESS,
            }
        )

    def run(self, showcase: dict[str, Any], i18n: Any = None):
        return validate_document(
            key="template:home",
            data=document(("s", showcase)),
            i18n={} if i18n is None else i18n,
            catalogue=self.catalogue(self.SHOWCASE, self.BUTTON),
            feature_on=lambda name: True,
            kept=Kept(),
        )

    @staticmethod
    def showcase(**parts: dict[str, Any]) -> dict[str, Any]:
        return {
            **section("showcase@1"),
            "blocks": {f"s-{slot}": node for slot, node in parts.items()},
            "blockOrder": [f"s-{slot}" for slot in parts],
        }

    def test_a_section_with_every_part_is_valid_and_its_parts_translate(self):
        issues, validated = self.run(
            self.showcase(
                primaryButton=section("button@1", {"label": "Αγόρασε"}),
                secondaryButton=section("button@1"),
            ),
            i18n={"en": {"s-primaryButton": {"/label": "Shop"}}},
        )

        assert issues == []
        assert validated is not None
        assert validated.i18n == {"en": {"s-primaryButton": {"/label": "Shop"}}}

    def test_a_hidden_part_is_still_there(self):
        issues, _ = self.run(
            self.showcase(
                primaryButton=section("button@1", disabled=True),
                secondaryButton=section("button@1"),
            )
        )

        assert issues == []

    @pytest.mark.parametrize(
        "showcase",
        [
            section("showcase@1"),
            {
                **section("showcase@1"),
                "blocks": {"s-primaryButton": section("button@1")},
                "blockOrder": ["s-primaryButton"],
            },
        ],
        ids=["no blocks", "one part"],
    )
    def test_a_part_cannot_be_removed(self, showcase):
        issues, validated = self.run(showcase)

        assert validated is None
        assert {issue.code for issue in issues} == {"static_child_missing"}
        assert {issue.path for issue in issues} == {"/sections/s/blocks"}

    def test_a_part_holds_its_slots_block(self):
        issues, _ = self.run(
            self.showcase(
                primaryButton=section("slide@1"),
                secondaryButton=section("button@1"),
            )
        )

        assert codes(issues) == {
            "/sections/s/blocks/s-primaryButton/type": "static_child_type"
        }

    def test_a_section_without_open_slots_takes_no_other_child(self):
        showcase = self.showcase(
            primaryButton=section("button@1"),
            secondaryButton=section("button@1"),
        )
        showcase["blocks"]["extra"] = section("button@1")
        showcase["blockOrder"].append("extra")

        issues, _ = self.run(showcase)

        assert codes(issues) == {
            "/sections/s/blocks/extra/type": "child_not_allowed"
        }

    def test_a_uuid_parent_and_the_longest_slot_fit_a_node_id(self):
        slot = "a" * 27
        child = static_child_id("0f8fad5b-d9cb-469f-a165-70867728950e", slot)

        assert STATIC_SLOT.match(slot)
        assert NODE_ID.match(child)

    @pytest.mark.parametrize(
        "static",
        [
            {"Primary": "button"},
            {"primary-button": "button"},
            {"primaryButton": "nothing"},
            {"primaryButton": "banner"},
        ],
        ids=["capitalised", "not camelCase", "unknown block", "a section"],
    )
    def test_the_catalogue_refuses_a_slot_no_part_can_fill(self, static):
        with pytest.raises(StorefrontUnavailable):
            self.catalogue({**self.SHOWCASE, "static": static}, self.BUTTON)

    def test_the_catalogue_refuses_a_part_with_parts_of_its_own(self):
        # Its own parts' ids would grow past a node id's 64 characters,
        # and a block that is its own part would nest without end.
        panel = {
            **self.BUTTON,
            "type": "panel",
            "static": {"inner": "button"},
        }
        looped = {**self.BUTTON, "static": {"inner": "button"}}

        with pytest.raises(StorefrontUnavailable):
            self.catalogue(
                {**self.SHOWCASE, "static": {"panel": "panel"}},
                panel,
                self.BUTTON,
            )
        with pytest.raises(StorefrontUnavailable):
            self.catalogue(self.SHOWCASE, looped)

    @pytest.mark.parametrize("max_blocks", [1, 51])
    def test_the_catalogue_refuses_more_parts_than_fit(
        self, settings, max_blocks
    ):
        settings.BUILDER_MAX_BLOCKS_PER_NODE = 1

        with pytest.raises(StorefrontUnavailable):
            self.catalogue(
                {**self.SHOWCASE, "limits": {"maxBlocks": max_blocks}},
                self.BUTTON,
            )

    @pytest.mark.parametrize(
        ("cap", "limits", "children"),
        [
            (50, {"maxBlocks": 3}, 2),
            (50, {"maxBlocks": 2}, 1),
            (3, {"maxBlocks": 50}, 2),
            (3, {}, 2),
        ],
        ids=["block's limit", "no room for one", "platform cap", "no limit"],
    )
    def test_the_catalogue_refuses_a_preset_that_makes_more_than_fit(
        self, settings, cap, limits, children
    ):
        # A node made from a preset holds the preset's children and the
        # block's parts: the same cap holds them together.
        settings.BUILDER_MAX_BLOCKS_PER_NODE = cap
        showcase = {
            **self.SHOWCASE,
            "limits": limits,
            "presets": [
                {"id": "default", "blocks": [{"type": "button"}] * children}
            ],
        }

        with pytest.raises(StorefrontUnavailable):
            self.catalogue(showcase, self.BUTTON)

    @pytest.mark.parametrize(
        ("cap", "limits"),
        [(50, {"maxBlocks": 3}), (3, {"maxBlocks": 50}), (3, {})],
        ids=["block's limit", "platform cap", "no limit"],
    )
    def test_the_catalogue_takes_a_preset_that_just_fits(
        self, settings, cap, limits
    ):
        settings.BUILDER_MAX_BLOCKS_PER_NODE = cap
        showcase = {
            **self.SHOWCASE,
            "limits": limits,
            "presets": [
                {"id": "default", "blocks": [{"type": "button"}]},
                {"id": "bare"},
            ],
        }

        catalogue = self.catalogue(showcase, self.BUTTON)

        assert catalogue.get("showcase").preset_children == {
            "default": 1,
            "bare": 0,
        }

    def test_the_catalogue_reads_the_slots(self):
        catalogue = self.catalogue(self.SHOWCASE, self.BUTTON)

        assert catalogue.get("showcase").static_children == {
            "primaryButton": "button",
            "secondaryButton": "button",
        }
        assert catalogue.get("button").static_children == {}
