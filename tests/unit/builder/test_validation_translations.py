"""What ``builder.validation`` accepts in a language overlay and in the
document's own root settings.
"""

from __future__ import annotations

import pytest

from builder.stored import Kept
from builder.storefront import parse_catalogue
from builder.validation import validate_document
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    default_blocks,
    default_document_kinds,
    default_icons,
    document,
    hero,
    section,
)
from tests.utils.builder_validation import codes, run


class TestTranslations:
    def test_a_translatable_setting_can_be_overlaid_per_language(self):
        issues, validated = run(
            document(("a", hero("Καλώς")), ("b", hero("Hi"))),
            i18n={"en": {"a": {"/title": "Welcome"}}},
        )

        assert issues == []
        assert validated is not None
        assert validated.i18n == {"en": {"a": {"/title": "Welcome"}}}

    @pytest.mark.parametrize(
        ("i18n", "path", "code"),
        [
            ({"fr": {}}, "/i18n/fr", "unknown_locale"),
            ({"el": {}}, "/i18n/el", "unknown_locale"),
            ({"en": {"zzz": {}}}, "/i18n/en/zzz", "unknown_node"),
            (
                {"en": {"a": {"/productId": 3}}},
                "/i18n/en/a/productId",
                "untranslatable_setting",
            ),
            (
                {"en": {"a": {"/title": "x" * 101}}},
                "/i18n/en/a/title",
                "invalid_settings",
            ),
            ({"en": []}, "/i18n/en", "invalid_i18n"),
            ([], "/i18n", "invalid_i18n"),
        ],
    )
    def test_an_overlay_is_held_to_the_same_rules(self, i18n, path, code):
        issues, _ = run(document(("a", hero("t"))), i18n=i18n)

        assert codes(issues)[path] == code

    def test_translated_rich_text_is_sanitised(self):
        issues, validated = run(
            document(("a", hero("t", body="<p>ελ</p>"))),
            i18n={"en": {"a": {"/body": "<p onclick='x()'>en</p>"}}},
        )

        assert issues == []
        assert validated is not None
        assert validated.i18n["en"]["a"]["/body"] == "<p>en</p>"


