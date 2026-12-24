"""What a catalogue states about a page's address (``reservedSegments``,
``pageSlugPattern``, ``templates``, ``templatesWithoutAddress``) and the
rule read from it."""

from __future__ import annotations

import pytest

from builder.storefront import parse_catalogue
from core.storefront import StorefrontUnavailable
from tests.utils.builder import (
    PAGE_SLUG_PATTERN,
    default_blocks,
    default_document_kinds,
    default_icons,
)


def payload(**extra):
    return {
        "hash": "h",
        "icons": default_icons(),
        "blocks": default_blocks(),
        "documentKinds": default_document_kinds(),
        "templates": ["home", "about"],
        "reservedSegments": ["about", "cart", "home"],
        "templatesWithoutAddress": [],
        "pageSlugPattern": PAGE_SLUG_PATTERN,
        **extra,
    }


@pytest.mark.parametrize(
    "missing",
    ["reservedSegments", "pageSlugPattern", "templatesWithoutAddress"],
)
def test_a_catalogue_that_leaves_out_what_decides_an_address_is_refused(
    missing,
):
    body = payload()
    del body[missing]

    with pytest.raises(StorefrontUnavailable):
        parse_catalogue(body)


def test_a_pattern_that_is_not_a_regular_expression_is_refused():
    with pytest.raises(StorefrontUnavailable):
        parse_catalogue(payload(pageSlugPattern="[a-z"))


@pytest.mark.parametrize(
    ("slug", "served"),
    [
        ("summer-sale", True),
        ("about", True),  # a page type: its own route, though also reserved
        ("cart", False),
        ("my_page", False),
        ("Summer", False),
        ("sale\n", False),
    ],
)
def test_a_page_is_served_at_its_route_or_as_a_custom_page(slug, served):
    assert parse_catalogue(payload()).serves_page(slug) is served
