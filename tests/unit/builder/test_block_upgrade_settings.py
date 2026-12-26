"""The upgrade steps that change a node's settings, in the shapes no pinned
case reaches.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.block_upgrades import (
    NoUpgradePath,
    upgrade_node,
)
from builder.upgrade_steps import run_steps
from tests.utils.block_upgrades import catalogue


def icon_upgrade(
    node: dict[str, Any], *names: str, version: int = 2
) -> dict[str, Any]:
    """*node* upgraded to its block's *version* in a catalogue that offers the
    icons *names* (its ``icons``, the storefront's ``BUILDER_ICONS``). The
    block states no icon setting: the icons are the catalogue's, as in the
    storefront, whatever the block holds now."""
    name = node["type"].partition("@")[0]
    offered = catalogue(
        icons=[
            {"name": icon, "labels": {"el": icon, "en": icon}} for icon in names
        ],
        **{name: version},
    )
    definition = offered.get(name)
    assert definition is not None
    return upgrade_node(node, definition, "n", offered)


def run(settings: dict[str, Any], *steps: dict[str, Any]) -> dict[str, Any]:
    """*settings* after *steps*."""
    return run_steps({"settings": settings}, steps, "n", ())["settings"]


class TestIconOntoTheList:
    """The icon settings took the storefront's list (``BUILDER_ICONS``): what
    a node saved before writes as is the list's entry, read off the catalogue
    the store is checked against, so this service keeps what the storefront keeps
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
    leaves it with neither, the icon its step names takes their place."""

    def upgraded(self, **settings):
        return icon_upgrade(
            {"type": "trust_badge@1", "settings": settings},
            "i-lucide-shield-check",
            "i-heroicons-truck",
        )["settings"]

    def test_a_badge_whose_only_mark_was_an_icon_off_the_list_takes_the_step_s(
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
    version (``drop``)."""

    steps = tuple(
        {"do": "drop", "at": pointer}
        for pointer in ("/imageUrl", "/images", "/alt", "/nested/key")
    )

    def test_every_named_setting_goes_whatever_its_value_and_the_rest_stays(
        self,
    ):
        settings = {
            "imageUrl": "https://example.com/a.jpg",
            "images": ["https://example.com/1.jpg"],
            "alt": "",
            "nested": {"key": None, "kept": 1},
            "image": 7,
            "heading": "Νέα",
        }

        assert run(settings, *self.steps) == {
            "nested": {"kept": 1},
            "image": 7,
            "heading": "Νέα",
        }

    def test_a_missing_setting_or_a_parent_that_is_no_object_passes(self):
        assert run({"image": 7}, *self.steps) == {"image": 7}
        assert run({"nested": ["key"]}, *self.steps) == {"nested": ["key"]}

    def test_the_settings_it_was_given_are_not_touched(self):
        settings = {"alt": "x", "nested": {"key": "gone", "kept": 1}}

        assert run(settings, *self.steps) == {"nested": {"kept": 1}}
        assert settings == {"alt": "x", "nested": {"key": "gone", "kept": 1}}


class TestAValueUnderAnotherName:
    """A choice whose value was renamed, or lost the value its section draws
    when the setting is left out (``map``)."""

    steps = (
        {"do": "map", "at": "/surface", "values": {"default": None}},
        {
            "do": "map",
            "at": "/products/stock",
            "values": {"any": None, "inStock": "inStockOnly"},
        },
    )

    def test_a_listed_value_is_renamed_or_goes_inside_a_data_setting_too(self):
        assert run(
            {"surface": "default", "products": {"stock": "any", "limit": 8}},
            *self.steps,
        ) == {"products": {"limit": 8}}
        assert run({"products": {"stock": "inStock"}}, *self.steps) == {
            "products": {"stock": "inStockOnly"}
        }

    def test_any_other_value_stays(self):
        settings = {"surface": "muted", "products": {"stock": "inStockOnly"}}

        assert run(settings, *self.steps) == settings

    @pytest.mark.parametrize("value", [None, True, 3, ["any"], {"any": 1}])
    def test_a_value_that_is_no_text_stays(self, value):
        assert run({"surface": value}, *self.steps) == {"surface": value}
        assert run({"products": value}, *self.steps) == {"products": value}


class TestANewName:
    """``rename`` and ``set``, on the values that only look empty."""

    rename = {"do": "rename", "at": "/old", "to": "/new"}

    @pytest.mark.parametrize("value", [False, 0, None, [], {}])
    def test_what_somebody_chose_is_carried_though_it_looks_empty(self, value):
        assert run({"old": value}, self.rename) == {"new": value}
        assert run({"old": "x", "new": value}, self.rename) == {"new": value}

    def test_an_empty_text_holds_nothing(self):
        assert run({"old": "x", "new": ""}, self.rename) == {"new": "x"}
        assert run({"old": "", "new": ""}, self.rename) == {}

    def test_a_value_is_set_only_where_there_is_none(self):
        step = {"do": "set", "at": "/a/b", "value": 3}

        assert run({}, step) == {"a": {"b": 3}}
        assert run({"a": {"b": None}}, step) == {"a": {"b": None}}
        assert run({"a": "text"}, step) == {"a": "text"}

    def test_each_node_gets_its_own_copy_of_what_is_set(self):
        step = {"do": "set", "at": "/posts", "value": {"limit": 10}}

        run({}, step)["posts"]["limit"] = 99

        assert run({}, step) == {"posts": {"limit": 10}}


class TestAStepThisReleaseCannotRun:
    """A newer storefront may state a kind of step this release has not
    learnt, or one with more to say. It is refused, never passed over."""

    @pytest.mark.parametrize(
        ("step", "said"),
        [
            ({"do": "split", "at": "/title"}, "does not know .* 'split'"),
            ({"at": "/title"}, "does not know .* None"),
            ({"do": "drop", "at": "/title", "unless": "/x"}, "'unless'"),
            ({"do": "rename", "at": "/title"}, "says \\['at'\\]"),
        ],
    )
    def test_is_refused(self, step, said):
        with pytest.raises(NoUpgradePath, match=said):
            run({"title": "Νέα"}, step)
