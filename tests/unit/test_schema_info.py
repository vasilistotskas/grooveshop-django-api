"""The OpenAPI document's ``info`` block is the same on every machine.

``schema.yml`` is committed and is the API contract the storefront and the
agent gateway generate from. Its ``title`` and ``description`` once came from
environment variables, so a developer with a different ``.env`` regenerated a
different file and CI compared against yet another. They are constants now;
these tests pin that, and that the committed file carries exactly what the
code generates.
"""

from __future__ import annotations

import ast
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = ROOT / "schema.yml"
SETTINGS_FILE = ROOT / "src" / "settings" / "api.py"


def test_the_committed_schema_info_is_what_the_code_generates(openapi_schema):
    committed = yaml.safe_load(SCHEMA_FILE.read_text(encoding="utf-8"))

    assert committed["info"] == openapi_schema["info"]


def test_the_info_is_written_in_settings_not_read_from_the_environment():
    """``TITLE`` and ``DESCRIPTION`` are literals in ``settings.api``: a call
    (``getenv`` and the like) would make the generated file depend on the
    machine it is generated on."""
    tree = ast.parse(SETTINGS_FILE.read_text(encoding="utf-8"))
    spectacular = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "SPECTACULAR_SETTINGS"
            for target in node.targets
        )
    )
    assert isinstance(spectacular, ast.Dict)
    entries = {
        key.value: value
        for key, value in zip(spectacular.keys, spectacular.values, strict=True)
        if isinstance(key, ast.Constant)
    }

    for name in ("TITLE", "DESCRIPTION", "VERSION"):
        assert isinstance(entries[name], ast.Constant), name


def test_no_pattern_names_a_control_character_in_the_long_form(openapi_schema):
    """drf-spectacular writes the escape of a control character with four
    digits, and the storefront's generator puts the character itself in its
    place: the generated file then holds raw control characters, and tools
    take it for a binary one. A field whose pattern needs one states the
    pattern itself (``forms.serializers._PathField``)."""
    long_form = "\\" + "u00"

    def patterns(node, path=""):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "pattern" and isinstance(value, str):
                    yield path, value
                else:
                    yield from patterns(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from patterns(value, f"{path}/{index}")

    found = list(patterns(openapi_schema["components"]["schemas"]))
    assert len(found) > 20
    assert [path for path, pattern in found if long_form in pattern] == []
