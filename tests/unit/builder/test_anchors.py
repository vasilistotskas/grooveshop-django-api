"""A page's anchor, its working part: in its document exactly once and shown.

The storefront draws the anchor whatever it was given (``withPageAnchor``);
Django refuses to store a page without it. ``template-cases.json`` holds what
both do with the same page: ``drawn`` is what the storefront shows, ``stored``
what an upgrade writes, ``refused`` why a save says no.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from django.utils import translation

from builder.anchors import AnchorPlaceUnknown, with_anchor
from builder.block_upgrades import NoUpgradePath, upgrade_document
from builder.stored import Kept
from builder.storefront import (
    NODE_ID_MAX_LENGTH,
    Catalogue,
    StorefrontUnavailable,
    parse_catalogue,
    static_child_id,
)
from builder.validation import validate_document
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    anchor_block,
    anchor_default,
    default_blocks,
    default_document_kinds,
    default_icons,
    document,
    group_anchor_block,
    group_anchor_keys,
    section,
)
from tests.utils.real_catalogues import DESIGNS
from tests.utils.real_catalogues import catalogue as real_catalogue

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "builder"
        / "template-cases.json"
    ).read_text(encoding="utf-8")
)
CONTACT = "template:contact"
FORM = section("contact_form@1")
TEXT = section("banner@1", {"text": "Hi"})


def payload(**extra: Any) -> dict[str, Any]:
    return {
        "hash": HASH,
        "icons": default_icons(),
        "blocks": [*default_blocks(), anchor_block("contact_form", "contact")],
        "documentKinds": default_document_kinds(),
        "templates": ["home", "about", "contact"],
        "templateDefaults": {"contact": anchor_default("contact_form")},
        "templatesAnchorFirst": [],
        **PAGE_ADDRESS,
        **extra,
    }


CATALOGUE = parse_catalogue(payload())


def problems(
    data: dict[str, Any], key: str = CONTACT, catalogue=CATALOGUE
) -> list[tuple[str, str]]:
    issues, validated = validate_document(
        key=key,
        data=data,
        i18n={},
        catalogue=catalogue,
        feature_on=lambda _name: True,
        kept=Kept(),
    )
    assert (validated is None) is bool(issues)
    return [(issue.path, issue.code) for issue in issues]


def real_part(catalogue: Catalogue, kind: str) -> str:
    definition = catalogue.get(kind)
    assert definition is not None
    return definition.versioned_type


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_vectors(case, design):
    catalogue = real_catalogue(design)
    anchor = catalogue.get(case["anchor"])
    assert anchor is not None
    settings = {
        "location_map@2": {"address": "Τσιμισκή 100"},
        "products_slider@3": {
            "products": {"mode": "filter", "ordering": "newest", "limit": 8}
        },
    }
    data = document(
        *(
            (node_id, section(type_, settings.get(type_)))
            for node_id, type_ in case["sections"]
        )
    )
    # The cases name a section by its type; its version is the catalogue's, and
    # so are the static parts it cannot be saved without.
    for node_id, node in data["sections"].items():
        name, _, version = node["type"].partition("@")
        definition = catalogue.get(name)
        assert definition is not None
        assert definition.version >= int(version)
        node["type"] = definition.versioned_type
        if definition.static_children:
            parts = {
                static_child_id(node_id, slot): section(
                    real_part(catalogue, kind)
                )
                for slot, kind in definition.static_children.items()
            }
            node |= {"blocks": parts, "blockOrder": list(parts)}
        if name == "rich_text":
            node["settings"] = {"content": "<p>Κείμενο</p>"}

    # A block may be the anchor of several pages: the list of products is that
    # of the products page and of every category's.
    for page in sorted(anchor.anchor_of):
        key = f"template:{page}"
        upgraded, _i18n, moved = upgrade_document(key, data, {}, catalogue)
        found = {code for _path, code in problems(upgraded, key, catalogue)}

        if "refused" in case:
            assert found == {case["refused"]}, page
        else:
            assert upgraded["order"] == case["stored"], page
            assert found == set(), page
            gained = {f"{key} gained {anchor.versioned_type}": 1}
            assert moved == ({} if upgraded == data else gained), page


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (document(("a", FORM)), []),
        (document(("a", TEXT), ("b", FORM)), []),
        (document(), [("/sections", "anchor_missing")]),
        (document(("a", TEXT)), [("/sections", "anchor_missing")]),
        (
            document(("a", {**FORM, "disabled": True})),
            [("/sections/a/disabled", "anchor_hidden")],
        ),
        (
            document(("a", FORM), ("b", FORM), ("c", FORM)),
            [
                ("/sections/b", "anchor_repeated"),
                ("/sections/c", "anchor_repeated"),
            ],
        ),
    ],
)
# ``page:contact`` is drawn on the contact page, before ``template:contact``.
@pytest.mark.parametrize("key", [CONTACT, "page:contact"])
def test_a_save_holds_the_anchor_once_and_shown(key, data, expected):
    assert problems(data, key) == expected


def test_the_one_repeated_is_the_later_one_the_page_draws():
    data = document(("a", FORM), ("b", FORM))
    data["order"] = ["b", "a"]

    assert problems(data) == [("/sections/a", "anchor_repeated")]


def test_an_anchor_goes_on_its_own_page_alone():
    data = document(("a", FORM))

    for key in ("template:home", "page:summer-sale"):
        assert problems(data, key) == [
            ("/sections/a/type", "block_not_allowed_here")
        ]


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("el", "Λείπει η ενότητα contact_form: για αυτήν υπάρχει η σελίδα."),
        (
            "en",
            "The contact_form section is missing: it is what this page is for.",
        ),
    ],
)
def test_the_problem_names_the_section_and_the_page(language, message):
    with translation.override(language):
        issues, _ = validate_document(
            key=CONTACT,
            data=document(),
            i18n={},
            catalogue=CATALOGUE,
            feature_on=lambda _name: True,
            kept=Kept(),
        )

    assert [issue.as_dict() for issue in issues] == [
        {
            "path": "/sections",
            "code": "anchor_missing",
            "message": message,
            "document": None,
            "params": {"type": "contact_form", "template": "contact"},
        }
    ]


class TestTemplateAccepts:
    CATALOGUE = parse_catalogue(
        payload(templateAccepts={"contact": ["columns"], "about": []})
    )

    def test_a_page_takes_what_is_listed_and_its_anchor(self):
        data = document(("a", section("columns@1")), ("b", FORM))

        assert problems(data, catalogue=self.CATALOGUE) == []

    def test_what_is_not_listed_is_refused_with_what_the_editor_needs(self):
        issues, _ = validate_document(
            key=CONTACT,
            data=document(("a", TEXT), ("b", FORM)),
            i18n={},
            catalogue=self.CATALOGUE,
            feature_on=lambda _name: True,
            kept=Kept(nodes={"a": "banner"}),
        )

        assert [(i.path, i.code, i.params) for i in issues] == [
            (
                "/sections/a/type",
                "section_not_accepted",
                {"type": "banner", "template": "contact"},
            )
        ]

    def test_an_empty_list_takes_nothing_and_no_list_takes_all(self):
        data = document(("a", TEXT))

        assert problems(data, "template:about", self.CATALOGUE) == [
            ("/sections/a/type", "section_not_accepted")
        ]
        assert problems(data, "template:home", self.CATALOGUE) == []


@pytest.mark.parametrize("design", DESIGNS)
class TestTheStoresTextsAndMessages:
    """The pages that show a text of the store (its terms and its privacy
    policy among them), and those a mail or a payment opens."""

    @pytest.mark.parametrize(
        ("sections", "code"),
        [
            ([], "anchor_missing"),
            (["text"], "anchor_missing"),
            (["hidden"], "anchor_hidden"),
            (["shown", "shown"], "anchor_repeated"),
            (["shown"], None),
            (["text", "shown"], None),
        ],
    )
    def test_no_page_of_a_text_is_stored_without_it(
        self, design, sections, code
    ):
        kinds = {
            "text": section("rich_text@1", {"content": "<p>Κείμενο</p>"}),
            "shown": section("content_text@1"),
            "hidden": section("content_text@1", disabled=True),
        }
        data = document(
            *((f"s{i}", kinds[name]) for i, name in enumerate(sections))
        )

        found = problems(data, "template:content-page", real_catalogue(design))

        assert [c for _path, c in found] == ([code] if code else [])

    @pytest.mark.parametrize(
        ("type_name", "taken"),
        [
            ("rich_text", True),
            ("faq", True),
            ("products_slider", False),
            ("newsletter_signup", False),
        ],
    )
    def test_a_message_takes_the_sections_listed_for_it(
        self, design, type_name, taken
    ):
        catalogue = real_catalogue(design)
        block = catalogue.get(type_name)
        assert block is not None
        data = document(
            ("message", section("message_result@1")),
            ("other", section(block.versioned_type)),
        )

        codes = {
            c for _path, c in problems(data, "template:message", catalogue)
        }

        assert ("section_not_accepted" in codes) is not taken
        # The same section on a page that takes any.
        assert "section_not_accepted" not in {
            c
            for _path, c in problems(
                document(("other", section(block.versioned_type))),
                "template:home",
                catalogue,
            )
        }


class TestWhereItGoes:
    """The catalogue says so; its default document cannot: a post's is the
    article alone, like a form's."""

    @pytest.mark.parametrize(
        ("first", "order"),
        [(["contact"], ["contact_form", "a"]), ([], ["a", "contact_form"])],
    )
    def test_the_list_decides(self, first, order):
        catalogue = parse_catalogue(payload(templatesAnchorFirst=first))

        gained = with_anchor(CONTACT, document(("a", TEXT)), catalogue)

        assert gained["order"] == order

    def test_without_the_list_nothing_is_guessed(self):
        """A storefront from before it: the one that serves when this release
        goes live."""
        old = payload()
        del old["templatesAnchorFirst"]
        catalogue = parse_catalogue(old)
        whole = document(("a", FORM))

        with pytest.raises(AnchorPlaceUnknown):
            with_anchor(CONTACT, document(("a", TEXT)), catalogue)
        with pytest.raises(NoUpgradePath, match="where a missing contact_form"):
            upgrade_document(CONTACT, document(("a", TEXT)), {}, catalogue)
        assert with_anchor(CONTACT, whole, catalogue) is whole
        # With no section there is no side to be on.
        assert with_anchor(CONTACT, document(), catalogue)["order"] == [
            "contact_form"
        ]


