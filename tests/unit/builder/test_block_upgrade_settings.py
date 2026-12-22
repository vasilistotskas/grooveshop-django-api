"""The upgrade steps that change a node's settings, in the shapes no pinned
case reaches.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.block_upgrades import (
    UPGRADES,
    NoUpgradePath,
    SchemaUpgrade,
    _leave_out,
    _leave_out_defaults,
    upgrade_node,
)
from builder.storefront import (
    parse_catalogue,
)
from tests.utils.builder import PAGE_ADDRESS


def icon_upgrade(
    node: dict[str, Any],
    *names: str,
    version: int = 2,
    presets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """*node* upgraded to its block's *version* in a catalogue that offers the
    icons *names* (its ``icons``, the storefront's ``BUILDER_ICONS``) and
    gives the block the *presets*. The block states no icon setting: the
    icons are the catalogue's, as in the storefront, whatever the block holds
    now."""
    name = node["type"].partition("@")[0]
    offered = parse_catalogue(
        {
            "hash": "h",
            **PAGE_ADDRESS,
            "icons": [
                {"name": icon, "labels": {"el": icon, "en": icon}}
                for icon in names
            ],
            "blocks": [
                {
                    "type": name,
                    "version": version,
                    "schema": {
                        "type": "object",
                        "properties": {"label": {"type": "string"}},
                    },
                    "translatable": [],
                    "linkRefs": [],
                    "kinds": ["block"],
                    "presets": presets or [],
                }
            ],
        }
    )
    return upgrade_node(node, offered.get(name), "n", offered)


class TestIconOntoTheList:
    """The icon settings took the storefront's list (``BUILDER_ICONS``): what
    a node saved before writes as is the list's entry, read off the catalogue
    the store is checked against, so the port keeps what the storefront keeps
    however the list grows."""

    def node(self, **settings):
        return {
            "type": "nav_link@1",
            "settings": {"label": "Βοήθεια", **settings},
        }

    @pytest.mark.parametrize(
        ("saved", "entry"),
        [
            ("i-lucide-shield", "i-lucide-shield"),
            ("i-lucide:shield", "i-lucide-shield"),
            ("i-fa6-solid:shield", "i-fa6-solid-shield"),
        ],
    )
    def test_a_saved_icon_is_written_as_its_entry(self, saved, entry):
        upgraded = icon_upgrade(
            self.node(icon=saved), "i-lucide-shield", "i-fa6-solid-shield"
        )

        assert upgraded == {
            "type": "nav_link@2",
            "settings": {"label": "Βοήθεια", "icon": entry},
        }

    def test_an_icon_the_list_does_not_hold_is_left_out(self):
        upgraded = icon_upgrade(
            self.node(icon="i-lucide-star"), "i-lucide-shield"
        )

        assert upgraded["settings"] == {"label": "Βοήθεια"}

    def test_a_node_without_an_icon_is_only_renumbered(self):
        upgraded = icon_upgrade(self.node(), "i-lucide-shield")

        assert upgraded == {
            "type": "nav_link@2",
            "settings": {"label": "Βοήθεια"},
        }

    def test_an_icon_added_to_the_list_later_is_kept(self):
        upgraded = icon_upgrade(
            self.node(icon="i-lucide-star"), "i-lucide-shield", "i-lucide-star"
        )

        assert upgraded["settings"]["icon"] == "i-lucide-star"

    def test_a_catalogue_that_lists_no_icons_is_refused_rather_than_guessed_at(
        self,
    ):
        with pytest.raises(NoUpgradePath, match="lists no icons"):
            icon_upgrade(self.node(icon="i-lucide-shield"))

    @pytest.mark.parametrize(
        "name",
        [
            "blog_posts_grid",
            "feature_item",
            "footer_column",
            "nav_link",
            "timeline_entry",
            "trust_badge",
        ],
    )
    def test_every_block_with_an_icon_setting_takes_the_step(self, name):
        steps = UPGRADES[name].values()

        assert any(isinstance(step, SchemaUpgrade) for step in steps)


class TestNavLinkOntoTheOneLink:
    """The storefront's cases are in the pinned ``upgrade-cases.json``; this
    holds what they do not name: a node that names several targets takes the
    first, in the storefront's order."""

    def test_a_page_wins_over_the_other_targets_as_in_the_storefront(self):
        upgraded = icon_upgrade(
            {
                "type": "nav_link@2",
                "settings": {
                    "page": "about",
                    "route": "/",
                    "href": "https://x",
                },
            },
            version=3,
        )

        assert upgraded["settings"] == {
            "to": {"ref": {"kind": "page", "id": "about"}}
        }


class TestTrustBadgeKeepsAMark:
    """A trust badge needs a mark (an image or an icon): when an upgrade
    leaves it with neither, its preset icon takes its place."""

    presets = [
        {
            "id": "default",
            "settings": {"kind": "custom", "icon": "i-lucide-shield-check"},
        }
    ]

    def test_the_kept_mark_is_the_default_preset_s_icon_the_catalogue_states(
        self,
    ):
        upgraded = icon_upgrade(
            {"type": "trust_badge@1", "settings": {"icon": "i-lucide-star"}},
            "i-heroicons-truck",
            "i-lucide-shield",
            presets=[
                {"id": "default", "settings": {"icon": "i-lucide-shield"}}
            ],
        )

        assert upgraded["settings"] == {"icon": "i-lucide-shield"}

    def test_a_default_preset_without_an_icon_is_refused_not_guessed_at(self):
        with pytest.raises(NoUpgradePath, match="names no icon"):
            icon_upgrade(
                {
                    "type": "trust_badge@1",
                    "settings": {"icon": "i-lucide-star"},
                },
                "i-heroicons-truck",
            )

    def upgraded(self, **settings):
        return icon_upgrade(
            {"type": "trust_badge@1", "settings": settings},
            "i-lucide-shield-check",
            "i-heroicons-truck",
            presets=self.presets,
        )["settings"]

    def test_a_badge_whose_only_mark_was_an_icon_off_the_list_takes_its_preset(
        self,
    ):
        assert self.upgraded(
            kind="custom", label="Εγγύηση", icon="i-lucide-star"
        ) == {
            "kind": "custom",
            "label": "Εγγύηση",
            "icon": "i-lucide-shield-check",
        }

    def test_a_badge_with_a_logo_only_loses_the_icon_off_the_list(self):
        assert self.upgraded(
            kind="payment",
            label="Visa",
            image=7,
            icon="i-lucide-star",
        ) == {
            "kind": "payment",
            "label": "Visa",
            "image": 7,
        }

    def test_a_badge_with_no_mark_before_the_step_is_left_alone(self):
        assert self.upgraded(kind="custom", label="Εγγύηση") == {
            "kind": "custom",
            "label": "Εγγύηση",
        }

    def test_a_listed_icon_stays(self):
        assert self.upgraded(
            kind="shipping", label="ACS", icon="i-heroicons-truck"
        ) == {
            "kind": "shipping",
            "label": "ACS",
            "icon": "i-heroicons-truck",
        }


class TestLeavingOut:
    """A setting taken out of a block leaves stored documents through its next
    version; shapes no real block's case reaches, as the storefront's
    ``defaultUpgrades.spec.ts`` runs them."""

    upgrade = staticmethod(
        _leave_out("/imageUrl", "/images", "/alt", "/nested/key")
    )

    def test_every_named_setting_goes_whatever_its_value_and_the_rest_stays(
        self,
    ):
        settings = {
            "imageUrl": "https://example.com/a.jpg",
            "images": ["https://example.com/1.jpg"],
            "alt": "",
            "nested": {"key": "gone", "kept": 1},
            "image": 7,
            "heading": "Νέα",
        }

        assert self.upgrade(settings) == {
            "nested": {"kept": 1},
            "image": 7,
            "heading": "Νέα",
        }

    def test_a_missing_setting_or_a_parent_that_is_no_object_passes(self):
        assert self.upgrade({"image": 7}) == {"image": 7}
        assert self.upgrade({"nested": ["key"]}) == {"nested": ["key"]}

    def test_the_settings_it_was_given_are_not_touched(self):
        settings = {
            "imageUrl": "https://example.com/a.jpg",
            "nested": {"key": "gone", "kept": 1},
        }

        assert self.upgrade(settings) == {"nested": {"kept": 1}}
        assert settings == {
            "imageUrl": "https://example.com/a.jpg",
            "nested": {"key": "gone", "kept": 1},
        }


class TestLeavingOutDefaults:
    """A choice lost the value its section draws when the setting is left
    out; the shapes no real block's case reaches, as the storefront's
    ``defaultUpgrades.spec.ts`` runs them."""

    upgrade = staticmethod(
        _leave_out_defaults({"/surface": "default", "/products/stock": "any"})
    )

    def test_a_default_goes_at_the_top_and_inside_a_data_setting(self):
        settings = {
            "surface": "default",
            "heading": "Νέα",
            "products": {"mode": "filter", "stock": "any", "limit": 8},
        }

        assert self.upgrade(settings) == {
            "heading": "Νέα",
            "products": {"mode": "filter", "limit": 8},
        }

    def test_any_other_value_stays(self):
        settings = {
            "surface": "muted",
            "products": {"mode": "filter", "stock": "inStockOnly"},
        }

        assert self.upgrade(settings) == settings

    def test_a_missing_setting_or_a_parent_that_is_no_object_passes(self):
        assert self.upgrade({}) == {}
        assert self.upgrade({"products": ["any"]}) == {"products": ["any"]}

    def test_the_settings_it_was_given_are_not_touched(self):
        settings = {"surface": "default", "products": {"stock": "any"}}

        assert self.upgrade(settings) == {"products": {}}
        assert settings == {"surface": "default", "products": {"stock": "any"}}

    def test_every_value_that_draws_the_default_goes(self):
        upgrade = _leave_out_defaults({"/layout": ("tiles", "grid")})

        assert upgrade({"layout": "tiles"}) == {}
        assert upgrade({"layout": "grid"}) == {}
        assert upgrade({"layout": "slider"}) == {"layout": "slider"}
