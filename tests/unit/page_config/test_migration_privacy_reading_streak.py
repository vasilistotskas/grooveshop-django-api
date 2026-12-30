"""Exercises page_config/migrations/0051_privacy_reading_streak.

The rollout of revision 17 of the platform's legal text: the privacy policy
describes daily reading while the store rewards it. The rule 0032 set holds in
both languages: a translation still on the platform's text is rewritten, a
merchant's text is never touched, and the page is stamped only when the
platform owns every translation of it.

Rows are written through the LIVE model, whose ``save()`` sanitises the body,
as ``seed_content_pages`` and the admin store them.
"""

import importlib
from unittest import mock

import pytest
from django.apps import apps as live_apps
from django.db import transaction
from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import translation
from django_tenants.utils import get_public_schema_name, tenant_context

from core.utils.sanitize import sanitize_html
from page_config.content_pages import pending_legal_reviews
from page_config.legal_disclosures import served_body
from page_config.legal_documents import current_legal_revision
from page_config.legal_texts import (
    PRIVACY,
    PRIVACY_NEWSLETTER_CHOICE,
    PRIVACY_READING_STREAK,
)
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
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)

migration_module = importlib.import_module(
    "page_config.migrations.0051_privacy_reading_streak"
)


def _run(schema_name: str = SCHEMA) -> None:
    migration_module.add_reading_streak(live_apps, SchemaEditor(schema_name))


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
def test_the_new_text_is_the_previous_one_with_the_section_added(language):
    added = PRIVACY_READING_STREAK[language]
    current = migration_module.CURRENT[language]

    assert current.count(f'{added}<section id="newsletter-choice">') == 1
    assert current.replace(added, "") == migration_module.PREVIOUS[language]


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_survives_the_sanitiser(language):
    """Otherwise a rewritten page would not equal the text a later rollout
    compares it with."""
    assert sanitize_html(_current(language)) == _current(language)


@pytest.mark.django_db
@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("points", [0, 9], ids=["off", "on"])
def test_the_policy_shows_daily_reading_only_while_rewarded(language, points):
    with tenant_context(make_tenant()):
        switch_store_settings(LOYALTY_ENABLED=True)
        set_store_setting_int("LOYALTY_STREAK_POINTS", points)
        previous = served_body(_previous(language), language=language)
        following = PRIVACY_NEWSLETTER_CHOICE[language]
        with translation.override(language):
            section = (
                render_to_string("legal/reading_streak.html") if points else ""
            )

        assert PRIVACY[language].count('<div id="reading-streak">') == 1
        assert served_body(render(PRIVACY[language]), language=language) == (
            previous.replace(following, section + following)
        )


class TestPrivacyReadingStreak(TestCase):
    def setUp(self):
        make_tenant()

    def test_rewrites_and_stamps_untouched_platform_text(self):
        seed(
            *((language, _previous(language)) for language in LANGUAGES),
            revision=16,
        )

        for _ in range(2):
            with mock.patch.object(
                migration_module, "mark_model_stale"
            ) as mark:
                _run()

            assert stored() == (
                {language: _current(language) for language in LANGUAGES},
                17,
            )
        # The second run changed nothing, so it purged nothing.
        assert mark.call_args_list == []

    def test_rewrites_a_page_seeded_under_the_fallback_identity(self):
        """A page seeded with the platform's own host and name gets the
        tenant's."""
        server_logs = migration_module._SERVER_LOGS
        host, store = server_logs._fallback_identity()
        seed(
            *(
                (
                    language,
                    server_logs._render(
                        migration_module.PREVIOUS[language], host, store
                    ),
                )
                for language in LANGUAGES
            ),
            revision=16,
        )

        _run()

        assert stored() == (
            {language: _current(language) for language in LANGUAGES},
            17,
        )

    def test_english_only_stays_english_only(self):
        seed(("en", _previous("en")), revision=16)

        _run()

        assert stored() == ({"en": _current("en")}, 17)

    def test_a_rewrite_marks_the_content_pages_stale(self):
        seed(("el", _previous("el")), revision=16)

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == [mock.call(ContentPage)]

    def test_an_edited_text_is_kept_and_offered_the_section(self):
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)
        seed(("el", edited), revision=16)

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert stored() == ({"el": edited}, 16)
        assert mark.call_args_list == []
        assert [
            (page.slug, update.revision, update.sections)
            for page, update in pending_legal_reviews()
        ] == [("privacy", 17, PRIVACY_READING_STREAK)]

    def test_a_merchant_translation_keeps_the_page_flagged(self):
        own = "<p>Our own privacy policy.</p>"
        seed(("el", _previous("el")), ("en", own), revision=16)

        _run()

        assert stored() == ({"el": _current("el"), "en": own}, 16)

    def test_skips_a_page_already_at_its_revision(self):
        seed(("el", _previous("el")), revision=17)

        _run()

        assert stored() == ({"el": _previous("el")}, 17)

    def test_skips_the_public_schema(self):
        host, store = migration_module._SERVER_LOGS._fallback_identity()
        seeded = migration_module._SERVER_LOGS._render(
            migration_module.PREVIOUS["el"], host, store
        )
        seed(("el", seeded), revision=16)

        _run(get_public_schema_name())

        assert stored() == ({"el": seeded}, 16)


def _run_in_a_transaction() -> None:
    with transaction.atomic():
        _run()


@pytest.mark.django_db(transaction=True)
def test_an_edit_saved_while_it_runs_is_kept():
    """The previous release serves meanwhile, its admin too: the migration
    waits for a save already under way and reads what it wrote."""
    make_tenant()
    page = seed(("el", _previous("el")), revision=16)
    edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)

    failures: list[BaseException] = []
    with transaction.atomic():
        ContentPageTranslation.objects.filter(master=page).update(body=edited)
        migration = in_thread(_run_in_a_transaction, failures)
        waited = migration.blocked_within(20)
    migration.finish(30)

    assert (failures, waited) == ([], True)
    assert stored() == ({"el": edited}, 16)


@pytest.mark.django_db(transaction=True)
def test_a_language_added_while_it_runs_is_counted():
    """A save holds the page row and adds a language: the migration waits
    before it reads the translations, so the merchant's new one keeps the
    page pending review."""
    make_tenant()
    page = seed(("el", _previous("el")), revision=16)
    own = "<p>Our own privacy policy.</p>"

    failures: list[BaseException] = []
    with transaction.atomic():
        page.save()
        ContentPageTranslation.objects.create(
            master=page, language_code="en", title="T", body=own
        )
        migration = in_thread(_run_in_a_transaction, failures)
        waited = migration.blocked_within(20)
    migration.finish(30)

    assert (failures, waited) == ([], True)
    assert stored() == ({"el": _current("el"), "en": own}, 16)
