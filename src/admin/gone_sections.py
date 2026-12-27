"""What somebody entered in a section that is no longer on the page.

A change page left open posts the sections it was opened with, and one of
them can go meanwhile: the courier's when the courier changes, a feature's
when the feature is switched off. Nothing of it is saved. What was entered
in it is told once, on the page's own form (``OlderPageForm.gone_sections``),
so that it is not lost without a word.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.contrib.admin.options import InlineModelAdmin
from django.core.exceptions import ValidationError
from django.forms.formsets import DELETION_FIELD_NAME
from django.forms.models import BaseInlineFormSet
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _

from admin.older_page import QUOTED, GoneSection, to_copy

SECTION_GONE = _(
    "Nothing is saved yet. The section “%(section)s” is no longer on the "
    "page, and you had entered: %(entered)s. Save again to go on without it. "
    "Everything else you typed is still here."
)

SECTION_GONE_TO_COPY = _(
    "Nothing is saved yet. The section “%(section)s” is no longer on the "
    "page, and what you entered in it is below. Copy from it what you still "
    "need, then save again to go on without it. Everything else you typed is "
    "still here."
)

#: A box and what was entered in it, in words.
type Entry = tuple[forms.BoundField, str]


def read_gone_section(
    section: BaseInlineFormSet,
    inline: InlineModelAdmin,
    request: HttpRequest,
    obj: Any,
) -> GoneSection | None:
    """What this person entered in *section*, of what *inline* lets them
    change; ``None`` when that is nothing."""
    may_change = inline.has_change_permission(request, obj)
    rows = [
        [
            entry
            for entry in _entries(form)
            if may_change or entry[0].name == DELETION_FIELD_NAME
        ]
        for form in section.initial_forms
    ]
    if inline.has_add_permission(request, obj):
        rows += [_entries(form) for form in section.extra_forms]
    rows = [row for row in rows if row]
    if not rows:
        return None
    return GoneSection(section.prefix, _refusal(inline, rows))


def _entries(form: Any) -> list[Entry]:
    return [(bound, form.entered_in_words(bound)) for bound in form.entered()]


def _refusal(
    inline: InlineModelAdmin, rows: list[list[Entry]]
) -> ValidationError:
    section = {"section": inline.verbose_name_plural}
    lines = [
        [f"{bound.label}: {words}" for bound, words in row] for row in rows
    ]
    entered = "; ".join(", ".join(row) for row in lines)
    message: Any
    if len(entered) > QUOTED:
        message = to_copy(
            SECTION_GONE_TO_COPY % section,
            text="\n\n".join("\n".join(row) for row in lines),
        )
    else:
        message = SECTION_GONE % {**section, "entered": entered}
    return ValidationError(message, code="section_gone")
