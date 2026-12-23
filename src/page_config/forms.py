"""The store admin's forms for the content pages.

Both keep a page saved from what someone was shown from undoing, or
clearing, what they were not. A page changes under an open form: a platform
update rewrites its text (the data migrations of ``LEGAL_TEXT_UPDATES``)
or a colleague saves it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from django import forms
from django.contrib.admin import helpers
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from parler.forms import TranslatableModelForm
from unfold.forms import ActionForm

from core.fields.rich_text import stored_rich_text
from page_config.legal_documents import LEGAL_TEXT_UPDATES


class ContentPageForm(TranslatableModelForm):
    """Saves a page only over the version it showed.

    The form carries a digest of what the page held when it was opened: the
    page's own fields and its text in the form's language. A save compares it
    with what the page holds now, so ``ContentPageAdmin.changeform_view``
    locks the row before the page is read. A change to another language is
    none of this form's: it saves its own language alone.

    What the page already holds is saved whatever the form showed: the second
    of two clicks on Save follows the first, and was not refused for it.

    A refused form keeps the digest it was posted with, so saving it again is
    refused again. A form with no digest was opened before the release that
    added it, and says nothing of what it showed.
    """

    shown_version = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # ``initial`` is what the page holds: the values a form opened now
        # would show, in its language.
        held = json.dumps(self.initial, sort_keys=True, ensure_ascii=False)
        self.initial["shown_version"] = hashlib.sha256(
            held.encode()
        ).hexdigest()

    def clean(self):
        super().clean()
        if (
            self.instance.pk is not None
            and self.cleaned_data.get("shown_version")
            != self.initial["shown_version"]
            and self._changes_the_page()
        ):
            raise ValidationError(PAGE_CHANGED, code="page_changed")
        return self.cleaned_data

    def _changes_the_page(self) -> bool:
        """Whether a save would write another value than the page holds."""
        return any(
            name not in self.cleaned_data
            or _as_stored(name, self.cleaned_data[name])
            != _as_stored(name, self.initial.get(name))
            for name in self.fields
            if name != "shown_version"
        )


def _as_stored(name: str, value: Any) -> Any:
    return stored_rich_text(value) if name == "body" and value else value


def newest_legal_revision() -> int:
    """The newest legal text update this release knows, of any document."""
    return max(update.revision for update in LEGAL_TEXT_UPDATES)


class ContentPageActionForm(ActionForm, helpers.ActionForm):
    """The list's actions, with the newest legal text update there was when
    the list was opened: "reviewed" says so of the updates its reader could
    see, not of one a release brought since.

    Unfold's form is not Django's, whose type ``ModelAdmin.action_form`` has.
    """

    newest_legal_revision = forms.IntegerField(
        widget=forms.HiddenInput,
        label="",
        required=False,
        initial=newest_legal_revision,
    )


PAGE_CHANGED = _(
    "Your changes were not saved: the page has changed, or the platform was "
    "updated, since you opened it. What you wrote is still here. Copy it, "
    "open the page again from the list and add it to the text you find there."
)

LEGAL_UPDATE_SINCE = _(
    "No page was marked as reviewed: the platform has been updated since you "
    "opened this list. Open the page, check whether there is a new text to "
    "review, then mark it again."
)
