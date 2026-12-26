"""The storefront's catalogue declares what Django reads of a form
(``docs/builder/forms.md``). A catalogue without a form has nothing to hold."""

from __future__ import annotations

from typing import Any

import pytest

from builder.forms import CHOICE_FIELDS, FORM
from builder.storefront import (
    PINNED_CATALOGUES,
    BlockDefinition,
    Catalogue,
    parse_catalogue,
    pinned_catalogue,
)
from forms.values import CHECKS
from tests.utils.builder import HASH, PAGE_ADDRESS, default_icons
from tests.utils.builder_forms import CONTRACT, form_blocks


def _kinds(schema: dict[str, Any]) -> set[str]:
    """The JSON types a setting's schema takes; a list of choices is told by
    what they are."""
    if "enum" in schema:
        return {
            "string" if isinstance(value, str) else "number"
            for value in schema["enum"]
        }
    kind = schema.get("type")
    return {"number"} if kind == "integer" else {str(kind)}


def broken(catalogue: Catalogue) -> list[str]:
    """Where *catalogue* does not declare what Django reads of its form."""
    form = catalogue.get(FORM)
    if form is None:
        return []

    def wrong(block: BlockDefinition, settings: dict[str, str]) -> list[str]:
        declared = block.schema["properties"]
        return [
            f"{block.type}.{name}"
            for name, kind in settings.items()
            if name not in declared or _kinds(declared[name]) != {kind}
        ]

    problems = wrong(form, CONTRACT[FORM])
    for type_name in sorted(form.children_allowed & CHECKS.keys()):
        field = catalogue.get(type_name)
        assert field is not None
        problems += wrong(field, CONTRACT[type_name])
        problems += [
            f"{type_name}.{text} is not translatable"
            for text in ("label",)
            if f"/{text}" not in field.translatable
        ]
        if type_name in CHOICE_FIELDS:
            for option in sorted(field.children_allowed):
                block = catalogue.get(option)
                assert block is not None
                problems += wrong(
                    block, {"label": "string", "disabled": "boolean"}
                )
    return problems


def _catalogue(blocks: list[dict[str, Any]]) -> Catalogue:
    return parse_catalogue(
        {"hash": HASH, "icons": default_icons(), "blocks": blocks}
        | PAGE_ADDRESS
    )


def test_every_field_has_its_check():
    assert CHECKS.keys() == CONTRACT.keys() - {FORM}


@pytest.mark.parametrize(
    "schema", sorted(path.stem for path in PINNED_CATALOGUES.glob("*.json"))
)
def test_the_storefronts_form_keeps_the_contract(schema):
    assert broken(pinned_catalogue(schema)) == []


def test_the_tests_own_form_keeps_the_contract():
    assert broken(_catalogue(form_blocks())) == []


def test_a_setting_that_is_renamed_is_found():
    blocks = form_blocks()
    (tags,) = [block for block in blocks if block["type"] == "input_tags"]
    settings = tags["schema"]["properties"]
    settings["maxlength"] = settings.pop("maxLength")

    assert broken(_catalogue(blocks)) == ["input_tags.maxLength"]