class TestWithAnchor:
    def test_a_page_that_holds_it_or_has_none_is_the_same_object(self):
        whole = document(("a", FORM))
        home = document(("a", TEXT))

        assert with_anchor(CONTACT, whole, CATALOGUE) is whole
        assert with_anchor("template:home", home, CATALOGUE) is home

    def test_the_document_and_the_default_are_not_touched(self):
        data = document(("a", TEXT))
        before = copy.deepcopy(data)

        gained = with_anchor(CONTACT, data, CATALOGUE)
        gained["sections"]["contact_form"]["settings"]["x"] = 1

        assert data == before
        assert CATALOGUE.template_defaults["contact"] == anchor_default(
            "contact_form"
        )

    def test_an_id_the_document_uses_anywhere_is_not_used_again(self):
        data = document(
            (
                "a",
                section(
                    "columns@1",
                    blocks={"contact_form": section("column@1")},
                    blockOrder=["contact_form"],
                ),
            ),
            ("contact_form_2", TEXT),
        )

        gained = with_anchor(CONTACT, data, CATALOGUE)

        assert gained["order"] == ["a", "contact_form_2", "contact_form_3"]
        assert gained["sections"]["contact_form_3"] == FORM
        assert problems(gained) == []

    def test_a_long_id_stays_within_the_limit(self):
        long = "f" * NODE_ID_MAX_LENGTH
        default = document((long, FORM))
        catalogue = parse_catalogue(
            payload(templateDefaults={"contact": default})
        )

        gained = with_anchor(CONTACT, document((long, TEXT)), catalogue)

        assert gained["order"] == [long, "f" * (NODE_ID_MAX_LENGTH - 2) + "_2"]


