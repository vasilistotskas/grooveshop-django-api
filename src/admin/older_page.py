"""A change page saved after its row moved on.

A page posts every box it holds, so one that was opened earlier posts the
values of then: saved as they are, they undo what a colleague, an order or a
task wrote meanwhile (django#1401, django#1426). Each form of a change page,
the rows of its inlines among them, therefore says what it showed
(``OlderPageForm.shown``, drawn by ``admin/change_form.html``), and a save
goes field by field:

- one nobody edited keeps the value the row has now, and counts as unchanged;
- one that was edited while the row moved too is refused. The box then shows
  the value of now and the message holds what was typed, so saving again
  without looking undoes nothing;
- one that moved to the value that was typed is saved: the second of two
  clicks on Save;
- one the page did not show (a release added it since) keeps its value of now.

A page that does not say what it showed was opened before the release that
added this: any value of it that is not the one of now is refused.

``admin.base.BaseModelAdmin`` puts this on every form, and holds the row from
before it is read to the commit (``admin.mixins.RowLockedOnSaveAdmin``).

Left alone: a file, whose box is empty until somebody chooses one, so that a
page never posts an old one and a chosen one is always meant; and a hidden
box, which nobody edits and which holds what a form says of itself
(``blog.admin.series.SeriesPartForm``).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from django import forms
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.core.exceptions import ValidationError
from django.forms.formsets import DELETION_FIELD_NAME
from django.forms.models import ModelChoiceIterator
from django.forms.utils import ErrorDict
from django.http import QueryDict
from django.template.loader import render_to_string
from django.utils.choices import flatten_choices
from django.utils.crypto import salted_hmac
from django.utils.functional import cached_property
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from tinymce.widgets import TinyMCE
from unfold.contrib.forms.widgets import ArrayWidget

from core.fields.rich_text import stored_rich_text
from core.utils.html_text import BLOCKS
from core.utils.sanitize import sanitize_html

#: What a box posts: the values under each of its names.
type Posted = dict[str, list[str]]

#: A value up to this long is quoted in the message. A longer one that
#: somebody typed is drawn below it, whole, to copy from.
QUOTED = 100

_TABLE_PARTS = {"col", "colgroup", "tbody", "td", "tfoot", "th", "thead"}
#: White space that a page does not show.
_AROUND_A_BLOCK = re.compile(
    rf" ?(</?(?:{'|'.join(sorted(BLOCKS | _TABLE_PARTS))})\b[^>]*>) ?"
)

MOVED = _(
    "Nothing is saved yet. You wrote “%(typed)s”, but this changed to "
    "“%(now)s” while the page was open: a colleague changed it, or an order "
    "for example. The box shows the value of now: correct it if it is not "
    "right, then save again. Everything else you typed is still here."
)

NOT_KNOWN = _(
    "Nothing is saved yet. You wrote “%(typed)s”, and this is “%(now)s” now. "
    "The box shows the value of now: correct it if it is not right, then "
    "save again. Everything else you typed is still here."
)

TEXT_MOVED = _(
    "Nothing is saved yet. The box shows what it holds now, which may have "
    "changed while the page was open, and what you wrote is below. Copy from "
    "it what you still need, then save again. Everything else you typed is "
    "still here."
)

FILES_AGAIN = _(
    "Choose your new photos and files again: the browser does not keep them."
)

ROW_GONE = _(
    "Nothing is saved yet: this row was deleted while the page was open. "
    "Save again to leave it deleted. If you still need it, add it as a new "
    "row: what you wrote is still here to copy."
)


@functools.cache
def for_older_pages[Form: forms.BaseModelForm](form: type[Form]) -> type[Form]:
    """*form*, saving a page that was opened earlier as this module says."""
    if issubclass(form, OlderPageForm):
        return form
    return type(form)(
        form.__name__, (OlderPageForm, form), {"__module__": form.__module__}
    )


class OlderPageForm(forms.BaseModelForm):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: What the page says it showed, by field.
        self._says = self._what_the_page_says()
        #: Filled in from a page. One that code fills in showed nobody
        #: anything, and is no older than the row.
        is_a_page = isinstance(self.data, QueryDict)
        #: Edited here and moved in the row: what was typed, by field.
        self._contested: dict[str, Posted] = {}
        #: Boxes nobody edited here.
        self._untouched: set[str] = set()
        #: An inline's row that was on the page and is there no more. Never
        #: saved, so a page that says so of a new row gets nothing by it.
        self._is_gone = (
            self.prefix is not None
            and is_a_page
            and self._says is not None
            and not self._has_a_row()
        )
        self._edits_a_gone_row = self._is_gone and any(
            self._is_edited(bound, self._typed(self._now(bound)))
            for bound in self._boxes()
        )
        if is_a_page and self._has_a_row():
            self._bring_up_to_date()

    # --- What the page showed -------------------------------------------

    @property
    def shown_name(self) -> str:
        return self.add_prefix("_shown")

    def shown(self) -> str:
        """What the page shows, as it is drawn: a digest for each box, or
        nothing without a box or a row it could fall behind."""
        if not (self._has_a_row() or self._is_gone):
            return ""
        shown = {}
        for bound in self._boxes():
            holds = self._now(bound)
            if self._is_gone:
                # Said again with what was typed: saved once more as it is,
                # the row stays deleted.
                holds = self._typed(holds)
            shown[bound.name] = _digest(bound.field, holds)
        return json.dumps(shown, separators=(",", ":")) if shown else ""

    def _what_the_page_says(self) -> dict[str, Any] | None:
        try:
            says = json.loads(self.data.get(self.shown_name) or "")
        except ValueError:
            return None
        return says if isinstance(says, dict) else None

    def _has_a_row(self) -> bool:
        return self.instance.pk is not None and not self.instance._state.adding

    def _boxes(self) -> Iterator[forms.BoundField]:
        """The fields somebody can type in, files aside."""
        for bound in self:
            field = bound.field
            if not (
                field.disabled
                or field.widget.is_hidden
                or isinstance(field, forms.FileField)
            ):
                yield bound

    def _now(self, bound: forms.BoundField) -> Posted:
        """What the row holds, as the box would post it."""
        return _posted(bound, bound.initial)

    def _typed(self, names: Posted) -> Posted:
        data = self.data
        assert isinstance(data, QueryDict)
        return {name: data.getlist(name) for name in names}

    def _is_edited(self, bound: forms.BoundField, typed: Posted) -> bool:
        """Whether *typed* is not what the page showed. A field the page did
        not have was edited by nobody."""
        assert self._says is not None
        shown = self._says.get(bound.name)
        return shown is not None and shown != _digest(bound.field, typed)

    # --- The save ---------------------------------------------------------

    def _bring_up_to_date(self) -> None:
        """Have the page post what one opened now would, with its edits."""
        for bound in self._boxes():
            # A column whose default is a callable has Django's own hidden
            # copy of what the box showed, which ``shown`` replaces.
            bound.field.show_hidden_initial = False
            now = self._now(bound)
            typed = self._typed(now)
            digest = _digest(bound.field, now)
            if _digest(bound.field, typed) == digest:
                self._untouched.add(bound.name)
            elif self._says is not None and not self._is_edited(bound, typed):
                self._untouched.add(bound.name)
                self._post(now)
            elif self._says is None or self._says[bound.name] != digest:
                self._contested[bound.name] = typed

    @cached_property
    def changed_data(self) -> list[str]:
        """What the history says was changed. Django compares with the row,
        so that a unit beside an empty box, or a text the editor wrote in
        another way, counts as an edit."""
        if self._is_gone:
            return []
        return [
            name for name in super().changed_data if name not in self._untouched
        ]

    def _post(self, values: Posted) -> None:
        """The forms of a page that is saved share its data
        (``RowLockedOnSaveAdmin``), so a formset that reads the main form's
        boxes reads these (``shipping.admin``)."""
        data = self.data
        assert isinstance(data, QueryDict)
        if not data._mutable:
            # The page is read, not saved: a campaign's preview.
            self.data = data = data.copy()
        for name, value in values.items():
            data.setlist(name, value)

    def full_clean(self) -> None:
        if not (self.is_bound and self._is_gone):
            super().full_clean()
            return
        self._errors = ErrorDict(renderer=self.renderer)
        self.cleaned_data = {}
        if self._edits_a_gone_row and not self.data.get(
            self.add_prefix(DELETION_FIELD_NAME)
        ):
            self.add_error(None, ValidationError(ROW_GONE, code="row_gone"))

    def _clean_fields(self) -> None:
        super()._clean_fields()
        files_too = bool(self.files)
        for name, typed in self._contested.items():
            bound = self[name]
            now = self._now(bound)
            if name in self.cleaned_data and self._holds_it_already(bound, now):
                continue
            # The box's own refusal, of a text that is no number say, would
            # leave out that the value moved.
            self.errors.pop(name, None)
            self.add_error(
                name, self._refusal(bound, typed, now, files_too=files_too)
            )
            files_too = False  # said once
            self._post(now)

    def _holds_it_already(self, bound: forms.BoundField, now: Posted) -> bool:
        """Whether the row holds what was typed, as the form reads it (``12``
        is ``12.00``) or as it would store it (a code in capitals)."""
        cleaned = self.cleaned_data[bound.name]
        if _is_rich(bound.field) and cleaned:
            cleaned = stored_rich_text(cleaned)
        return not bound.field.has_changed(bound.initial, bound.data) or (
            _digest(bound.field, _posted(bound, cleaned))
            == _digest(bound.field, now)
        )

    def _refusal(
        self,
        bound: forms.BoundField,
        typed: Posted,
        now: Posted,
        *,
        files_too: bool,
    ) -> ValidationError:
        wrote, holds = _in_words(bound, typed), _in_words(bound, now)
        messages: list[Any]
        if _is_rich(bound.field):
            messages = [_to_copy(rich=sanitize_html(wrote))]
        elif len(wrote) > QUOTED or len(holds) > QUOTED:
            messages = [_to_copy(text=wrote)]
        else:
            message = NOT_KNOWN if self._says is None else MOVED
            messages = [message % {"typed": wrote, "now": holds}]
        if files_too:
            messages.append(FILES_AGAIN)
        return ValidationError(
            [ValidationError(message, code="moved") for message in messages]
        )


def _posted(bound: forms.BoundField, value: Any) -> Posted:
    """What a browser sends for the box of *bound* when it shows *value*."""
    field = bound.field
    return _widget_posts(
        field.widget, bound.html_name, field.prepare_value(value)
    )


def _widget_posts(widget: forms.Widget, name: str, value: Any) -> Posted:
    if isinstance(widget, RelatedFieldWidgetWrapper):
        widget = widget.widget
    if isinstance(widget, ArrayWidget):
        # One box for each item, all of one name.
        return {name: [str(item) for item in widget.decompress(value)]}
    if isinstance(widget, forms.MultiWidget):
        boxes: Any = widget  # the stubs leave ``widgets_names`` out
        parts = (
            value
            if isinstance(value, list | tuple)
            else widget.decompress(value)
        )
        posts: Posted = {}
        for suffix, part_widget, part in zip(
            boxes.widgets_names, boxes.widgets, parts, strict=True
        ):
            posts |= _widget_posts(part_widget, name + suffix, part)
        return posts
    if isinstance(widget, forms.CheckboxInput):
        return {name: ["on"] if widget.check_test(value) else []}
    if isinstance(widget, forms.PasswordInput) and not widget.render_value:
        return {name: []}
    shown = widget.format_value(value)
    if isinstance(shown, list | tuple):
        return {name: _chosen(widget, [str(item) for item in shown])}
    return {name: [] if shown is None else [str(shown)]}


def _chosen(widget: forms.Widget, values: list[str]) -> list[str]:
    """A list of one choice with none chosen posts its first: the currency of
    a price nobody filled in. One of the rows of a table has an empty line
    first, and is not read for this."""
    if (
        not isinstance(widget, forms.Select)
        or widget.allow_multiple_selected
        or isinstance(widget.choices, ModelChoiceIterator)
    ):
        return values
    offered = [
        str(key or "") for key, _label in flatten_choices(widget.choices)
    ]
    return values if set(values) & set(offered) else offered[:1]


def _digest(field: forms.Field, posted: Posted) -> str:
    """The same for the same value, however the browser or the editor writes
    it. Keyed: it stands in the page, and may be of a short secret."""
    values = {
        name: [text for value in values if (text := _plain(field, value))]
        for name, values in posted.items()
    }
    return salted_hmac(
        __name__, json.dumps(values), algorithm="sha256"
    ).hexdigest()[:16]


def _plain(field: forms.Field, value: str) -> str:
    if _is_rich(field):
        # The editor writes the markup anew as the page opens: its spaces,
        # and a line for each block.
        text = " ".join(sanitize_html(value).replace("&nbsp;", " ").split())
        return _AROUND_A_BLOCK.sub(r"\1", text)
    if isinstance(field, forms.JSONField):
        # So does the form that edits a JSON value by its schema.
        try:
            return json.dumps(json.loads(value), sort_keys=True)
        except ValueError:
            return value
    # A browser sends a new line as two characters.
    return "\n".join(value.splitlines()).strip()


def _is_rich(field: forms.Field) -> bool:
    return isinstance(field.widget, TinyMCE)


def _in_words(bound: forms.BoundField, posted: Posted) -> str:
    """*posted* as the page shows it: a name for a choice, not its key."""
    field = bound.field
    values = [value for part in posted.values() for value in part if value]
    if isinstance(field, forms.MultiValueField) and not any(
        next(iter(posted.values()))
    ):
        return gettext("empty")  # a currency or a unit alone is no value
    if isinstance(field, forms.BooleanField):
        return gettext("Yes") if values else gettext("No")
    if isinstance(field, forms.ModelChoiceField):
        values = _names(field, values)
        return ", ".join(values) or gettext("empty")
    if isinstance(field, forms.ChoiceField):
        labels = {str(key): str(label) for key, label in _choices(field)}
        values = [labels.get(value, value) for value in values]
        return ", ".join(values) or gettext("empty")
    if isinstance(field.widget, ArrayWidget):
        return ", ".join(values) or gettext("empty")
    return " ".join(values) or gettext("empty")


def _choices(field: forms.ChoiceField) -> Iterable[tuple[Any, Any]]:
    return flatten_choices(field.choices)


def _names(field: forms.ModelChoiceField, values: list[str]) -> list[str]:
    offered = field.queryset
    assert offered is not None
    try:
        rows = offered.filter(**{f"{field.to_field_name or 'pk'}__in": values})
        return [str(row) for row in rows]
    except ValueError, ValidationError:
        return values  # not a key: the form refuses it too


def _to_copy(**wrote: str) -> str:
    return render_to_string(
        "admin/older_page/you_wrote.html", {"message": TEXT_MOVED, **wrote}
    )
