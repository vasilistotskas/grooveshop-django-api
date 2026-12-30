"""Exercises page_config/migrations/0050_privacy_page_forms.

The rollout of revision 16 of the platform's legal text: the privacy policy
says what is kept of an answer to a form of a page. The rule 0032 set holds, in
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
from django.test import TestCase
from django_tenants.utils import get_public_schema_name

from core.utils.sanitize import sanitize_html
from forms.models import FormAnswer
from page_config.content_pages import pending_legal_reviews
from page_config.legal_texts import (
    PRIVACY_PAGE_FORMS,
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

migration_module = importlib.import_module(
    "page_config.migrations.0050_privacy_page_forms"
)


def _run(schema_name: str = SCHEMA) -> None:
    migration_module.add_page_forms(live_apps, SchemaEditor(schema_name))


def _previous(language: str) -> str:
    return render(migration_module.PREVIOUS[language])


def _current(language: str) -> str:
    return render(migration_module.CURRENT[language])


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_is_the_previous_one_with_the_section_added(language):
    added = f"{PRIVACY_PAGE_FORMS[language]}\n"
    current = migration_module.CURRENT[language]

    assert current.count(f'{added}<section id="required-data">') == 1
    assert current.replace(added, "") == migration_module.PREVIOUS[language]


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_survives_the_sanitiser(language):
    """Otherwise a rewritten page would not equal the text a later rollout
    compares it with."""
    assert sanitize_html(_current(language)) == _current(language)


def test_says_everything_that_is_kept():
    """A column added to ``FormAnswer`` is a use of personal data that the
    text has to name: a new revision of it."""
    said = {
        "answer_id",
        "answers",
        "created_at",
        "document_key",
        "email",
        "form_id",
        "form_name",
        "locale",
        "path",
        "purpose",
        "search_text",
        "user",
        "version_number",
    }
    the_stores_own = {
        "emailed",
        "handled_at",
        "handled_by_staff_id",
        "id",
        "suspected_spam",
    }

    assert {field.name for field in FormAnswer._meta.fields} == (
        said | the_stores_own
    )


class TestPrivacyPageForms(TestCase):
    def setUp(self):
        make_tenant()

    def test_rewrites_and_stamps_untouched_platform_text(self):
        seed(
            *((language, _previous(language)) for language in LANGUAGES),
            revision=15,
        )

        for _ in range(2):
            with mock.patch.object(
                migration_module, "mark_model_stale"
            ) as mark:
                _run()

            assert stored() == (
                {language: _current(language) for language in LANGUAGES},
                16,
            )
        # The second run changed nothing, so it purged nothing.
        assert mark.call_args_list == []

    def test_a_rewrite_marks_the_content_pages_stale(self):
        seed(("el", _previous("el")), revision=15)

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == [mock.call(ContentPage)]

    def test_an_edited_text_is_kept_and_offered_the_section(self):
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)
        seed(("el", edited), revision=15)

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert stored() == ({"el": edited}, 15)
        assert mark.call_args_list == []
        assert [
            (page.slug, update.revision, update.sections)
            for page, update in pending_legal_reviews()
        ] == [
            ("privacy", 16, PRIVACY_PAGE_FORMS),
            ("privacy", 18, PRIVACY_READING_STREAK),
        ]

    def test_a_merchant_translation_keeps_the_page_flagged(self):
        own = "<p>Our own privacy policy.</p>"
        seed(("el", _previous("el")), ("en", own), revision=15)

        _run()

        assert stored() == ({"el": _current("el"), "en": own}, 15)

    def test_skips_a_page_already_at_its_revision(self):
        seed(("el", _previous("el")), revision=16)

        _run()

        assert stored() == ({"el": _previous("el")}, 16)

    def test_skips_the_public_schema(self):
        host, store = migration_module._SERVER_LOGS._fallback_identity()
        seeded = migration_module._SERVER_LOGS._render(
            migration_module.PREVIOUS["el"], host, store
        )
        seed(("el", seeded), revision=15)

        _run(get_public_schema_name())

        assert stored() == ({"el": seeded}, 15)


@pytest.mark.django_db(transaction=True)
def test_an_edit_saved_while_it_runs_is_kept():
    """The previous release serves meanwhile, its admin too: the migration
    waits for a save already under way and reads what it wrote."""
    make_tenant()
    page = seed(("el", _previous("el")), revision=15)
    edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)

    def migrate() -> None:
        with transaction.atomic():
            _run()

    failures: list[BaseException] = []
    with transaction.atomic():
        ContentPageTranslation.objects.filter(master=page).update(body=edited)
        migration = in_thread(migrate, failures)
        waited = migration.blocked_within(20)
    migration.finish(30)

    assert (failures, waited) == ([], True)
    assert stored() == ({"el": edited}, 15)
