"""Whether a page key has an address is decided twice, and both must agree.

The storefront serves ``page:<slug>`` at a page type's own route or at
``/<slug>`` for a custom page; each store's catalogue states which
(``templates``, ``reservedSegments``, ``pageSlugPattern``), and
``Catalogue.serves_page`` is the answer Django refuses a new page on
(``builder.services.drafts``). ``page-address-cases.json`` is the
storefront's list of cases, a pinned copy
(``.github/scripts/sync_upstream_sources.py``) that its own test runs over
each design's catalogue as the build serves it. Running ``serves_page`` over
the same cases and the pinned copy of each design's catalogue means a change
on one side that the other does not make fails one of the two suites.

A case is ``{slug, servedOn}``: the designs (``<design>.json`` of the pinned
catalogues; ``default`` is every store no design names) that serve the slug.
A design not listed refuses it: ``what-is-microlearning`` is a page type of
webside only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder import storefront
from builder.models import DocumentKind, kind_of_key

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "builder"
        / "page-address-cases.json"
    ).read_text(encoding="utf-8")
)

#: Every design's catalogue: the cases name the designs that serve each slug.
DESIGNS = sorted(
    path.stem for path in storefront.PINNED_CATALOGUES.glob("*.json")
)


def test_the_cases_cover_the_rule():
    assert len(CASES) >= 10
    assert {design for case in CASES for design in case["servedOn"]} <= set(
        DESIGNS
    )
    assert any(case["servedOn"] == [] for case in CASES)
    assert any(0 < len(case["servedOn"]) < len(DESIGNS) for case in CASES)
    assert any(len(case["servedOn"]) == len(DESIGNS) for case in CASES)
    # The cases are keys Django accepts, so the rule is the only thing left to
    # refuse (the leading hyphen the storefront's rule allows is a key
    # Django never takes).
    assert all(
        kind_of_key(f"page:{case['slug']}") is DocumentKind.PAGE
        for case in CASES
    )


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case["slug"])
def test_a_page_key_is_served_as_the_storefronts_rule_says(design, case):
    catalogue = storefront.pinned_catalogue(design)

    assert catalogue.serves_page(case["slug"]) is (design in case["servedOn"])
