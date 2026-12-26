"""The upgrades that move a node's settings into its static parts, and the
ids those parts take.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.block_upgrades import (
    upgrade_document,
)
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    parse_catalogue,
    static_child_id,
)
from builder.upgrade_steps import run_steps
from builder.validation import NODE_ID
from tests.utils.builder import PAGE_ADDRESS, default_icons


class TestStaticParts:
    """An upgrade that moves settings into a node's static parts
    (``part``), across a stored document and its overlay."""

    @staticmethod
    def parts_catalogue(
        *,
        button_version: int = 1,
        button_translatable: str = "/label",
        button_step: dict[str, Any] | None = None,
    ):
        return parse_catalogue(
            {
                "hash": "h",
                **PAGE_ADDRESS,
                "icons": default_icons(),
                "blocks": [
                    {
                        "type": "showcase",
                        "version": 2,
                        "schema": {"type": "object"},
                        "translatable": ["/heading"],
                        "linkRefs": [],
                        "kinds": ["section"],
                        "static": {"primaryButton": "button"},
                        "upgrade": {
                            "1": [
                                {
                                    "do": "part",
                                    "slot": "primaryButton",
                                    "type": "button@1",
                                    "settings": {"label": "/ctaText"},
                                }
                            ]
                        },
                    },
                    {
                        "type": "button",
                        "version": button_version,
                        "schema": {"type": "object"},
                        "translatable": [button_translatable],
                        "linkRefs": [],
                        "kinds": ["block"],
                        "upgrade": {"1": [button_step]} if button_step else {},
                    },
                ],
            }
        )

    def stored(self, section_id: str = "s"):
        data = {
            "sections": {
                section_id: {
                    "type": "showcase@1",
                    "settings": {"heading": "Νέα", "ctaText": "Αγορά"},
                }
            },
            "order": [section_id],
        }
        i18n = {"en": {section_id: {"/heading": "New", "/ctaText": "Shop"}}}
        return data, i18n

    def test_the_settings_and_their_translations_move_into_the_part(self):
        data, i18n = self.stored()

        upgraded, overlay, moved = upgrade_document(
            "template:home", data, i18n, self.parts_catalogue()
        )

        assert upgraded["sections"]["s"] == {
            "type": "showcase@2",
            "settings": {"heading": "Νέα"},
            "blocks": {
                "s-primaryButton": {
                    "type": "button@1",
                    "settings": {"label": "Αγορά"},
                }
            },
            "blockOrder": ["s-primaryButton"],
        }
        assert overlay == {
            "en": {
                "s": {"/heading": "New"},
                "s-primaryButton": {"/label": "Shop"},
            }
        }
        assert moved == {"showcase@1": 1}

    def test_a_part_an_upgrade_makes_is_brought_to_its_own_version(self):
        data, i18n = self.stored()

        upgraded, _, moved = upgrade_document(
            "template:home",
            data,
            i18n,
            self.parts_catalogue(
                button_version=2,
                button_step={"do": "set", "at": "/size", "value": "md"},
            ),
        )

        part = upgraded["sections"]["s"]["blocks"]["s-primaryButton"]
        assert part == {
            "type": "button@2",
            "settings": {"label": "Αγορά", "size": "md"},
        }
        assert moved == {"showcase@1": 1, "button@1": 1}

    def test_a_translation_follows_the_part_s_own_upgrade(self):
        # button@2 renames the setting the part was made with: the language's
        # text moves with it, read at the part's current version.
        renamed = self.parts_catalogue(
            button_version=2,
            button_translatable="/text",
            button_step={"do": "rename", "at": "/label", "to": "/text"},
        )
        data, i18n = self.stored()

        upgraded, overlay, _ = upgrade_document(
            "template:home",
            data,
            i18n,
            renamed,
        )

        part = upgraded["sections"]["s"]["blocks"]["s-primaryButton"]
        assert part["settings"] == {"text": "Αγορά"}
        assert overlay["en"]["s-primaryButton"] == {"/text": "Shop"}

        # A text that only repeats the draft's stays out: the draft's part
        # is read at /text too.
        _, repeated, _ = upgrade_document(
            "template:home",
            data,
            {"en": {"s": {"/ctaText": "Αγορά"}}},
            renamed,
        )
        assert repeated == {}

    def test_a_section_id_too_long_for_its_slot_names_the_part_by_its_hash(
        self,
    ):
        # The storefront's staticParts.spec.ts holds the same vector.
        section_id = "hero_showcase_" + "x" * 46
        data, i18n = self.stored(section_id)

        upgraded, overlay, _ = upgrade_document(
            "template:home", data, i18n, self.parts_catalogue()
        )

        assert list(upgraded["sections"][section_id]["blocks"]) == [
            "da37972c3984141c_primaryButton"
        ]
        assert static_child_id(section_id, "secondaryButton") == (
            "da37972c3984141c_secondaryButton"
        )
        assert overlay["en"][static_child_id(section_id, "primaryButton")] == {
            "/label": "Shop"
        }


class TestPartsShownBy:
    """A static part with ``shownBy`` is created disabled unless the node's
    setting at that pointer held ``True`` (never truthiness), and that setting
    leaves the node."""

    step = {
        "do": "part",
        "slot": "search",
        "type": "search@1",
        "settings": {"placeholder": "/searchPlaceholder"},
        "shownBy": "/showSearch",
    }

    def _run(self, **settings: Any) -> dict[str, Any]:
        return run_steps(
            {"type": "hero_showcase@2", "settings": settings},
            [self.step],
            "hero",
            (),
        )

    def test_true_keeps_the_part_enabled_and_drops_the_setting(self):
        upgraded = self._run(
            heading="Γεια",
            showSearch=True,
            searchPlaceholder="Αναζήτηση",
        )

        assert upgraded == {
            "type": "hero_showcase@2",
            "settings": {"heading": "Γεια"},
            "blocks": {
                "hero-search": {
                    "type": "search@1",
                    "settings": {"placeholder": "Αναζήτηση"},
                }
            },
            "blockOrder": ["hero-search"],
        }

    @pytest.mark.parametrize(
        "extra",
        [{"showSearch": False}, {}],
        ids=["false", "absent"],
    )
    def test_false_and_absent_disable_the_part_and_drop_the_setting(
        self, extra
    ):
        upgraded = self._run(
            heading="Γεια",
            searchPlaceholder="Αναζήτηση",
            **extra,
        )

        assert upgraded == {
            "type": "hero_showcase@2",
            "settings": {"heading": "Γεια"},
            "blocks": {
                "hero-search": {
                    "type": "search@1",
                    "settings": {"placeholder": "Αναζήτηση"},
                    "disabled": True,
                }
            },
            "blockOrder": ["hero-search"],
        }

    @pytest.mark.parametrize("value", ["yes", 1], ids=["string", "int-one"])
    def test_non_boolean_truthy_value_disables_the_part_and_drops_the_setting(
        self, value
    ):
        upgraded = self._run(
            heading="Γεια",
            showSearch=value,
            searchPlaceholder="Αναζήτηση",
        )

        assert upgraded == {
            "type": "hero_showcase@2",
            "settings": {"heading": "Γεια"},
            "blocks": {
                "hero-search": {
                    "type": "search@1",
                    "settings": {"placeholder": "Αναζήτηση"},
                    "disabled": True,
                }
            },
            "blockOrder": ["hero-search"],
        }


def test_a_parent_named_like_a_hash_never_shares_a_part_with_the_long_id():
    # A 16-hex-digit id is a valid node id; as a parent it must not reach
    # the hashed id the long parent's part takes.
    long_id = "hero_showcase_" + "x" * 46
    named_like_its_hash = "da37972c3984141c"

    assert static_child_id(long_id, "primaryButton") != static_child_id(
        named_like_its_hash, "primaryButton"
    )


class TestStaticChildIdBound:
    """A static child's id keeps its parent's id while ``<parent>-<slot>``
    fits a node id, and takes the parent's hash from one character past."""

    @pytest.mark.parametrize("slot", ["primaryButton", "a", "b" * 27])
    def test_the_plain_id_holds_up_to_the_limit_and_the_hash_past_it(
        self, slot
    ):
        fits = "p" * (NODE_ID_MAX_LENGTH - 1 - len(slot))
        over = fits + "p"

        assert static_child_id(fits, slot) == f"{fits}-{slot}"
        assert len(static_child_id(fits, slot)) == NODE_ID_MAX_LENGTH
        hashed = static_child_id(over, slot)
        assert hashed.endswith(f"_{slot}")
        assert "-" not in hashed
        assert hashed != f"{over}-{slot}"
        assert NODE_ID.match(hashed)

    def test_the_longest_parent_and_slot_still_give_a_valid_id(self):
        child = static_child_id("p" * NODE_ID_MAX_LENGTH, "b" * 27)

        assert NODE_ID.match(child)
