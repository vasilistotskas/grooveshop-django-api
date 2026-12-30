"""Exercises page_config/migrations/0052_privacy_reading_record_note.

The rollout of revision 18 of the platform's legal text: the note inside the
daily reading box says the section also stays while reading records are kept.
The rule 0032 set holds in both languages: a translation still on the
platform's text is rewritten, a merchant's text is never touched, and the page
is stamped only when the platform owns every translation of it.
"""

import importlib

import pytest
from django.apps import apps as live_apps
from django.db import transaction
from django.test import TestCase
from django_tenants.utils import get_public_schema_name, tenant_context

from core.utils.sanitize import sanitize_html
from page_config.content_pages import pending_legal_reviews
from page_config.legal_disclosures import served_body
from page_config.legal_documents import current_legal_revision
from page_config.legal_texts import PRIVACY, PRIVACY_READING_STREAK
from page_config.models import ContentPage, ContentPageTranslation
from tests.utils.concurrency import in_thread
from tests.utils.privacy import (
    LANGUAGES,
    SCHEMA,
    SchemaEditor,
    make_tenant,
    render,
    seed,
    stored,
)

migration_module = importlib.import_module(
    "page_config.migrations.0052_privacy_reading_record_note"
)


def _run(schema_name: str = SCHEMA) -> None:
    migration_module.correct_reading_note(live_apps, SchemaEditor(schema_name))


def _previous(language: str) -> str:
    return render(migration_module.PREVIOUS[language])


def _current(language: str) -> str:
    return render(migration_module.CURRENT[language])


def test_the_new_text_is_the_live_document_at_its_revision():
    """New stores are seeded from ``legal_texts``; migrated stores get the
    migration's copy. Both must be the same text at the same revision."""
    assert (migration_module.REVISION, migration_module.CURRENT) == (
        current_legal_revision("privacy"),
        PRIVACY,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_only_the_note_inside_the_box_changes(language):
    previous = migration_module.PREVIOUS[language]
    current = migration_module.CURRENT[language]
    note = PRIVACY_READING_STREAK[language]

    assert current != previous
    assert current.count(note) == 1
    assert current.replace(note, migration_module._PREVIOUS_NOTE[language]) == (
        previous
    )
    assert sanitize_html(_current(language)) == _current(language)


@pytest.mark.django_db
@pytest.mark.parametrize("language", LANGUAGES)
def test_shoppers_read_the_same_text_before_and_after(language):
    with tenant_context(make_tenant()):
        assert served_body(
            _current(language), language=language
        ) == served_body(_previous(language), language=language)


class TestPrivacyReadingRecordNote(TestCase):
    def setUp(self):
        make_tenant()

    def test_rewrites_and_stamps_untouched_text_keeping_its_date(self):
        page = seed(
            *((language, _previous(language)) for language in LANGUAGES),
            revision=17,
        )
        dated = ContentPage.objects.get(pk=page.pk).updated_at

        for _ in range(2):
            _run()

            assert stored() == (
                {language: _current(language) for language in LANGUAGES},
                18,
            )
        assert ContentPage.objects.get(pk=page.pk).updated_at == dated

    def test_keeps_the_identity_the_text_was_written_for(self):
        """A text seeded before the store had its domain names the platform's:
        the page's date stays, so nothing but the note may change."""
        identity = migration_module._SERVER_LOGS._fallback_identity()
        render_for = migration_module._SERVER_LOGS._render
        seed(
            ("el", render_for(migration_module.PREVIOUS["el"], *identity)),
            revision=17,
        )

        _run()

        assert stored() == (
            {"el": render_for(migration_module.CURRENT["el"], *identity)},
            18,
        )

    def test_an_edited_text_is_kept_and_left_to_review(self):
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)
        seed(("el", edited), revision=17)

        _run()

        assert stored() == ({"el": edited}, 17)
        assert [
            (page.slug, update.revision, update.sections)
            for page, update in pending_legal_reviews()
        ] == [("privacy", 18, PRIVACY_READING_STREAK)]

    def test_a_merchant_translation_keeps_the_page_flagged(self):
        own = "<p>Our own privacy policy.</p>"
        seed(("el", _previous("el")), ("en", own), revision=17)

        _run()

        assert stored() == ({"el": _current("el"), "en": own}, 17)

    def test_skips_a_page_already_at_its_revision(self):
        seed(("el", _previous("el")), revision=18)

        _run()

        assert stored() == ({"el": _previous("el")}, 18)

    def test_skips_the_public_schema(self):
        host, store = migration_module._SERVER_LOGS._fallback_identity()
        seeded = migration_module._SERVER_LOGS._render(
            migration_module.PREVIOUS["el"], host, store
        )
        seed(("el", seeded), revision=17)

        _run(get_public_schema_name())

        assert stored() == ({"el": seeded}, 17)


def _run_in_a_transaction() -> None:
    with transaction.atomic():
        _run()


@pytest.mark.django_db(transaction=True)
def test_an_edit_saved_while_it_runs_is_kept():
    """The previous release serves meanwhile, its admin too: the migration
    waits for a save already under way and reads what it wrote."""
    make_tenant()
    page = seed(("el", _previous("el")), revision=17)
    edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)

    failures: list[BaseException] = []
    with transaction.atomic():
        ContentPage.objects.select_for_update().get(pk=page.pk)
        ContentPageTranslation.objects.filter(master=page).update(body=edited)
        migration = in_thread(_run_in_a_transaction, failures)
        blocked = migration.blocked_within(10)
    migration.finish(30)

    assert (failures, blocked) == ([], True)
    assert stored() == ({"el": edited}, 17)
