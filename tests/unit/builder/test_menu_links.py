"""A menu link (``nav_link``) is a link like any other.

Its target is the builder's one link setting (``to``), so a menu can point at
a product, a category, a post or a blog category, and the records it names are
indexed, which is what makes a change to one of them reach the menu
(``builder.data_purge`` reads the index). Held to the pinned real catalogue of
each design, the menus being the same in all of them.
"""

from __future__ import annotations

from typing import Any

import pytest

from builder.stored import Kept
from builder.validation import validate_document
from tests.utils.builder import document, section
from tests.utils.real_catalogues import DESIGNS, catalogue

MENU = "header_menu"


def _menu(design: str, *links: dict[str, Any], version: int | None = None):
    """A header with one ``nav_link`` per setting of *links*, validated."""
    nav = catalogue(design).get("nav_link")
    assert nav is not None
    written = nav.version if version is None else version
    blocks = {
        f"link{index}": {"type": f"nav_link@{written}", "settings": settings}
        for index, settings in enumerate(links)
    }
    menu = catalogue(design).get(MENU)
    assert menu is not None
    node = section(
        f"{MENU}@{menu.version}",
        {},
        blocks=blocks,
        blockOrder=list(blocks),
    )
    return validate_document(
        key="group:header",
        data=document(("menu", node)),
        i18n={},
        catalogue=catalogue(design),
        feature_on=lambda name: True,
        kept=Kept(),
    )


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize(
    ("kind", "target"),
    [
        ("product", 7),
        ("category", 3),
        ("blogPost", 4),
        ("blogCategory", 5),
        ("page", "about"),
        ("contentPage", "privacy-policy"),
    ],
)
def test_a_menu_link_to_a_record_is_indexed_under_its_kind(
    design, kind, target
):
    issues, validated = _menu(
        design,
        {"label": "Σύνδεσμος", "to": {"ref": {"kind": kind, "id": target}}},
    )

    assert issues == []
    assert validated is not None
    assert validated.refs == {
        kind: {str(target): ["/sections/menu/blocks/link0/settings/to"]}
    }


@pytest.mark.parametrize("design", DESIGNS)
def test_a_menu_link_to_a_route_or_an_address_names_no_record(design):
    issues, validated = _menu(
        design,
        {"label": "Προϊόντα", "to": {"route": "/products"}},
        {"label": "Blog", "to": {"href": "https://blog.example.com"}},
    )

    assert issues == []
    assert validated is not None
    assert validated.refs == {}


@pytest.mark.parametrize("design", DESIGNS)
def test_a_menu_link_at_the_old_version_is_refused(design):
    issues, _ = _menu(design, {"label": "Σχετικά", "page": "about"}, version=2)

    assert [(i.path, i.code) for i in issues] == [
        ("/sections/menu/blocks/link0/type", "block_version_outdated")
    ]
