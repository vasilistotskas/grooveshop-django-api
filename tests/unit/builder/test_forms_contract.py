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


#: What a form cannot do without; every other setting may be left out.
NEEDED = {"name", "purpose", "label", "required"}


def _reached_from(block: BlockDefinition, catalogue: Catalogue) -> set[str]:
    """Every block type that can sit in *block*, at any depth."""
    reached: set[str] = set()
    pending = [block]
    while pending:
        inside = pending.pop()
        for name in inside.children_allowed - reached:
            reached.add(name)
            child = catalogue.get(name)
            assert child is not None
            pending.append(child)
    return reached


def broken(catalogue: Catalogue) -> list[str]:
    """Where *catalogue*'s form is not the one Django reads: a setting it
    needs is missing, one it reads has another type or another spelling, a
    field has no check, or a switched-off store feature could take a form off
    a page with its section (Django would go on taking its answers)."""
    form = catalogue.get(FORM)
    if form is None:
        return []

    def wrong(block: BlockDefinition, settings: dict[str, str]) -> list[str]:
        declared = block.schema["properties"]
        problems = [
            f"{block.type}.{name} is missing"
            for name in settings.keys() & NEEDED - declared.keys()
        ]
        spelled = {name.lower(): name for name in settings}
        for name, schema in declared.items():
            read = spelled.get(name.lower())
            if read is not None and read != name:
                problems.append(f"{block.type}.{name} is read as {read}")
            elif read is not None and _kinds(schema) != {settings[read]}:
                problems.append(f"{block.type}.{name} has another type")
        return problems

    problems = wrong(form, CONTRACT[FORM])
    texts = [(form, "purpose")]
    for type_name in sorted(form.children_allowed & CHECKS.keys()):
        field = catalogue.get(type_name)
        assert field is not None
        problems += wrong(field, CONTRACT[type_name])
        texts.append((field, "label"))
        if type_name in CHOICE_FIELDS:
            for option in sorted(field.children_allowed):
                block = catalogue.get(option)
                assert block is not None
                problems += wrong(
                    block, {"label": "string", "disabled": "boolean"}
                )
                texts.append((block, "label"))
    problems += [
        f"{block.type}.{text} is not translatable"
        for block, text in texts
        if f"/{text}" not in block.translatable
    ]
    problems += [
        f"{block.type} needs a store feature and can hold a form"
        for block in catalogue.blocks
        if block.feature is not None and FORM in _reached_from(block, catalogue)
    ]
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


def _changed(type_name: str, change) -> list[str]:
    blocks = form_blocks()
    (block,) = [block for block in blocks if block["type"] == type_name]
    change(block)
    return broken(_catalogue(blocks))


def test_a_setting_that_is_left_out_is_no_break():
    """The storefront offers what a store needs, not all that Django takes."""

    def leave_out(block):
        for name in ("range", "readonly", "granularity"):
            del block["schema"]["properties"][name]

    assert _changed("input_date", leave_out) == []


@pytest.mark.parametrize(
    ("type_name", "change", "problem"),
    [
        (
            "input_tags",
            lambda b: b["schema"]["properties"].update(
                maxlength=b["schema"]["properties"].pop("maxLength")
            ),
            "input_tags.maxlength is read as maxLength",
        ),
        (
            "input",
            lambda b: b["schema"]["properties"].pop("required"),
            "input.required is missing",
        ),
        (
            "input_number",
            lambda b: b["schema"]["properties"].update(min={"type": "string"}),
            "input_number.min has another type",
        ),
        (
            "option",
            lambda b: b["translatable"].clear(),
            "option.label is not translatable",
        ),
        (
            "box",
            lambda b: b.update(feature="newsletter"),
            "box needs a store feature and can hold a form",
        ),
    ],
)
def test_a_break_is_found(type_name, change, problem):
    assert problem in _changed(type_name, change)