@pytest.mark.parametrize("design", DESIGNS)
class TestAnAnchorWithParts:
    """The product's: its default holds the static part of its open slot."""

    KEY = "template:product"

    def gained(self, design, data):
        catalogue = real_catalogue(design)
        gained = with_anchor(self.KEY, data, catalogue)
        assert problems(gained, self.KEY, catalogue) == []
        return gained

    def test_it_goes_first_with_its_parts(self, design):
        text = section("rich_text@1", {"content": "<p>Κείμενο</p>"})

        gained = self.gained(design, document(("text", text)))

        assert gained["order"] == ["product_main", "text"]
        assert (
            gained["sections"]["product_main"]
            == (
                real_catalogue(design).template_defaults["product"]["sections"][
                    "product_main"
                ]
            )
        )

    def test_its_parts_follow_an_id_it_had_to_change(self, design):
        text = section("rich_text@1", {"content": "<p>Κείμενο</p>"})

        gained = self.gained(design, document(("product_main", text)))

        assert gained["order"] == ["product_main_2", "product_main"]
        main = gained["sections"]["product_main_2"]
        assert list(main["blocks"]) == ["product_main_2-extras"]
        assert main["blockOrder"] == ["product_main_2-extras"]

    def test_a_parts_id_that_is_taken_moves_the_anchor(self, design):
        text = section("rich_text@1", {"content": "<p>Κείμενο</p>"})

        gained = self.gained(design, document(("product_main-extras", text)))

        assert gained["order"] == ["product_main_2", "product_main-extras"]


