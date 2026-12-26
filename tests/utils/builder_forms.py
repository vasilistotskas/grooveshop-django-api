"""Forms for a test: the blocks of the contract in ``docs/builder/forms.md``.

``CONTRACT`` names what Django reads of each block. The catalogue the tests
use is made from it, and the storefront's pinned one is held to it once it has
a form (``tests/unit/builder/test_forms_contract.py``).
"""

from __future__ import annotations

from typing import Any

from builder.forms import CHOICE_FIELDS, FIELDS
from tests.utils.builder import default_blocks, document, section

_TEXT = "string"
_FLAG = "boolean"
_NUMBER = "number"

_OPTION_SETTINGS = {"label": _TEXT, "disabled": _FLAG}
_EVERY_FIELD = {"label": _TEXT, "required": _FLAG, "disabled": _FLAG}
_DATES = {"range": _FLAG, "minValue": _TEXT, "maxValue": _TEXT}

#: What Django reads of each block, by its type: setting -> JSON type.
CONTRACT: dict[str, dict[str, str]] = {
    "form": {"name": _TEXT, "purpose": _TEXT, "disabled": _FLAG},
    **{field: dict(_EVERY_FIELD) for field in FIELDS},
}
for _field, _settings in {
    "calendar": {
        "type": _TEXT,
        "multiple": _FLAG,
        "readonly": _FLAG,
        **_DATES,
    },
    "checkbox_group": {"max": _NUMBER},
    "color_picker": {"format": _TEXT},
    "input": {
        "type": _TEXT,
        "minlength": _NUMBER,
        "maxlength": _NUMBER,
        "readonly": _FLAG,
    },
    "input_date": {"granularity": _TEXT, "readonly": _FLAG, **_DATES},
    "input_menu": {"type": _TEXT, "mode": _TEXT, "multiple": _FLAG},
    "input_number": {"min": _NUMBER, "max": _NUMBER, "readonly": _FLAG},
    "input_rating": {"length": _NUMBER, "readonly": _FLAG},
    "input_tags": {"max": _NUMBER, "maxLength": _NUMBER, "readonly": _FLAG},
    "input_time": {"readonly": _FLAG, **_DATES},
    "listbox": {"multiple": _FLAG},
    "pin_input": {"length": _NUMBER, "type": _TEXT},
    "select": {"multiple": _FLAG},
    "select_menu": {"multiple": _FLAG},
    "slider": {"min": _NUMBER, "max": _NUMBER},
    "textarea": {
        "minlength": _NUMBER,
        "maxlength": _NUMBER,
        "readonly": _FLAG,
    },
    "toggle_group": {"type": _TEXT},
}.items():
    CONTRACT[_field] |= _settings


def _block(
    type_: str,
    settings: dict[str, str],
    *,
    allowed: list[str] | None = None,
    kinds: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": type_,
        "version": 1,
        "accepts": [],
        "schema": {
            "type": "object",
            "properties": {
                name: {"type": kind} for name, kind in settings.items()
            },
            "additionalProperties": False,
        },
        "translatable": [
            f"/{name}"
            for name in ("label", "name", "purpose")
            if name in settings
        ],
        "refs": {},
        "linkRefs": [],
        "limits": {},
        "children": {"allowed": allowed or []},
        "kinds": kinds or ["block"],
    }


def form_blocks() -> list[dict[str, Any]]:
    """The default catalogue of ``tests.utils.builder`` with a section that
    takes a form, the form, every field and the options of a choice."""
    fields = sorted(FIELDS)
    return [
        *default_blocks(),
        _block("free_section", {}, allowed=["form", "box"], kinds=["section"]),
        _block("box", {}, allowed=["form", "box", *fields]),
        _block(
            "form", CONTRACT["form"], allowed=["box", "file_upload", *fields]
        ),
        _block("file_upload", {"label": _TEXT}),
        *(
            _block(
                field,
                CONTRACT[field],
                allowed=["option"] if field in CHOICE_FIELDS else [],
            )
            for field in fields
        ),
        _block("option", _OPTION_SETTINGS),
    ]


def node(
    type_: str, children: dict[str, Any] | None = None, /, **settings: Any
) -> dict[str, Any]:
    """A block with *settings*, holding *children* in the order given."""
    built = section(f"{type_}@1", settings)
    if children is not None:
        built |= {"blocks": children, "blockOrder": list(children)}
    return built


def options(**labels: str) -> dict[str, Any]:
    """``options(a="Red", b="Blue")``: the options of a choice, by id."""
    return {id_: node("option", label=label) for id_, label in labels.items()}


def form(
    fields: dict[str, Any], /, *, name: str = "Quote", **settings: Any
) -> dict[str, Any]:
    return node(
        "form",
        fields,
        **{"name": name, "purpose": "To answer you.", **settings},
    )


def form_page(form_node: dict[str, Any]) -> dict[str, Any]:
    """A page with one section that holds *form_node* as ``form_1``."""
    return document(("free_1", node("free_section", {"form_1": form_node})))
