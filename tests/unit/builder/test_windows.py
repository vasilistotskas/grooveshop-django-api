"""A setting that names another node of its document (``x-builder-node``):
a button's window. Judged by the document alone, and kept in ``refs`` only
where it is not there."""

from __future__ import annotations

from typing import Any

import pytest
from django.utils import translation

from builder import windows
from builder.errors import message_for
from builder.short_form import full_schema
from builder.stored import Kept
from builder.storefront import parse_catalogue
from builder.validation import validate_document
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    default_document_kinds,
    default_icons,
    document,
    section,
)

WINDOW = {"type": "string", "x-builder-node": ["modal", "slideover"]}
ACTION = {
    "type": "object",
    "properties": {"kind": {"type": "string"}, "window": WINDOW},
    "oneOf": [{"properties": {"window": False}}, {"required": ["window"]}],
}


def block(type_: str, *kinds: str, **settings: Any) -> dict[str, Any]:
    return {
        "type": type_,
        "version": 1,
        "schema": {"type": "object", "properties": settings},
        "linkRefs": [],
        "kinds": list(kinds),
        "children": {"allowed": ["button", "card", "modal", "slideover"]},
    }


def served(*blocks: dict[str, Any]):
    return parse_catalogue(
        {
            "hash": HASH,
            "icons": default_icons(),
            "blocks": list(blocks),
            "documentKinds": default_document_kinds(),
            "templates": ["home"],
            **PAGE_ADDRESS,
        }
    )


CATALOGUE = served(
    block("band", "section"),
    block("button", "block", action=ACTION),
    *(block(name, "block") for name in ("card", "modal", "slideover")),
)


def node(type_: str, **children: Any) -> dict[str, Any]:
    hidden = {"disabled": True} if children.pop("hidden", False) else {}
    return section(
        f"{type_}@1",
        **(
            {"blocks": children, "blockOrder": list(children)}
            if children
            else {}
        ),
        **hidden,
    )


def button(window: str = "w") -> dict[str, Any]:
    action = {"kind": "openWindow", "window": window}
    return section("button@1", {"action": action})


def refs_of(*sections: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    issues, validated = validate_document(
        key="template:home",
        data=document(*sections),
        i18n={},
        catalogue=CATALOGUE,
        feature_on=lambda _name: True,
        kept=Kept(),
    )
    assert issues == []
    assert validated is not None
    return validated.refs


AT = "/sections/a/blocks/go/settings/action/window"


@pytest.mark.parametrize(
    "holder",
    [
        node("band", w=node("modal")),
        node("band", w=node("slideover")),
        node("band", c=node("card", w=node("modal"))),
        node("band", o=node("modal", w=node("modal"))),
        node("band", w=node("modal", hidden=True)),
        node("band", w=node("modal"), hidden=True),
    ],
    ids=[
        "window",
        "panel",
        "in a card",
        "in a window",
        "hidden",
        "hidden band",
    ],
)
def test_a_window_anywhere_on_the_page_is_there(holder):
    assert refs_of(("a", node("band", go=button())), ("b", holder)) == {}


@pytest.mark.parametrize(
    "holder",
    [node("band"), node("band", w=node("card"))],
    ids=["gone", "no window"],
)
def test_one_that_is_not_there_is_kept_at_the_setting(holder):
    refs = refs_of(("a", node("band", go=button())), ("b", holder))

    assert refs == {"window": {"w": [AT]}}


def test_a_button_does_not_open_the_window_it_stands_in():
    inside = node("card", go=button(), other=button("v"))
    refs = refs_of(
        ("a", node("band", w=node("modal", c=inside), v=node("modal")))
    )

    path = "/sections/a/blocks/w/blocks/c/blocks/go/settings/action/window"
    assert refs == {"window": {"w": [path]}}


def test_a_node_called_like_a_part_of_the_path_is_told_apart():
    """``settings`` and ``blocks`` are ids a node may have."""
    refs = refs_of(
        ("settings", node("band", go=button("blocks"), blocks=node("modal")))
    )

    assert refs == {}


@pytest.mark.parametrize("marker", [[], "modal", [1], None])
def test_a_catalogue_whose_marker_names_no_types_is_refused(marker):
    broken = block("button", "block", to={"x-builder-node": marker})

    with pytest.raises(Exception, match="unexpected"):
        served(broken)


def test_a_marked_setting_in_a_list_is_found():
    items = {"type": "array", "items": {"properties": {"opens": WINDOW}}}

    assert windows.node_pointers(
        full_schema({"properties": {"cards": items}}, {})
    ) == {"/cards/*/opens": frozenset({"modal", "slideover"})}


@pytest.mark.parametrize(
    ("language", "start"),
    [("en", "The window this button"), ("el", "Το παράθυρο που ανοίγει")],
)
def test_the_problem_says_what_to_do_in_each_language(language, start):
    params = {"kind": "window", "target": "5f0c9a3e"}
    with translation.override(language):
        words = message_for("reference_not_found", params, "")

    assert words.startswith(start)
    assert "5f0c9a3e" not in words
