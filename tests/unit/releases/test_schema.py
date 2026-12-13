"""Freshness and contract tests for ``whats-new/entry.schema.json`` and
``whats-new/glossary.yaml``."""

from __future__ import annotations

from pathlib import Path

import yaml
from django.conf import settings
from django.core.management import call_command
from jsonschema import Draft202012Validator

from releases.enum import Area, Audience, Kind
from releases.schema import build_entry_schema, render_entry_schema
from tenant.features import STORE_FEATURES

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_FILE = ROOT / "whats-new" / "entry.schema.json"
GLOSSARY_FILE = ROOT / "whats-new" / "glossary.yaml"


def test_committed_entry_schema_matches_generated():
    assert SCHEMA_FILE.exists(), "whats-new/entry.schema.json must be committed"
    assert SCHEMA_FILE.read_text(encoding="utf-8") == render_entry_schema()


def test_generated_schema_is_valid_draft_2020_12():
    schema = build_entry_schema()
    Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["kind"]["enum"] == [c.value for c in Kind]
    assert schema["properties"]["area"]["enum"] == [c.value for c in Area]
    assert schema["properties"]["audience"]["enum"] == [
        c.value for c in Audience
    ]
    assert schema["properties"]["feature"]["enum"] == [
        *sorted(STORE_FEATURES),
        None,
    ]
    for code, _label in settings.LANGUAGES:
        assert code in schema["required"]
        lang_schema = schema["properties"][code]
        assert lang_schema["properties"]["title"]["maxLength"] == 80
        assert lang_schema["properties"]["body"]["maxLength"] == 280


def test_whats_new_schema_command_writes_identical_output(tmp_path, settings):
    settings.BASE_DIR = tmp_path
    call_command("whats_new_schema")
    written = (tmp_path / "whats-new" / "entry.schema.json").read_text(
        encoding="utf-8"
    )
    assert written == render_entry_schema()


def test_glossary_contains_owner_decided_terms():
    entries = yaml.safe_load(GLOSSARY_FILE.read_text(encoding="utf-8"))
    by_en = {item["en"]: item["el"] for item in entries}
    assert by_en["Page Builder"] == "Page Builder"
    assert by_en["Alert"] == "Alert"
    assert by_en["Avatar"] == "Εικόνα προφίλ"
