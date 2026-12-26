"""The store admin's form for the list of the content pages."""

from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _
from unfold.forms import ActionForm

from page_config.legal_documents import LEGAL_TEXT_UPDATES


def newest_legal_revision() -> int:
    """The newest legal text update this release knows, of any document."""
    return max(update.revision for update in LEGAL_TEXT_UPDATES)


class ContentPageActionForm(ActionForm):
    """The list's actions, with the newest legal text update there was when
    the list was opened: "reviewed" says so of the updates its reader could
    see, not of one a release brought since.
    """

    newest_legal_revision = forms.IntegerField(
        widget=forms.HiddenInput,
        label="",
        required=False,
        initial=newest_legal_revision,
    )


LEGAL_UPDATE_SINCE = _(
    "No page was marked as reviewed: the platform has been updated since you "
    "opened this list. Open the page, check whether there is a new text to "
    "review, then mark it again."
)