class TestTheFooter:
    """A section group's working part is held to what a page's is, and the
    group takes the sections listed for it, which stay a page's too."""

    KEY = "group:footer"
    FOOTER = section("store_footer@1")
    WORDS = section("columns@1")
    BLOCKS = [*default_blocks(), group_anchor_block("store_footer", "footer")]
    CATALOGUE = parse_catalogue(
        payload(
            blocks=[*BLOCKS, anchor_block("contact_form", "contact")],
            **group_anchor_keys("store_footer", "footer"),
        )
    )

    def found(self, data, key=KEY):
        return problems(data, key, self.CATALOGUE)

    def test_it_is_held_once_and_shown_with_the_stores_sections_around_it(
        self,
    ):
        assert self.found(document(("a", self.FOOTER))) == []
        assert (
            self.found(
                document(
                    ("a", self.WORDS), ("b", self.FOOTER), ("c", self.WORDS)
                )
            )
            == []
        )
        assert self.found(document(("a", self.WORDS))) == [
            ("/sections", "anchor_missing")
        ]
        assert self.found(
            document(("a", {**self.FOOTER, "disabled": True}))
        ) == [("/sections/a/disabled", "anchor_hidden")]
        assert self.found(document(("a", self.FOOTER), ("b", self.FOOTER))) == [
            ("/sections/b", "anchor_repeated")
        ]

    def test_it_takes_no_other_section_and_no_page_takes_it(self):
        assert self.found(document(("a", TEXT), ("b", self.FOOTER))) == [
            ("/sections/a/type", "block_not_allowed_here")
        ]
        assert self.found(document(("a", self.FOOTER)), "template:home") == [
            ("/sections/a/type", "block_not_allowed_here")
        ]
        # What the footer takes, a page takes as before.
        assert self.found(document(("a", self.WORDS)), "template:home") == []

    def test_another_group_is_as_it_was(self):
        """``main_menu`` has no working part and takes only its own."""
        assert self.found(document(), "group:main_menu") == []
        assert self.found(document(("a", self.WORDS)), "group:main_menu") == [
            ("/sections/a/type", "block_not_allowed_here")
        ]

    def test_a_footer_saved_without_it_gains_it_last(self):
        data = document(("a", self.WORDS))

        upgraded, _i18n, moved = upgrade_document(
            self.KEY, data, {}, self.CATALOGUE
        )

        assert upgraded["order"] == ["a", "store_footer"]
        assert self.found(upgraded) == []
        assert moved == {"group:footer gained store_footer@1": 1}

    def test_a_footer_of_links_alone_is_left_as_it_is(self):
        data = document(("menu", self.FOOTER))

        assert upgrade_document(self.KEY, data, {}, self.CATALOGUE) == (
            data,
            {},
            {},
        )

    @pytest.mark.parametrize(
        ("language", "message"),
        [
            (
                "el",
                (
                    "Λείπει η ενότητα store_footer: τη χρειάζεται κάθε "
                    "σελίδα του καταστήματος."
                ),
            ),
            (
                "en",
                (
                    "The store_footer section is missing: every page of the "
                    "store needs it."
                ),
            ),
        ],
    )
    def test_the_problem_speaks_of_every_page(self, language, message):
        with translation.override(language):
            issues, _ = validate_document(
                key=self.KEY,
                data=document(),
                i18n={},
                catalogue=self.CATALOGUE,
                feature_on=lambda _name: True,
                kept=Kept(),
            )

        assert [(i.message, i.params) for i in issues] == [
            (message, {"type": "store_footer", "template": "group:footer"})
        ]

    @pytest.mark.parametrize(
        "change",
        [
            {"groupAnchors": {"footer": "nobody"}},
            {"groupAnchors": {"footer": "columns"}},
            {"groupAnchors": {"header": "store_footer"}},
            {"groupDefaults": {}},
            {"groupDefaults": {"footer": document()}},
            {"groupAccepts": {"fotoer": ["columns"]}},
        ],
        ids=[
            "a block nobody has",
            "a block of no group",
            "a block of another group",
            "no default",
            "a default without it",
            "sections listed for a group it does not have",
        ],
    )
    def test_a_catalogue_no_footer_could_satisfy_is_refused(self, change):
        keys = group_anchor_keys("store_footer", "footer")

        with pytest.raises(StorefrontUnavailable):
            parse_catalogue(
                payload(
                    blocks=self.BLOCKS,
                    templateDefaults={},
                    **{**keys, **change},
                )
            )


