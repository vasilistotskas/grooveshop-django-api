"""Where a section may sit is decided twice, and both must agree.

The editor filters its add-section library with ``builderPlacementAllowed``
(``shared/builder/placement.ts`` in the storefront) so it never offers a
block the store would refuse; this module's ``_placement_allowed`` is the one
that refuses. ``placement-cases.json`` is the storefront's list of cases, a
pinned copy (``.github/scripts/sync_upstream_sources.py``) that its own test
runs ``builderPlacementAllowed`` over. Running ``_placement_allowed`` over the
same cases means a change to the rule on one side that the other does not make
fails one of the two suites.

A case is ``{groups, templates, anchorOf, document, allowed}``: the block's
``groups`` and ``templates`` (``null``: not declared), the pages it is the
anchor of (left out: none), the document key it is placed at the top of, and
whether that is allowed. An anchor goes on its page under either key:
``page:contact`` is drawn on the contact page too.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from builder.icons import format_checker
from builder.models import kind_of_key
from builder.storefront import _parse_block
from builder.validation import _placement_allowed

CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "builder"
        / "placement-cases.json"
    ).read_text(encoding="utf-8")
)


def block(
    groups: list[str] | None,
    templates: list[str] | None,
    anchor_of: list[str] | None,
):
    """A section definition that declares only where it may sit."""
    raw: dict[str, Any] = {
        "type": "probe",
        "version": 1,
        "schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "linkRefs": [],
        "kinds": ["section"],
    }
    if groups is not None:
        raw["groups"] = groups
    if templates is not None:
        raw["templates"] = templates
    if anchor_of is not None:
        raw["anchorOf"] = anchor_of
    return _parse_block(raw, format_checker(None))


def test_the_cases_cover_the_rule():
    assert len(CASES) >= 10
    assert {case["allowed"] for case in CASES} == {True, False}
    assert {kind_of_key(case["document"]) for case in CASES} >= {
        kind
        for kind in (kind_of_key(k) for k in ("theme", "group:a", "page:a"))
    }


@pytest.mark.parametrize(
    "case",
    CASES,
    ids=lambda case: (
        f"{case['document']} groups={case['groups']} "
        f"templates={case['templates']} anchorOf={case.get('anchorOf')}"
    ),
)
def test_placement_agrees_with_the_editors_filter(case):
    document = case["document"]
    kind = kind_of_key(document)
    assert kind is not None, f"{document} is not a document key"

    allowed = _placement_allowed(
        block(case["groups"], case["templates"], case.get("anchorOf")),
        kind,
        document,
    )

    assert allowed is case["allowed"]
