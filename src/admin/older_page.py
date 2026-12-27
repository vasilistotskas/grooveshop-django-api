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
- boxes that say one thing together, a quantity and its unit, are judged as
  one: a form names them in ``judged_together``, a tuple of tuples of names,
  and always shows them together;
- one that moved to the value that was typed is saved: the second of two
  clicks on Save;
- one the page did not show (a release added it since) keeps its value of now.

A whole section can come or go while the page is open. One that came was not
on the page: nothing of it is asked for or saved, and a page that comes back
refused shows it as it is now. What was entered in one that went is told on
the page's own form (``admin.gone_sections``).

A page that does not say what it showed was opened before the release that
added this: any value of it that is not the one of now is refused.

``admin.base.BaseModelAdmin`` puts this on every form, and holds the row from
before it is read to the commit (``admin.mixins.RowLockedOnSaveAdmin``).

A box or a tick that takes something away is asked about once when what it
takes away is not what the page showed: "Clear" beside a file that was
replaced, and "Delete" of an inline's row that was rewritten.

Left alone: a chosen file, which is always meant (the box is empty until
somebody chooses one, so that a page never posts an old one); and a hidden
box, which nobody edits and which holds what a form says of itself
(``blog.admin.series.SeriesPartForm``).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any, NamedTuple

from django import forms
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.contrib.auth import get_permission_codename
from django.core.exceptions import ValidationError
from django.db import models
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
    rf"\s*(</?(?:{'|'.join(sorted(BLOCKS | _TABLE_PARTS))})\b[^>]*>)\s*"
)
#: Where one paragraph ends and the next begins, white space included.
_PARAGRAPH = re.compile(r"(?:\s*</?p>\s*)+")
_EDITORS_NAME = {"b": "strong", "i": "em"}
_BOLD_OR_ITALIC = re.compile(r"<(/?)(b|i)>")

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

FILE_MOVED = _(
    "Nothing is saved yet. You chose to remove this file, but another one may "
    "have taken its place while the page was open. The page shows the file of "
    "now: choose to remove it again if it should still go. Everything else "
    "you typed is still here."
)

