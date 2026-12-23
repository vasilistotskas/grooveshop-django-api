"""The admin is Greek-first: every message in the Greek catalogues is
translated and none is fuzzy (gettext ignores a fuzzy entry, so the
admin shows the English msgid). English is the source language.

Two catalogues: the project's own, and the one for django-unfold's
strings (``manage.py makemessages_unfold``), which Unfold does not ship."""

from __future__ import annotations

import shutil
from pathlib import Path

import polib
import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.utils import translation

from core.management.commands import makemessages_unfold
from core.utils.po_catalogue import canonical_text

MESSAGES = Path("el") / "LC_MESSAGES" / "django.po"
CATALOGUES = {
    "project": Path(settings.SRC_DIR) / "locale" / MESSAGES,
    "unfold": Path(settings.UNFOLD_LOCALE_PATH) / MESSAGES,
}


def _live_entries(catalogue: Path):
    return [
        entry for entry in polib.pofile(str(catalogue)) if not entry.obsolete
    ]


@pytest.mark.parametrize("catalogue", CATALOGUES.values(), ids=CATALOGUES)
def test_every_greek_message_is_translated(catalogue):
    untranslated = [
        entry.msgid[:80]
        for entry in _live_entries(catalogue)
        if not entry.translated() and "fuzzy" not in entry.flags
    ]
    assert untranslated == []


@pytest.mark.parametrize("catalogue", CATALOGUES.values(), ids=CATALOGUES)
def test_no_greek_message_is_fuzzy(catalogue):
    fuzzy = [
        entry.msgid[:80]
        for entry in _live_entries(catalogue)
        if "fuzzy" in entry.flags
    ]
    assert fuzzy == []


def test_every_unfold_plural_reads_greek(tmp_path, monkeypatch):
    """Unfold looks some texts up as plurals that Django's catalogue holds
    as two single ones, where gettext finds no plural. Every plural of the
    installed Unfold, whichever catalogue serves it, for one and for more."""
    (tmp_path / MESSAGES).parent.mkdir(parents=True)
    monkeypatch.setattr(
        makemessages_unfold.Command,
        "_drop_strings_django_translates",
        lambda self, locale: None,
    )
    with override_settings(UNFOLD_LOCALE_PATH=str(tmp_path)):
        call_command("makemessages_unfold", locale=["el"], verbosity=0)
    plurals = [
        (entry.msgid, entry.msgid_plural)
        for entry in _live_entries(tmp_path / MESSAGES)
        if entry.msgid_plural
    ]
    assert (
        "Please correct the error below.",
        "Please correct the errors below.",
    ) in plurals

    with translation.override("el"):
        english = [
            text
            for one, more in plurals
            for text in (
                translation.ngettext(one, more, 1),
                translation.ngettext(one, more, 2),
            )
            if text in {one, more}
        ]

    assert english == []


def test_the_unfold_catalogue_covers_the_installed_unfold(tmp_path):
    """An Unfold upgrade that adds strings fails here until
    ``makemessages_unfold -l el`` is run and the new strings translated.

    One way only: what xgettext finds depends on its version (before
    gettext 0.23 it skips calls inside f-strings, such as Unfold's
    ``f"{_('Welcome')} {username}"``), so the catalogue, regenerated
    with a current gettext, may hold strings an older one misses."""
    copy = tmp_path / MESSAGES
    copy.parent.mkdir(parents=True)
    shutil.copy(CATALOGUES["unfold"], copy)

    with override_settings(UNFOLD_LOCALE_PATH=str(tmp_path)):
        call_command("makemessages_unfold", locale=["el"], verbosity=0)

    def messages(path: Path) -> set[tuple[str | None, str]]:
        return {(entry.msgctxt, entry.msgid) for entry in _live_entries(path)}

    assert messages(copy) - messages(CATALOGUES["unfold"]) == set()


@pytest.mark.parametrize(
    "catalogue",
    sorted((Path(settings.SRC_DIR) / "locale").glob("*/LC_MESSAGES/*.po")),
    ids=lambda path: path.parent.parent.name,
)
def test_the_catalogue_is_in_canonical_form(catalogue):
    """Sorted, with no source locations: two PRs that add different messages
    then touch different lines and merge cleanly.

    Fix it with ``uv run python manage.py makemessages -l el -l en``,
    which writes this form (``src/core/utils/po_catalogue.py``)."""
    assert catalogue.read_text(encoding="utf-8") == canonical_text(catalogue)


SOURCE_EXTENSIONS = {".py", ".html", ".txt"}


def _copy_translatable_source(destination: Path) -> None:
    """What ``makemessages`` would scan from the project root, minus every
    ``locale`` directory, so the catalogue under test is the copy's own.

    It cannot run in place: it finds the real ``locale`` directory while
    walking the tree and writes there, whatever ``LOCALE_PATHS`` says."""
    root = Path(settings.BASE_DIR)
    for directory, subdirectories, filenames in root.walk():
        subdirectories[:] = [
            name
            for name in subdirectories
            if not name.startswith(".") and name != "locale"
        ]
        target = destination / directory.relative_to(root)
        for name in filenames:
            if Path(name).suffix in SOURCE_EXTENSIONS:
                target.mkdir(parents=True, exist_ok=True)
                shutil.copy(directory / name, target / name)


def test_the_project_catalogue_covers_the_source(tmp_path, monkeypatch):
    """A message added to the code must reach the Greek catalogue.

    ``test_every_greek_message_is_translated`` only sees entries already
    in the file, so a new ``_()`` that was never extracted passed it and
    reached the Greek admin in English. Extract the source into a copy
    of the catalogue, as ``makemessages -l el`` would; ``msgmerge`` then
    leaves every new message empty and every changed one fuzzy.

    One way only, as for Unfold: an older xgettext may miss strings, so
    this can under-report but never reports a string that is not there."""
    _copy_translatable_source(tmp_path)
    copy = tmp_path / "locale" / MESSAGES
    copy.parent.mkdir(parents=True)
    shutil.copy(CATALOGUES["project"], copy)

    monkeypatch.chdir(tmp_path)
    with override_settings(LOCALE_PATHS=[str(tmp_path / "locale")]):
        call_command("makemessages", locale=["el"], verbosity=0)

    missing = [
        entry.msgid[:80]
        for entry in _live_entries(copy)
        if entry.msgid and (not entry.translated() or "fuzzy" in entry.flags)
    ]
    assert missing == []