class TestDocumentRootSettings:
    def doc(self, **root):
        return {**document(("a", hero())), "settings": root}

    def test_a_page_may_carry_seo_fields_and_they_are_translatable(self):
        issues, validated = run(
            self.doc(seoTitle="Home", seoDescription="Welcome"),
            i18n={"en": {"@document": {"/seoTitle": "Home page"}}},
        )

        assert issues == []
        assert validated is not None
        assert validated.data["settings"]["seoTitle"] == "Home"
        assert validated.i18n["en"]["@document"] == {"/seoTitle": "Home page"}

    def test_settings_are_optional(self):
        assert run(document(("a", hero())))[0] == []

    @pytest.mark.parametrize(
        ("root", "path", "code"),
        [
            ({"seoTitle": "x" * 71}, "/settings/seoTitle", "invalid_settings"),
            ({"other": 1}, "/settings", "invalid_settings"),
            ("nope", "/settings", "invalid_document"),
        ],
    )
    def test_they_are_held_to_the_catalogues_schema(self, root, path, code):
        data = {**document(("a", hero())), "settings": root}

        issues, _ = run(data)

        assert codes(issues)[path] == code

    def test_a_kind_the_catalogue_gives_no_root_gets_none(self):
        issues, _ = run(
            {
                **document(("a", section("announcement@1", {"text": "x"}))),
                "settings": {},
            },
            key="group:header",
        )

        assert codes(issues) == {"/settings": "document_settings_not_allowed"}

    def test_a_root_setting_is_translated_before_the_default_language_has_one(
        self,
    ):
        # The editor drops an empty ``settings``; the English title may
        # still come first.
        issues, _ = run(
            document(("a", hero())),
            i18n={"en": {"@document": {"/seoTitle": "x"}}},
        )

        assert codes(issues) == {}

    def test_that_translation_is_checked_like_the_default(self):
        issues, _ = run(
            document(("a", hero())),
            i18n={"en": {"@document": {"/seoTitle": "x" * 71}}},
        )

        assert codes(issues) == {
            "/i18n/en/@document/seoTitle": "invalid_settings"
        }

    def test_that_translation_answers_to_the_whole_root_schema(self):
        # It is the language's whole root: a key the schema requires must
        # be there, as it must in a draft whose ``settings`` is empty.
        kinds = default_document_kinds()
        kinds["template"] = {
            **kinds["template"],
            "schema": {
                **kinds["template"]["schema"],
                "required": ["seoDescription"],
            },
        }
        catalogue = parse_catalogue(
            {
                "hash": HASH,
                "icons": default_icons(),
                "blocks": default_blocks(),
                "documentKinds": kinds,
                "templates": ["home"],
                **PAGE_ADDRESS,
            }
        )

        issues, _ = validate_document(
            key="template:home",
            data=document(("a", hero())),
            i18n={"en": {"@document": {"/seoTitle": "x"}}},
            catalogue=catalogue,
            feature_on=lambda name: True,
            kept=Kept(),
        )

        assert codes(issues) == {"/i18n/en/@document": "invalid_settings"}

    def test_a_kind_without_root_settings_still_refuses_a_root_overlay(self):
        kinds = default_document_kinds()
        del kinds["template"]
        catalogue = parse_catalogue(
            {
                "hash": HASH,
                "icons": default_icons(),
                "blocks": default_blocks(),
                "documentKinds": kinds,
                "templates": ["home"],
                **PAGE_ADDRESS,
            }
        )

        issues, _ = validate_document(
            key="template:home",
            data=document(("a", hero())),
            i18n={"en": {"@document": {"/seoTitle": "x"}}},
            catalogue=catalogue,
            feature_on=lambda name: True,
            kept=Kept(),
        )

        assert codes(issues) == {"/i18n/en/@document": "unknown_node"}

    def test_an_overlay_value_is_checked_like_the_default(self):
        issues, _ = run(
            self.doc(seoTitle="Home"),
            i18n={"en": {"@document": {"/seoTitle": "x" * 71}}},
        )

        assert codes(issues) == {
            "/i18n/en/@document/seoTitle": "invalid_settings"
        }

    def test_an_untranslatable_root_setting_is_refused(self):
        blocks = default_blocks()
        kinds = default_document_kinds()
        kinds["page"]["translatable"] = ["/seoTitle"]
        catalogue = parse_catalogue(
            {
                "hash": HASH,
                "icons": default_icons(),
                "blocks": blocks,
                "documentKinds": kinds,
                **PAGE_ADDRESS,
            }
        )

        issues, _ = validate_document(
            key="page:about",
            data={
                **document(("a", section("banner@1", {"text": "x"}))),
                "settings": {"seoKeywords": "k"},
            },
            i18n={"en": {"@document": {"/seoKeywords": "y"}}},
            catalogue=catalogue,
            feature_on=lambda name: True,
            kept=Kept(),
        )

        assert codes(issues) == {
            "/i18n/en/@document/seoKeywords": "untranslatable_setting"
        }


class TestWholeValueTranslations:
    def test_an_array_setting_is_replaced_whole_and_checked_as_a_whole(self):
        base = document(("a", hero(bullets=["one", "two"])))

        ok, validated = run(
            base, i18n={"en": {"a": {"/bullets": ["uno", "dos", "tres"]}}}
        )
        too_long = run(
            base, i18n={"en": {"a": {"/bullets": ["a", "b", "c", "d"]}}}
        )[0]
        item = run(base, i18n={"en": {"a": {"/bullets": ["x" * 21]}}})[0]

        assert ok == []
        assert validated is not None
        assert validated.i18n["en"]["a"]["/bullets"] == ["uno", "dos", "tres"]
        assert codes(too_long) == {"/i18n/en/a/bullets": "invalid_settings"}
        assert codes(item) == {"/i18n/en/a/bullets": "invalid_settings"}
