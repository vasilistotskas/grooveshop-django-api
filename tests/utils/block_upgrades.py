"""The shared upgrade cases, and a catalogue that states only the versions a
block upgrade test needs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from builder.storefront import (
    Catalogue,
    parse_catalogue,
)
from tests.utils.builder import PAGE_ADDRESS, default_icons
from tests.utils.real_catalogues import DESIGNS, payload

#: The storefront's cases (pinned), which both services run.
CASES: list[dict[str, Any]] = json.loads(
    (
        Path(__file__).parents[1]
        / "fixtures"
        / "builder"
        / "upgrade-cases.json"
    ).read_text(encoding="utf-8")
)

type Steps = dict[str, list[dict[str, Any]]]


def real_steps(type_name: str) -> Steps:
    """The upgrade the storefront's own catalogue states for *type_name*."""
    return next(
        (
            block.get("upgrade") or {}
            for design in DESIGNS
            for block in payload(design)["blocks"]
            if block["type"] == type_name
        ),
        {},
    )


def catalogue(
    *,
    translatable: tuple[str, ...] = (),
    icons: list[dict[str, Any]] | None = None,
    **versions: int,
) -> Catalogue:
    """The blocks *versions* names, each at that version, with the steps the
    storefront's own catalogue brings it there by."""
    return parse_catalogue(
        {
            "hash": "h",
            **PAGE_ADDRESS,
            "icons": default_icons() if icons is None else icons,
            "blocks": [
                {
                    "type": name,
                    "version": version,
                    "schema": {"type": "object"},
                    "translatable": list(translatable),
                    "linkRefs": [],
                    "kinds": ["section"],
                    "upgrade": real_steps(name),
                }
                for name, version in versions.items()
            ],
        }
    )