class TestTheCatalogue:
    def test_a_storefront_from_before_anchors_is_read(self):
        old = payload(blocks=default_blocks())
        del old["templateDefaults"]

        catalogue = parse_catalogue(old)

        assert (catalogue.anchors, catalogue.template_defaults) == ({}, {})
        assert problems(document(("a", TEXT)), catalogue=catalogue) == []

    @pytest.mark.parametrize(
        "change",
        [
            {"templateDefaults": {}},
            {"templateDefaults": {"contact": document()}},
            {
                "templateDefaults": {
                    "contact": document(("a", {**FORM, "disabled": True}))
                }
            },
            {
                "blocks": [
                    anchor_block("contact_form", "contact"),
                    anchor_block("other_form", "contact"),
                ]
            },
            {"templatesAnchorFirst": ["home"]},
            {"templatesAnchorFirst": "contact"},
            {"templateAccepts": {"contcat": ["columns"]}},
            {"templateAccepts": {"contact": ["no_such_block"]}},
            {"templateAccepts": {"contact": "columns"}},
            {"templateAccepts": None},
            *(
                {
                    "blocks": [
                        {**anchor_block("contact_form", "contact"), **broken}
                    ]
                }
                for broken in (
                    {"feature": "newsletter"},
                    {"kinds": ["section", "block"]},
                    {"templates": ["home"]},
                )
            ),
        ],
        ids=[
            "no default",
            "a default without it",
            "a default that hides it",
            "two on a page",
            "first on a page without one",
            "a list that is none",
            "sections listed for a page it does not have",
            "a section it does not have",
            "a section list that is none",
            "no list of sections",
            "a feature switches it off",
            "a block inside another",
            "not placed on its page",
        ],
    )
    def test_one_no_page_could_satisfy_is_refused(self, change):
        with pytest.raises(StorefrontUnavailable):
            parse_catalogue(payload(**change))

    @pytest.mark.parametrize("design", DESIGNS)
    def test_the_real_pages_with_an_anchor(self, design):
        catalogue = real_catalogue(design)

        assert {
            page: block.type for page, block in catalogue.anchors.items()
        } == {
            "account": "account_overview",
            "account-page": "account_page",
            "blog": "blog_listing",
            "blog-author": "blog_author",
            "blog-categories": "blog_category_list",
            "blog-category": "blog_listing",
            "blog-post": "article",
            "cart": "cart_main",
            "checkout": "checkout_main",
            "checkout-success": "order_confirmation",
            "contact": "contact_form",
            "content-page": "content_text",
            "feedback": "feedback_form",
            "gift-cards": "gift_card_purchase",
            "group:footer": "footer_menu",
            "group:header": "header_menu",
            "loyalty-program": "loyalty_programme",
            "message": "message_result",
            "not-found": "not_found",
            "offers": "offers_listing",
            "product": "product_main",
            "products": "product_listing",
            "products-category": "product_listing",
            "search": "search_results",
            "sign-in": "auth_form",
            "sign-up": "auth_form",
            "withdrawal": "withdrawal_form",
        }
        assert catalogue.template_defaults.keys() == catalogue.anchors.keys()
        assert catalogue.templates_anchor_first == {
            "account",
            "account-page",
            "cart",
            "checkout",
            "checkout-success",
            "blog-post",
            "content-page",
            "message",
            "not-found",
            "product",
            "sign-in",
            "sign-up",
        }

    @pytest.mark.parametrize("design", DESIGNS)
    def test_every_default_document_is_valid(self, design):
        catalogue = real_catalogue(design)

        for place, default in catalogue.template_defaults.items():
            key = place if place.startswith("group:") else f"template:{place}"
            assert problems(default, key, catalogue) == [], place
