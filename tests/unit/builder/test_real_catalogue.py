"""The storefront's real catalogue reads as Django expects it, links included.

``builder/catalogues/<design>.json`` are the pinned copies of the
storefront's catalogue as each design is served it
(``.github/scripts/sync_upstream_sources.py``). Every block and document
root must state ``linkRefs`` (``parse_catalogue`` refuses one that does not),
and what it states must be exactly the settings its own schema marks as
links (``x-builder-link``): a link the key leaves out would be stored
unindexed, its target unchecked on publish and missing from "where is it
used". Each design is checked: a store reads only its own.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.utils.real_catalogues import DESIGNS, block, catalogue, payload

#: The keyword the storefront puts on a link setting's JSON Schema.
LINK_MARKER = "x-builder-link"

BLOCKS = [
    (design, raw) for design in DESIGNS for raw in payload(design)["blocks"]
]
ROOTS = [
    (design, kind)
    for design in DESIGNS
    for kind in sorted(payload(design)["documentKinds"])
]


def _marked(schema: Any, pointer: str = "") -> Iterator[str]:
    """The pointers (``*`` for a list's elements) of the settings a schema
    marks as links, walked the way the storefront derives ``linkRefs``."""
    if not isinstance(schema, dict):
        return
    if schema.get(LINK_MARKER) is True:
        yield pointer
        return
    for name, sub in (schema.get("properties") or {}).items():
        escaped = name.replace("~", "~0").replace("/", "~1")
        yield from _marked(sub, f"{pointer}/{escaped}")
    yield from _marked(schema.get("items"), f"{pointer}/*")


@pytest.mark.parametrize("design", DESIGNS)
def test_every_block_and_root_states_its_links(design):
    for raw in payload(design)["blocks"]:
        assert isinstance(raw.get("linkRefs"), list), raw["type"]
    for kind, raw in payload(design)["documentKinds"].items():
        assert isinstance(raw.get("linkRefs"), list), kind


@pytest.mark.parametrize(
    ("design", "raw"),
    BLOCKS,
    ids=[f"{design}-{raw['type']}" for design, raw in BLOCKS],
)
def test_a_blocks_links_are_the_settings_its_schema_marks(design, raw):
    definition = catalogue(design).get(raw["type"])

    assert definition is not None
    # The definition's schema: every shape the raw one names, written out.
    assert sorted(definition.link_refs) == sorted(_marked(definition.schema))


@pytest.mark.parametrize(
    ("design", "kind"), ROOTS, ids=[f"{d}-{k}" for d, k in ROOTS]
)
def test_a_roots_links_are_the_settings_its_schema_marks(design, kind):
    raw = payload(design)["documentKinds"][kind]

    assert sorted(catalogue(design).roots[kind].link_refs) == sorted(
        _marked(raw["schema"])
    )


def test_the_blocks_that_carry_a_link_say_so():
    """The run sheet used to check this by hand after a storefront deploy:
    a button's link is a link."""
    button = block("button")
    carousel = block("hero_carousel")
    features = block("features_grid")
    assert button is not None
    assert carousel is not None
    assert features is not None
    assert button.link_refs == ("/to",)
    # The carousel's one link and the band's two moved into button parts.
    assert carousel.link_refs == ()
    assert features.link_refs == ()


@pytest.mark.parametrize("design", DESIGNS)
def test_the_templates_no_link_can_name(design):
    """Named by the storefront, never here: the page of a post, an author, a
    product, a category or a text draws them, or an address no link holds (a
    message's, a missing page's)."""
    found = catalogue(design)

    assert found.templates_without_address == {
        "account",
        "account-page",
        "blog-author",
        "blog-category",
        "blog-post",
        "blog-post-middle",
        "cart",
        "checkout",
        "checkout-success",
        "content-page",
        "message",
        "not-found",
        "product",
        "products-category",
        "sign-in",
        "sign-up",
    }
    assert found.templates_without_address <= found.templates
