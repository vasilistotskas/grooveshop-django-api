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
    PartsUpgrade,
    SchemaUpgrade,
    UpgradePart,
    _leave_out,
    _leave_out_defaults,
    upgrade_document,
    upgrade_node,
    upgrade_translations,
)
from builder.published import localised
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    parse_catalogue,
    static_child_id,
)
from builder.validation import NODE_ID, validate_document
from tests.utils.builder import PAGE_ADDRESS, default_icons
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


def catalogue(*, translatable: tuple[str, ...] = (), **versions: int):
    return parse_catalogue(
        {
            "hash": "h",
            **PAGE_ADDRESS,
            "icons": default_icons(),
            "blocks": [
                {
                    "type": name,
                    "version": version,
                    "schema": {"type": "object"},
                    "translatable": list(translatable),
                    "linkRefs": [],
                    "kinds": ["section"],
                }
                for name, version in versions.items()
            ],
        }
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


#: The steps whose cases are not in the pinned ``upgrade-cases.json`` yet: the
#: catalogue still states these blocks at the version before, and the storefront's
#: cases are held in ``NEXT_VERSION_CASES`` until the next sync moves them.
PENDING_CASES = {("footer_column", 2), ("nav_link", 2)}


def _steps_a_case_runs() -> set[tuple[str, int]]:
    """``(block, version)`` of every step some pinned case runs through: from
    the version a case starts at up to the one before it ends."""
    ran: set[tuple[str, int]] = set()
    for case in CASES:
        name, _, before = case["before"]["type"].partition("@")
        after = int(case["after"]["type"].partition("@")[2])
        ran |= {(name, version) for version in range(int(before), after)}
    return ran


def test_every_upgrade_here_has_a_case():
    steps = {
        (name, version) for name, held in UPGRADES.items() for version in held
    }

    assert steps - PENDING_CASES <= _steps_a_case_runs()


def test_a_step_whose_case_arrived_is_no_longer_pending():
    steps = {
        (name, version) for name, held in UPGRADES.items() for version in held
    }

    assert PENDING_CASES <= steps
    assert not PENDING_CASES & _steps_a_case_runs()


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


class TestDocument:
    def test_a_child_is_upgraded_inside_a_parent_that_is_not(self):
        data = {
            "sections": {
                "a": {
                    "type": "hero_carousel@1",
                    "settings": {},
                    "blocks": {
                        "b": {
                            "type": "hero_slide@1",
                            "settings": {"productId": 7},
                        }
                    },
                    "blockOrder": ["b"],
                }
            },
            "order": ["a"],
        }

        upgraded, _, moved = upgrade_document(
            data, {}, catalogue(hero_carousel=1, hero_slide=2)
        )

        child = upgraded["sections"]["a"]["blocks"]["b"]
        assert child == {"type": "hero_slide@2", "settings": {"product": 7}}
        assert upgraded["sections"]["a"]["type"] == "hero_carousel@1"
        assert moved == {"hero_slide@1": 1}

    def test_a_child_is_upgraded_inside_a_parent_that_is_too(self):
        data = {
            "sections": {
                "a": {
                    "type": "offers_preview@1",
                    "settings": {},
                    "blocks": {
                        "b": {"type": "hero_slide@1", "settings": {}},
                    },
                }
            },
            "order": ["a"],
        }

        upgraded, _, moved = upgrade_document(
            data, {}, catalogue(offers_preview=2, hero_slide=2)
        )

        section = upgraded["sections"]["a"]
        assert section["type"] == "offers_preview@2"
        assert section["blocks"]["b"]["type"] == "hero_slide@2"
        assert moved == {"offers_preview@1": 1, "hero_slide@1": 1}

    def test_the_document_it_was_given_is_not_touched(self):
        data = {
            "sections": {"a": {"type": "offers_preview@1", "settings": {}}},
            "order": ["a"],
        }

        upgrade_document(data, {}, catalogue(offers_preview=2))

        assert data["sections"]["a"]["type"] == "offers_preview@1"

    def test_a_block_the_catalogue_does_not_list_stays_for_the_validation(self):
        data = {
            "sections": {"a": {"type": "gone@1", "settings": {}}},
            "order": ["a"],
        }

        upgraded, _, moved = upgrade_document(
            data, {}, catalogue(offers_preview=2)
        )

        assert upgraded == data
        assert not moved


class TestOverlay:
    @staticmethod
    def upgraded(i18n: dict[str, Any]) -> dict[str, Any]:
        data = {
            "sections": {
                "old": {
                    "type": "testimonials@1",
                    "settings": {"title": "Τίτλος"},
                    "blocks": {
                        "child": {
                            "type": "testimonials@1",
                            "settings": {"title": "Παιδί"},
                        }
                    },
                    "blockOrder": ["child"],
                },
                "new": {
                    "type": "testimonials@2",
                    "settings": {"heading": "Νέο"},
                },
            },
            "order": ["old", "new"],
        }
        block = catalogue(translatable=("/heading",), testimonials=2)
        return upgrade_document(data, i18n, block)[1]

    def test_each_language_moves_with_its_node_at_every_depth(self):
        assert self.upgraded(
            {
                "en": {"old": {"/title": "Title"}, "child": {"/title": "Kid"}},
                "de": {"old": {"/title": "Titel"}},
            }
        ) == {
            "en": {"old": {"/heading": "Title"}, "child": {"/heading": "Kid"}},
            "de": {"old": {"/heading": "Titel"}},
        }

    def test_what_is_not_a_moved_node_stays_as_it_was(self):
        i18n = {
            "en": {
                "new": {"/heading": "New", "/stale": "kept"},
                "@document": {"/seoTitle": "Home"},
                "gone": {"/title": "Gone"},
            }
        }

        assert self.upgraded(i18n) == i18n

    def test_a_node_and_a_language_left_with_nothing_go(self):
        assert self.upgraded({"en": {"old": {"/dropped": "x"}}}) == {}
        assert self.upgraded(
            {"en": {"old": {"/dropped": "x"}, "new": {"/heading": "New"}}}
        ) == {"en": {"new": {"/heading": "New"}}}

    def test_the_overlay_it_was_given_is_not_touched(self):
        i18n = {"en": {"old": {"/title": "Title"}, "new": {"/heading": "New"}}}

        result = self.upgraded(i18n)
        result["en"]["new"]["/heading"] = "Changed"

        assert i18n == {
            "en": {"old": {"/title": "Title"}, "new": {"/heading": "New"}}
        }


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


#: The storefront's cases for the steps that precede its release of the new
#: block versions (``test/fixtures/builder/upgrade-cases.json`` on its
#: ``feat/588-link-product-category`` and ``fix/622-settings-every-design``).
#: The pinned copy carries them once the catalogue states those versions.
NEXT_VERSION_CASES = [
    pytest.param(
        {
            "label": "Βοήθεια",
            "route": "/contact",
            "icon": "i-heroicons:chat-bubble-left-right",
        },
        1,
        {
            "label": "Βοήθεια",
            "icon": "i-heroicons-chat-bubble-left-right",
            "to": {"route": "/contact"},
        },
        id="a saved icon becomes its entry, and the route becomes the link",
    ),
    pytest.param(
        {"label": "Σχετικά", "page": "about"},
        2,
        {"label": "Σχετικά", "to": {"ref": {"kind": "page", "id": "about"}}},
        id="a page type becomes the link to that page",
    ),
    pytest.param(
        {"label": "Όροι", "contentPage": "terms"},
        2,
        {
            "label": "Όροι",
            "to": {"ref": {"kind": "contentPage", "id": "terms"}},
        },
        id="a content page becomes the link to that content page",
    ),
    pytest.param(
        {"label": "Προϊόντα", "icon": "i-lucide-shield", "route": "/products"},
        2,
        {
            "label": "Προϊόντα",
            "icon": "i-lucide-shield",
            "to": {"route": "/products"},
        },
        id="a route stays the route",
    ),
    pytest.param(
        {"label": "Χωρίς στόχο"},
        2,
        {"label": "Χωρίς στόχο"},
        id="a node with no target stays without one, for the block to refuse",
    ),
    pytest.param(
        {"label": "Blog", "href": "https://blog.example.com"},
        2,
        {"label": "Blog", "to": {"href": "https://blog.example.com"}},
        id="an external address stays the address",
    ),
]


class TestNavLinkOntoTheOneLink:
    """A menu link names its target by ``to`` (the builder's one link
    setting), so a menu can link a product or a category as any link can."""

    @pytest.mark.parametrize(("before", "version", "after"), NEXT_VERSION_CASES)
    def test_a_node_upgrades_as_the_storefront_upgrades_it(
        self, before, version, after
    ):
        upgraded = icon_upgrade(
            {"type": f"nav_link@{version}", "settings": before},
            "i-heroicons-chat-bubble-left-right",
            "i-lucide-shield",
            version=3,
        )

        assert upgraded == {"type": "nav_link@3", "settings": after}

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


class TestFooterColumnLeavesTheIcon:
    """No design draws a footer column's icon: the setting leaves the block.
    The storefront's three cases, as it holds them."""

    @pytest.mark.parametrize(
        ("version", "settings", "after"),
        [
            pytest.param(
                1,
                {"label": "Βοήθεια", "icon": "i-lucide-star"},
                {"label": "Βοήθεια"},
                id="an icon the list does not hold is left out",
            ),
            pytest.param(
                1,
                {"label": "Βοήθεια", "icon": "i-lucide-zap"},
                {"label": "Βοήθεια"},
                id="an icon on the list leaves with the setting no design draws",
            ),
            pytest.param(
                2,
                {
                    "label": "Βοήθεια",
                    "icon": "i-heroicons-lifebuoy",
                    "showsMerchantIdentity": True,
                },
                {"label": "Βοήθεια", "showsMerchantIdentity": True},
                id="a copy at version 2 loses its icon and keeps the rest",
            ),
        ],
    )
    def test_the_icon_goes_and_the_rest_stays(self, version, settings, after):
        # The block at version 3 has no icon setting: the list the step reads
        # is the catalogue's, as in the storefront.
        upgraded = icon_upgrade(
            {"type": f"footer_column@{version}", "settings": settings},
            "i-lucide-zap",
            "i-heroicons-lifebuoy",
            version=3,
        )

        assert upgraded == {"type": "footer_column@3", "settings": after}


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


class TestStaticParts:
    """An upgrade that moves settings into a node's static parts
    (``PartsUpgrade``), across a stored document and its overlay."""

    @staticmethod
    def parts_catalogue(
        *, button_version: int = 1, button_translatable: str = "/label"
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
                    },
                    {
                        "type": "button",
                        "version": button_version,
                        "schema": {"type": "object"},
                        "translatable": [button_translatable],
                        "linkRefs": [],
                        "kinds": ["block"],
                    },
                ],
            }
        )

    @pytest.fixture(autouse=True)
    def _steps(self, monkeypatch):
        monkeypatch.setitem(
            UPGRADES,
            "showcase",
            {
                1: PartsUpgrade(
                    {
                        "primaryButton": UpgradePart(
                            "button@1", {"label": "/ctaText"}
                        )
                    }
                )
            },
        )
        monkeypatch.setitem(
            UPGRADES, "button", {1: lambda settings: {**settings, "v": 2}}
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
            data, i18n, self.parts_catalogue()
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
            data, i18n, self.parts_catalogue(button_version=2)
        )

        part = upgraded["sections"]["s"]["blocks"]["s-primaryButton"]
        assert part == {
            "type": "button@2",
            "settings": {"label": "Αγορά", "v": 2},
        }
        assert moved == {"showcase@1": 1, "button@1": 1}

    def test_a_translation_follows_the_part_s_own_upgrade(self, monkeypatch):
        # button@2 renames the setting the part was made with: the language's
        # text moves with it, read at the part's current version.
        monkeypatch.setitem(
            UPGRADES,
            "button",
            {1: lambda settings: {"text": settings["label"]}},
        )
        data, i18n = self.stored()

        upgraded, overlay, _ = upgrade_document(
            data,
            i18n,
            self.parts_catalogue(button_version=2, button_translatable="/text"),
        )

        part = upgraded["sections"]["s"]["blocks"]["s-primaryButton"]
        assert part["settings"] == {"text": "Αγορά"}
        assert overlay["en"]["s-primaryButton"] == {"/text": "Shop"}

        # A text that only repeats the draft's stays out: the draft's part
        # is read at /text too.
        _, repeated, _ = upgrade_document(
            data,
            {"en": {"s": {"/ctaText": "Αγορά"}}},
            self.parts_catalogue(button_version=2, button_translatable="/text"),
        )
        assert repeated == {}

    def test_a_section_id_too_long_for_its_slot_names_the_part_by_its_hash(
        self,
    ):
        # The storefront's staticParts.spec.ts holds the same vector.
        section_id = "hero_showcase_" + "x" * 46
        data, i18n = self.stored(section_id)

        upgraded, overlay, _ = upgrade_document(
            data, i18n, self.parts_catalogue()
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
    """A static part with ``shown_by`` is created disabled unless the node's
    setting at that pointer held ``True`` (never truthiness), and that setting
    leaves the node."""

    step = PartsUpgrade(
        {
            "search": UpgradePart(
                "search@1",
                {"placeholder": "/searchPlaceholder"},
                shown_by="/showSearch",
            )
        }
    )

    def _run(self, **settings: Any) -> dict[str, Any]:
        return self.step.run(
            {"type": "hero_showcase@2", "settings": settings}, "hero"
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


#: A UUID, the longest id, the storefront's shared vector, and the two
#: lengths where one slot's id stays plain and the other's is hashed.
HERO_IDS = [
    "0f8fad5b-d9cb-469f-a165-70867728950e",
    "h" * NODE_ID_MAX_LENGTH,
    "hero_showcase_" + "x" * 46,
    "a" * 49,
    "a" * 50,
]


@pytest.mark.parametrize("section_id", HERO_IDS)
@pytest.mark.parametrize(
    "design",
    [d for d in DESIGNS if real_catalogue(d).get("hero_showcase") is not None],
)
def test_a_stored_hero_upgrades_into_a_document_its_catalogue_accepts(
    design, section_id
):
    catalogue = real_catalogue(design)
    data = {
        "sections": {
            section_id: {
                "type": "hero_showcase@1",
                "settings": {
                    "heading": "Γεια",
                    "ctaText": "Αγορά",
                    "ctaLink": {"route": "/products"},
                    "secondaryCtaText": "Προσφορές",
                    "secondaryCtaLink": {"href": "https://example.com"},
                },
            }
        },
        "order": [section_id],
    }
    i18n = {
        "en": {
            section_id: {
                "/heading": "Hi",
                "/ctaText": "Shop",
                "/secondaryCtaText": "Offers",
            }
        }
    }

    upgraded, overlay, _ = upgrade_document(data, i18n, catalogue)
    issues, _ = validate_document(
        key="template:home",
        data=upgraded,
        i18n=overlay,
        catalogue=catalogue,
        feature_on=lambda name: True,
        kept={},
    )

    assert issues == []
    primary = static_child_id(section_id, "primaryButton")
    secondary = static_child_id(section_id, "secondaryButton")
    assert overlay == {
        "en": {
            section_id: {"/heading": "Hi"},
            primary: {"/label": "Shop"},
            secondary: {"/label": "Offers"},
        }
    }
