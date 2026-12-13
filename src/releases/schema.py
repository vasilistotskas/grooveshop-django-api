"""JSON Schema for a single What's New entry YAML file.

Built from ``settings.LANGUAGES``, ``tenant.features.STORE_FEATURES`` and
the ``releases.enum`` choices so the committed ``whats-new/entry.schema.json``
and the runtime sync validator (``releases.sync``) never drift apart.
"""

from __future__ import annotations

import json
from typing import Any

from django.conf import settings

from releases.enum import Area, Audience, Kind
from tenant.features import STORE_FEATURES

TITLE_MAX_LENGTH = 80
BODY_MAX_LENGTH = 280
GUIDE_MAX_LENGTH = 255
GUIDE_PATTERN = r"^$|^/admin/[a-z0-9/_-]+$"
REQUIRES_PATTERN = r"^[a-z0-9-]+#[1-9][0-9]*$"


def language_codes() -> tuple[str, ...]:
    """Every language code configured in ``settings.LANGUAGES``, sorted."""
    return tuple(sorted(code for code, _label in settings.LANGUAGES))


def build_entry_schema() -> dict[str, Any]:
    """Build the Draft 2020-12 JSON Schema for one What's New entry file."""
    langs = language_codes()
    translation_schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["body", "title"],
        "properties": {
            "title": {
                "type": "string",
                "minLength": 1,
                "maxLength": TITLE_MAX_LENGTH,
                "pattern": r"\S",
            },
            "body": {
                "type": "string",
                "minLength": 1,
                "maxLength": BODY_MAX_LENGTH,
                "pattern": r"\S",
            },
        },
    }

    properties: dict[str, Any] = {
        "kind": {
            "type": "string",
            "enum": [choice.value for choice in Kind],
        },
        "area": {
            "type": "string",
            "enum": [choice.value for choice in Area],
        },
        "audience": {
            "type": "string",
            "enum": [choice.value for choice in Audience],
        },
        "feature": {
            "type": ["string", "null"],
            "enum": [*sorted(STORE_FEATURES), None],
        },
        "guide": {
            "type": ["string", "null"],
            "maxLength": GUIDE_MAX_LENGTH,
            "pattern": GUIDE_PATTERN,
        },
        "requires": {
            "type": "array",
            "items": {
                "type": "string",
                "pattern": REQUIRES_PATTERN,
            },
            "uniqueItems": True,
        },
    }
    for code in langs:
        properties[code] = translation_schema

    required = sorted(["kind", "area", "audience", "feature", *langs])

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "GrooveShop What's New entry",
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def render_entry_schema() -> str:
    """Stable, sorted JSON representation with trailing newline."""
    return json.dumps(build_entry_schema(), indent=2, sort_keys=True) + "\n"
