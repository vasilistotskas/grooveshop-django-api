"""What an admin form shows, posted back: a save as a staff member sends it."""

from __future__ import annotations

from html.parser import HTMLParser

from django import forms
from django.http.response import HttpResponse, HttpResponseBase
from django.test import Client
lazy from django.test.client import _MonkeyPatchedWSGIResponse

from admin.older_page import OlderPageForm


class _Page(HTMLParser):
    """The boxes of a change page, as a browser reads them."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: dict[str, list[str]] = {}
        self._in_form = False
        self._textarea: str | None = None
        #: The open select: its name, whether it takes several, its options.
        self._select: tuple[str, bool, list[tuple[str, bool]]] | None = None

    def _add(self, name: str, value: str) -> None:
        self.posts.setdefault(name, []).append(value)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and (a.get("id") or "").endswith("_form"):
            self._in_form = True
        name = a.get("name")
        if not self._in_form or "disabled" in a:
            return
        if tag == "option" and self._select:
            self._select[2].append((a.get("value") or "", "selected" in a))
        elif not name:
            return
        elif tag == "input":
            kind = a.get("type", "text")
            if kind in ("checkbox", "radio"):
                if "checked" in a:
                    self._add(name, a.get("value") or "on")
            elif kind not in ("submit", "button", "file", "image"):
                self._add(name, a.get("value") or "")
        elif tag == "textarea":
            self._textarea = name
            self._add(name, "")
        elif tag == "select":
            self._select = (name, "multiple" in a, [])

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False
        elif tag == "textarea":
            self._textarea = None
        elif tag == "select" and self._select:
            name, several, options = self._select
            chosen = [value for value, selected in options if selected]
            if not several:
                # The first, when the page selects none.
                chosen = chosen[-1:] or [value for value, _ in options][:1]
            for value in chosen:
                self._add(name, value)
            self._select = None

    def handle_data(self, data):
        if self._textarea:
            self.posts[self._textarea][-1] += data


def browser_posts(response: HttpResponseBase) -> dict[str, list[str]]:
    """What a browser posts from the change page in *response*, saved
    untouched. No file and no script runs."""
    assert isinstance(response, HttpResponse)
    page = _Page()
    page.feed(response.content.decode())
    return {
        name: [
            "\r\n".join(
                value.replace("\r\n", "\n")
                .replace("\r", "\n")
                .removeprefix("\n")
                .split("\n")
            )
            for value in values
        ]
        for name, values in page.posts.items()
    }


def shown_by(client: Client, url: str) -> dict[str, list[str]]:
    """What the change page at *url* says it showed (``admin.older_page``),
    for a test that posts boxes of its own."""
    return {
        name: values
        for name, values in browser_posts(client.get(url)).items()
        if name.endswith("_shown")
    }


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
        elif isinstance(widget, forms.CheckboxInput):
            if widget.check_test(value):
                data[field.html_name] = "on"
        elif value is not None:
            # A phone is posted in international form, as the widget shows
            # one of another country.
            data[field.html_name] = getattr(value, "as_e164", value)
        if field.field.show_hidden_initial:
            data[field.html_initial_name] = field.initial
    if isinstance(form, OlderPageForm) and (shown := form.shown()):
        data[form.shown_name] = shown
    return data


def submit_change_page(
    client: Client,
    url: str,
    *,
    inline_changes: dict[str, object] | None = None,
    **changes,
) -> _MonkeyPatchedWSGIResponse:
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
