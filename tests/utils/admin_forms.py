"""What an admin form shows, posted back: a save as a staff member sends it."""

from __future__ import annotations

from django import forms
from django.http.response import HttpResponseBase
from django.test import Client


def form_data(form: forms.BaseForm) -> dict[str, object]:
    """The values *form* shows, under the names a browser posts them."""
    data: dict[str, object] = {}
    for field in form:
        value = field.value()
        widget = field.field.widget
        if isinstance(widget, forms.MultiWidget):
            parts = (
                value
                if isinstance(value, (list, tuple))
                else widget.decompress(value)
            )
            for suffix, part in zip(widget.widgets_names, parts, strict=True):
                if part is not None:
                    data[f"{field.html_name}{suffix}"] = part
        elif value is not None:
            # A phone is posted in international form, as the widget shows
            # one of another country.
            data[field.html_name] = getattr(value, "as_e164", value)
        if field.field.show_hidden_initial:
            data[field.html_initial_name] = field.initial
    return data


def submit_change_page(
    client: Client,
    url: str,
    *,
    inline_changes: dict[str, object] | None = None,
    **changes,
) -> HttpResponseBase:
    """Open the change page at *url* and save it with *changes*: the main
    form, every inline's forms and their management forms, as shown.
    *inline_changes* sets a field of each inline form that has it (a tuple
    for a composite field, one part per widget)."""
    page = client.get(url)
    assert page.status_code == 200, page.status_code
    data = form_data(page.context["adminform"].form)
    for inline in page.context["inline_admin_formsets"]:
        formset = inline.formset
        data.update(form_data(formset.management_form))
        for form in formset.forms:
            data.update(form_data(form))
            for name, value in (inline_changes or {}).items():
                if name not in form.fields:
                    continue
                if isinstance(value, tuple):
                    # A composite field (a money field: amount, currency).
                    widget = form.fields[name].widget
                    for suffix, part in zip(
                        widget.widgets_names, value, strict=True
                    ):
                        data[f"{form.add_prefix(name)}{suffix}"] = part
                else:
                    data[form.add_prefix(name)] = value
    data.update(changes)
    return client.post(url, data)
