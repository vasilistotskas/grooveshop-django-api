"""A form a store makes, as Django reads it out of a page's document.

A form is an element like any other: its fields, their rules and their texts
are settings of blocks the storefront's catalogue declares, and nowhere else.
Django has to know a few of them, because it checks and keeps what a visitor
answers: the block types and the setting names here are the contract with the
storefront (``docs/builder/forms.md``), and every other setting is the
storefront's alone.

Two readers use it: a release, which refuses a form nobody could answer or
staff could not read (:func:`form_issues`), and the answers themselves
(``forms.answering``), which are checked against the form as it was released.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from django.utils.translation import gettext as _

from builder import pointers
from builder.errors import Issue

FORM = "form"

#: A field the catalogue may have and no form can be released with: an answer
#: takes no files.
FILE_FIELD = "file_upload"

#: The fields whose answer is one or several of the options below them.
CHOICE_FIELDS = frozenset(
    {
        "checkbox_group",
        "input_menu",
        "listbox",
        "radio_group",
        "select",
        "select_menu",
        "toggle_group",
    }
)

#: Every field an answer can hold.
FIELDS = CHOICE_FIELDS | {
    "calendar",
    "checkbox",
    "color_picker",
    "input",
    "input_date",
    "input_number",
    "input_rating",
    "input_tags",
    "input_time",
    "pin_input",
    "slider",
    "switch",
    "textarea",
    "toggle",
}

#: The settings that bound an answer from both sides: with the first above the
#: second no answer fits.
_BOUNDS = (("min", "max"), ("minlength", "maxlength"), ("minValue", "maxValue"))


_HOUR_AND_MINUTE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _is_day(limit: Any) -> bool:
    try:
        return date.fromisoformat(limit).isoformat() == limit
    except TypeError, ValueError:
        return False


def _is_hour_and_minute(limit: Any) -> bool:
    return isinstance(limit, str) and bool(_HOUR_AND_MINUTE.fullmatch(limit))


#: What the ``minValue`` and ``maxValue`` of a field have to be. A schema's
#: pattern lets the 31st of February through.
_LIMITS: dict[str, Callable[[Any], bool]] = {
    "calendar": _is_day,
    "input_date": _is_day,
    "input_time": _is_hour_and_minute,
}


@dataclass(frozen=True, slots=True)
class Choice:
    """An option of a field: its node's id, which an answer names, and the
    words the visitor saw."""

    id: str
    label: str


@dataclass(frozen=True, slots=True)
class Field:
    """A field a visitor can fill in. ``settings`` are its node's, in the
    language the form was read in."""

    id: str
    type: str
    label: str
    required: bool
    settings: Mapping[str, Any]
    choices: tuple[Choice, ...]


@dataclass(frozen=True, slots=True)
class Form:
    id: str
    name: str
    purpose: str
    #: The store switched the whole form off (its ``disabled`` setting): it
    #: shows, and takes no answer.
    closed: bool
    fields: tuple[Field, ...]


def _type_of(node: Mapping[str, Any]) -> str:
    return str(node["type"]).partition("@")[0]


def _text(settings: Mapping[str, Any], name: str) -> str:
    return str(settings.get(name) or "").strip()


def takes_free_text(field_type: str, settings: Mapping[str, Any]) -> bool:
    """Whether a menu's options only suggest: ``mode: autocomplete`` takes
    whatever the visitor types."""
    return field_type == "input_menu" and settings.get("mode") == "autocomplete"


def _shown(
    nodes: Mapping[str, Any], order: list[str], path: pointers.Path
) -> Iterator[tuple[pointers.Path, str, dict[str, Any]]]:
    """``(path, id, node)`` of the nodes in *order* the page draws. A hidden
    node goes with everything in it."""
    for node_id in order:
        node = nodes[node_id]
        if not node.get("disabled"):
            yield (*path, node_id), node_id, node


def _children(
    node: Mapping[str, Any], path: pointers.Path
) -> Iterator[tuple[pointers.Path, str, dict[str, Any]]]:
    yield from _shown(
        node.get("blocks") or {},
        node.get("blockOrder") or [],
        (*path, "blocks"),
    )


def _forms(
    data: Mapping[str, Any],
) -> Iterator[tuple[pointers.Path, str, dict[str, Any]]]:
    """Every form a document shows, wherever it is placed."""
    pending = list(_shown(data["sections"], data["order"], ("sections",)))
    while pending:
        path, node_id, node = pending.pop(0)
        if _type_of(node) == FORM:
            yield path, node_id, node
        else:
            pending[:0] = _children(node, path)


def _fields(
    form: Mapping[str, Any], path: pointers.Path
) -> Iterator[tuple[pointers.Path, str, dict[str, Any]]]:
    """The fields of a form in the order it draws them, at any depth: they
    may sit in columns or in a card. One the visitor cannot fill in
    (``disabled``, ``readonly``) asks nothing."""
    pending = list(_children(form, path))
    while pending:
        where, node_id, node = pending.pop(0)
        if _type_of(node) in FIELDS | {FILE_FIELD}:
            settings = node["settings"]
            if not (settings.get("disabled") or settings.get("readonly")):
                yield where, node_id, node
        elif _type_of(node) != FORM:
            pending[:0] = _children(node, where)


def _choices(
    field: Mapping[str, Any], path: pointers.Path
) -> Iterator[tuple[pointers.Path, Choice]]:
    for where, node_id, node in _children(field, path):
        settings = node["settings"]
        if not settings.get("disabled"):
            yield where, Choice(id=node_id, label=_text(settings, "label"))


def find_form(document: Mapping[str, Any], form_id: str) -> Form | None:
    """The form *form_id* of a document resolved for one language
    (``published.resolve_document``), or ``None`` when it shows none."""
    for path, node_id, node in _forms(document):
        if node_id != form_id:
            continue
        settings = node["settings"]
        return Form(
            id=node_id,
            name=_text(settings, "name"),
            purpose=_text(settings, "purpose"),
            closed=bool(settings.get("disabled")),
            fields=tuple(
                Field(
                    id=field_id,
                    type=_type_of(field),
                    label=_text(field["settings"], "label"),
                    required=bool(field["settings"].get("required")),
                    settings=field["settings"],
                    choices=tuple(
                        choice for _where, choice in _choices(field, where)
                    )
                    if _type_of(field) in CHOICE_FIELDS
                    else (),
                )
                for where, field_id, field in _fields(node, path)
            ),
        )
    return None


def is_switched_off(data: Mapping[str, Any] | None, form_id: str) -> bool:
    """Whether document *data* (as stored) holds the form *form_id* and keeps
    visitors from it: the form is ``disabled``, or it or what it sits in is
    hidden. A document that no longer holds it says nothing: the form may have
    been made anew."""
    if data is None:
        return False
    pending = [(data["sections"], False)]
    while pending:
        nodes, hidden = pending.pop()
        for node_id, node in nodes.items():
            off = hidden or bool(node.get("disabled"))
            if node_id == form_id and _type_of(node) == FORM:
                return off or bool(node["settings"].get("disabled"))
            pending.append((node.get("blocks") or {}, off))
    return False


def form_issues(data: Mapping[str, Any]) -> list[Issue]:
    """What stops the release of document *data* for the sake of its forms.
    Its default language is read: a translation that is missing falls back
    to it."""
    issues: list[Issue] = []

    def add(path: pointers.Path, code: str, message: str) -> None:
        issues.append(Issue(pointers.format_path(path), code, message))

    for path, _form_id, form in _forms(data):
        settings = form["settings"]
        if not _text(settings, "name"):
            add(
                (*path, "settings", "name"),
                "form_name_missing",
                _("Name the form: your team finds its answers by the name."),
            )
        if not _text(settings, "purpose"):
            add(
                (*path, "settings", "purpose"),
                "form_purpose_missing",
                _(
                    "Say what the answers are for: the law requires visitors "
                    "to know it before they send them."
                ),
            )
        fields = list(_fields(form, path))
        if not fields:
            add(
                (*path, "blocks"),
                "form_without_fields",
                _("The form has no field to fill in."),
            )
        for where, _field_id, field in fields:
            _field_issues(field, where, add)
    return issues


def _field_issues(field: Mapping[str, Any], path: pointers.Path, add) -> None:
    field_type, settings = _type_of(field), field["settings"]
    if field_type == FILE_FIELD:
        add(
            path,
            "field_not_supported",
            _("A form cannot take files yet. Remove this field."),
        )
        return
    if not _text(settings, "label"):
        add(
            (*path, "settings", "label"),
            "field_label_missing",
            _("Give the field a label: an answer is read by it."),
        )
    is_limit = _LIMITS.get(field_type)
    if is_limit is not None:
        for name in ("minValue", "maxValue"):
            if (limit := settings.get(name)) is not None and not is_limit(
                limit
            ):
                add(
                    (*path, "settings", name),
                    "field_limit_invalid",
                    _("This is no date or time a visitor could choose."),
                )
    for lowest, highest in _BOUNDS:
        low, high = settings.get(lowest), settings.get(highest)
        if low is not None and high is not None and low > high:
            add(
                (*path, "settings", lowest),
                "field_limits_contradict",
                _("No answer fits: the lowest is above the highest."),
            )
    if field_type not in CHOICE_FIELDS:
        return
    choices = list(_choices(field, path))
    if not choices and not takes_free_text(field_type, settings):
        add(
            (*path, "blocks"),
            "field_choices_missing",
            _("The field has no option to choose."),
        )
    for where, choice in choices:
        if not choice.label:
            add(
                (*where, "settings", "label"),
                "choice_label_missing",
                _("Give the option a label."),
            )
