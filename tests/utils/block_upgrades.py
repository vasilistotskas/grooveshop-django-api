"""A catalogue that states only the versions a block upgrade test needs."""

from __future__ import annotations

from builder.storefront import (
    parse_catalogue,
)
from tests.utils.builder import PAGE_ADDRESS, default_icons


def catalogue(*, translatable: tuple[str, ...] = (), **versions: int):
    return parse_catalogue(
        {
            "hash": "h",
            **PAGE_ADDRESS,
            "icons": default_icons(),
            "blocks": [
                {
                    "type": name,
                    "version": version,
                    "schema": {"type": "object"},
                    "translatable": list(translatable),
                    "linkRefs": [],
                    "kinds": ["section"],
                }
                for name, version in versions.items()
            ],
        }
    )
