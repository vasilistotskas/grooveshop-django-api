"""The validator run over the fake catalogue of ``tests/utils/builder.py``."""

from __future__ import annotations

from typing import Any

from builder.stored import Kept
from builder.storefront import parse_catalogue
from builder.validation import validate_document
from tests.utils.builder import (
    HASH,
    PAGE_ADDRESS,
    default_blocks,
    default_document_kinds,
    default_icons,
)

CATALOGUE = parse_catalogue(
    {
        "hash": HASH,
        "icons": default_icons(),
        "blocks": default_blocks(),
        "documentKinds": default_document_kinds(),
        "templates": ["home", "about", "contact", "product"],
        **PAGE_ADDRESS,
    }
)


#: A document that replaces none keeps nothing.
NOTHING = Kept()


def run(
    data: Any,
    *,
    key: str = "template:home",
    i18n: Any = None,
    feature_on=lambda name: True,
    kept: Kept = NOTHING,
):
    return validate_document(
        key=key,
        data=data,
        i18n={} if i18n is None else i18n,
        catalogue=CATALOGUE,
        feature_on=feature_on,
        kept=kept,
    )


def codes(issues) -> dict[str, str]:
    return {issue.path: issue.code for issue in issues}
