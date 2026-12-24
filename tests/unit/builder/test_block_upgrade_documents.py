"""Upgrading a whole stored document and its language overlays."""

from __future__ import annotations

from typing import Any

from builder.block_upgrades import (
    upgrade_document,
)
from tests.utils.block_upgrades import catalogue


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
            "template:home", data, {}, catalogue(hero_carousel=1, hero_slide=2)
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
            "template:home", data, {}, catalogue(offers_preview=2, hero_slide=2)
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

        upgrade_document("template:home", data, {}, catalogue(offers_preview=2))

        assert data["sections"]["a"]["type"] == "offers_preview@1"

    def test_a_block_the_catalogue_does_not_list_stays_for_the_validation(self):
        data = {
            "sections": {"a": {"type": "gone@1", "settings": {}}},
            "order": ["a"],
        }

        upgraded, _, moved = upgrade_document(
            "template:home", data, {}, catalogue(offers_preview=2)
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
        return upgrade_document("template:home", data, i18n, block)[1]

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