ROW_MOVED = _(
    "Nothing is saved yet. You marked this row for deletion, but it changed "
    "while the page was open: %(what)s. It shows what it holds now: mark it "
    "again if it should still go. Everything else you typed is still here."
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


def read_by[Form: OlderPageForm](form: type[Form], person: Any) -> type[Form]:
    """*form* as *person* fills it in: a refusal names what they may see."""
    return type(form)(
        form.__name__,
        (form,),
        {"__module__": form.__module__, "person": person},
    )


class GoneSection(NamedTuple):
    """A section with entries that is no longer on the page."""

    #: What the names of its boxes begin with.
    prefix: str
    refusal: ValidationError


class RefusedWholeForm(forms.BaseModelForm):
    """A form that can refuse an older page as a whole, for what no box of its
    own holds. It then says so alone: what was typed stays in its box, to copy
    from, and no box has a word of its own."""

    def is_refused_whole(self) -> bool:
        raise NotImplementedError


class OlderPageForm(forms.BaseModelForm):
    #: Who fills the page in. A refusal names a row to somebody who may see
    #: rows of its kind, so to nobody while this is not said.
    person: Any = None
    #: The sections with entries that left the page, on its main form.
    gone_sections: tuple[GoneSection, ...] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: What the page says it showed, by field.
        self._says = self._what_the_page_says()
        #: Filled in from a page. One that code fills in showed nobody
        #: anything, and is no older than the row.
        is_a_page = isinstance(self.data, QueryDict)
        #: Edited here and moved in the row: what was typed, by field.
        self._contested: dict[str, Posted] = {}
        #: What the page posted in the boxes that are judged together, and
        #: those of them that were edited here.
        self._posted_together: dict[str, Posted] = {}
        self._edited_together: set[str] = set()
        #: What the row holds is not what the page showed: the names of the
        #: boxes and files.
        self._moved: list[str] = []
        #: Files to remove that are not the ones the page showed.
        self._clears_another: list[str] = []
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
        #: What was edited in such a row.
        self._edited_in_a_gone_row = (
            [
                *(
                    bound.name
                    for bound in self._boxes()
                    if self._is_edited(bound, self._typed(self._now(bound)))
                ),
                *self._files_brought(),
            ]
            if self._is_gone
            else []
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
        for bound in self._files():
            shown[bound.name] = _digest(bound.field, _file_of(bound))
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

    def _files(self) -> Iterator[forms.BoundField]:
        for bound in self:
            if isinstance(bound.field, forms.FileField) and not (
                bound.field.disabled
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

    def entered(self) -> list[forms.BoundField]:
        """The boxes and files that somebody edited here to what the row does
        not hold: what is lost when the form is not saved."""
        if self._is_gone:
            names = [] if self._is_to_go() else self._edited_in_a_gone_row
        elif self._was_to_fill_in():
            names = self.changed_data
        else:
            names = []
        return [self[name] for name in names if not self[name].is_hidden]

    def _was_to_fill_in(self) -> bool:
        """Whether the page had boxes for this form. A row that it only
        showed says nothing of itself (``templatetags.older_page``) and
        posts none, which is not the same as boxes that were emptied."""
        return self._says is not None or any(
            name in self.data
            for bound in self._boxes()
            for name in self._now(bound)
        )

    def entered_in_words(self, bound: forms.BoundField) -> str:
        if isinstance(bound.field, forms.FileField):
            if chosen := self.files.get(bound.html_name):
                return chosen.name
            # Django counts the box beside the file as an edit of it.
            return str(bound.field.widget.clear_checkbox_label)
        return _in_words(bound, self._typed(self._now(bound)))

    def may_see(self, model: type[models.Model]) -> bool:
        """Whether the person may see rows of *model*, as Django's admin asks
        it: who may change them may see them."""
        opts = model._meta
        return self.person is not None and any(
            self.person.has_perm(
                f"{opts.app_label}.{get_permission_codename(action, opts)}"
            )
            for action in ("view", "change")
        )

    def _has_moved(self, name: str, digest: str) -> bool:
        """Whether the row no longer holds what the page showed."""
        assert self._says is not None
        return self._says.get(name, digest) != digest

    def _files_brought(self) -> list[str]:
        return [
            bound.name
            for bound in self._files()
            if bound.html_name in self.files
        ]

    def _is_to_go(self) -> bool:
        """Whether "Delete" is ticked beside the row."""
        return bool(self.data.get(self.add_prefix(DELETION_FIELD_NAME)))

    def _groups(self) -> tuple[tuple[str, ...], ...]:
        """The names a form declares: what this class has stands before the
        form's own, so it is asked for past it."""
        return getattr(super(), "judged_together", ())

    # --- The save ---------------------------------------------------------

    def _bring_up_to_date(self) -> None:
        """Have the page post what one opened now would, with its edits."""
        together = {name for group in self._groups() for name in group}
        for bound in self._boxes():
            # A column whose default is a callable has Django's own hidden
            # copy of what the box showed, which ``shown`` replaces.
            bound.field.show_hidden_initial = False
            now = self._now(bound)
            typed = self._typed(now)
            digest = _digest(bound.field, now)
            if bound.name in together:
                self._posted_together[bound.name] = typed
                if _digest(bound.field, typed) != digest and (
                    self._says is None or self._is_edited(bound, typed)
                ):
                    self._edited_together.add(bound.name)
            if _digest(bound.field, typed) == digest:
                self._untouched.add(bound.name)
            elif self._says is not None and not self._is_edited(bound, typed):
                self._untouched.add(bound.name)
                self._post(now)
            elif self._says is None or self._has_moved(bound.name, digest):
                self._contested[bound.name] = typed
            if (
                bound.name in self._contested
                if self._says is None
                else self._has_moved(bound.name, digest)
            ):
                self._moved.append(bound.name)
        for bound in self._files():
            file = _file_of(bound)
            digest = _digest(bound.field, file)
            if self._says is not None and not self._has_moved(
                bound.name, digest
            ):
                continue
            if self._says is not None:
                self._moved.append(bound.name)
            if any(file.values()) and self._clears(bound):
                self._clears_another.append(bound.name)

    def _clears(self, bound: forms.BoundField) -> bool:
        """Whether "Clear" is ticked beside the file, and no other chosen."""
        widget = bound.field.widget
        return (
            isinstance(widget, forms.ClearableFileInput)
            and widget.clear_checkbox_name(bound.html_name) in self.data
            and bound.html_name not in self.files
        )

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

    def _own_data(self) -> QueryDict:
        """The forms of a page that is saved share its data
        (``RowLockedOnSaveAdmin``), so a formset that reads the main form's
        boxes reads what is written here (``shipping.admin``)."""
        data = self.data
        assert isinstance(data, QueryDict)
        if not data._mutable:
            # The page is read, not saved: a campaign's preview.
            self.data = data = data.copy()
        return data

    def _post(self, values: Posted) -> None:
        data = self._own_data()
        for name, value in values.items():
            data.setlist(name, value)

    def full_clean(self) -> None:
        if not (self.is_bound and self._is_gone):
            super().full_clean()
            return
        self._errors = ErrorDict(renderer=self.renderer)
        self.cleaned_data = {}
        if self._edited_in_a_gone_row and not self._is_to_go():
            self.add_error(None, ValidationError(ROW_GONE, code="row_gone"))
            if self._files_brought():
                self.add_error(
                    None, ValidationError(FILES_AGAIN, code="row_gone")
                )

    def _clean_fields(self) -> None:
        super()._clean_fields()
        if isinstance(self, RefusedWholeForm) and self.is_refused_whole():
            return
        gone = tuple(f"{section.prefix}-" for section in self.gone_sections)
        # One chosen in a section that went has no box to choose it again in.
        files_too = any(not name.startswith(gone) for name in self.files)
        for section in self.gone_sections:
            self.add_error(None, section.refusal)
        if self.gone_sections and files_too:
            self.add_error(
                None, ValidationError(FILES_AGAIN, code="section_gone")
            )
            files_too = False  # said once
        if self._moved and self.cleaned_data.get(DELETION_FIELD_NAME):
            self._ask_about_the_deletion()
            return
        for name in self._clears_another:
            self.add_error(name, ValidationError(FILE_MOVED, code="moved"))
        for names in self._to_judge():
            boxes = [self[name] for name in names]
            edited = [box for box in boxes if self._is_an_edit(box)]
            if not edited:
                continue
            refusal = self._refusal(boxes, files_too=files_too)
            files_too = False  # said once
            for box in boxes:
                # The box's own refusal, of a text that is no number say,
                # would leave out that the value moved.
                self.errors.pop(box.name, None)
                self.cleaned_data.pop(box.name, None)
                self._post(self._now(box))
            self.add_error(edited[0].name, refusal)

    def _to_judge(self) -> Iterator[tuple[str, ...]]:
        """The boxes both sides may have changed, those that say one thing
        together as one."""
        alone = dict.fromkeys(self._contested)
        for group in self._groups():
            names = tuple(
                name for name in group if name in self._posted_together
            )
            for name in names:
                alone.pop(name, None)
            if any(self._is_behind(self[name]) for name in names):
                yield names
        for name in alone:
            yield (name,)

    def _is_behind(self, bound: forms.BoundField) -> bool:
        """Whether the page posted another value than the row moved to."""
        return bound.name in self._moved and _digest(
            bound.field, self._posted_together[bound.name]
        ) != _digest(bound.field, self._now(bound))

    def _is_an_edit(self, bound: forms.BoundField) -> bool:
        """Whether it was edited here to what the row does not hold."""
        name = bound.name
        if name not in self._contested and name not in self._edited_together:
            return False
        return name not in self.cleaned_data or not self._holds_it_already(
            bound, self._now(bound)
        )

    def _ask_about_the_deletion(self) -> None:
        for name in self._contested:
            self.errors.pop(name, None)
            self._post(self._now(self[name]))
        del self.cleaned_data[DELETION_FIELD_NAME]
        self._own_data().pop(self.add_prefix(DELETION_FIELD_NAME))
        what = ", ".join(str(self[name].label) for name in self._moved)
        self.add_error(
            None, ValidationError(ROW_MOVED % {"what": what}, code="moved")
        )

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
        self, boxes: list[forms.BoundField], *, files_too: bool
    ) -> ValidationError:
        posted = self._contested | self._posted_together
        wrote = _all_in_words((box, posted[box.name]) for box in boxes)
        holds = _all_in_words((box, self._now(box)) for box in boxes)
        messages: list[Any]
        if any(_is_rich(box.field) for box in boxes):
            messages = [to_copy(TEXT_MOVED, rich=sanitize_html(wrote))]
        elif len(wrote) > QUOTED or len(holds) > QUOTED:
            messages = [to_copy(TEXT_MOVED, text=wrote)]
        else:
            message = NOT_KNOWN if self._says is None else MOVED
            messages = [message % {"typed": wrote, "now": holds}]
        if files_too:
            messages.append(FILES_AGAIN)
        return ValidationError(
            [ValidationError(message, code="moved") for message in messages]
        )


def _file_of(bound: forms.BoundField) -> Posted:
    name = getattr(bound.initial, "name", None)
    return {bound.html_name: [name] if name else []}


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
        "" if key is None else str(key)
        for key, _label in flatten_choices(widget.choices)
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
        # The editor writes the markup anew as the page opens: its spaces, a
        # line for each block, a paragraph around a text that has none, and
        # its own names for bold and italics. What is said stays the same.
        text = " ".join(sanitize_html(value).replace("&nbsp;", " ").split())
        text = _BOLD_OR_ITALIC.sub(
            lambda tag: f"<{tag[1]}{_EDITORS_NAME[tag[2]]}>", text
        )
        text = _PARAGRAPH.sub("\n", text)
        return _AROUND_A_BLOCK.sub(r"\1", text).strip()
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


def _all_in_words(boxes: Iterable[tuple[forms.BoundField, Posted]]) -> str:
    """What the boxes say together, the empty ones left out."""
    empty = gettext("empty")
    said = [_in_words(bound, posted) for bound, posted in boxes]
    return " ".join(words for words in said if words != empty) or empty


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
        values = _names(bound, values)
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


def _names(bound: forms.BoundField, values: list[str]) -> list[str]:
    """The rows by their names, or by their keys to somebody who may not see
    them: a key can be posted for a row the page never offered."""
    field, form = bound.field, bound.form
    assert isinstance(field, forms.ModelChoiceField)
    assert isinstance(form, OlderPageForm)
    offered = field.queryset
    assert offered is not None
    if not form.may_see(offered.model):
        return values
    try:
        rows = offered.filter(**{f"{field.to_field_name or 'pk'}__in": values})
        return [str(row) for row in rows]
    except ValueError, ValidationError:
        return values  # not a key: the form refuses it too


def to_copy(message: Any, **wrote: str) -> str:
    """*message*, with what somebody wrote below it: ``rich`` markup that is
    sanitised, or plain ``text``."""
    return render_to_string(
        "admin/older_page/you_wrote.html", {"message": message, **wrote}
    )
