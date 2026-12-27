"""What each form of a change page showed (``admin.older_page``)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from django import forms, template

from admin.older_page import OlderPageForm

register = template.Library()


@register.simple_tag(takes_context=True)
def shown_by_the_page(context: template.Context) -> list[tuple[str, str]]:
    """The hidden boxes of the page: their names and values. None where the
    page only shows its row and saves nothing, nor for a section that only
    shows its rows."""
    if not context["has_change_permission"]:
        return []
    return [
        (form.shown_name, shown)
        for form in _forms(context)
        if isinstance(form, OlderPageForm) and (shown := form.shown())
    ]


def _forms(context: template.Context) -> Iterator[Any]:
    main: forms.BaseForm = context["adminform"].form
    yield main
    # The history's page has none.
    for inline in context.get("inline_admin_formsets") or ():
        if inline.has_change_permission or inline.has_delete_permission:
            yield from inline.formset.initial_forms
