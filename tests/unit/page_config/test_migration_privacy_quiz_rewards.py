"""Exercises page_config/migrations/0048_privacy_quiz_rewards.

The rollout of revision 14 of the platform's legal text: the privacy policy
says what is kept of a Blog quiz that earned points. The rule 0032 set holds, in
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
from django.db import connection, transaction
from django.test import TestCase
from django_tenants.utils import get_public_schema_name

from core.utils.sanitize import sanitize_html
from page_config.content_pages import pending_legal_reviews
from page_config.legal_documents import current_legal_revision
from page_config.legal_texts import PRIVACY, PRIVACY_QUIZ_REWARDS
from page_config.models import ContentPage, ContentPageTranslation
from tenant.models import Tenant, TenantDomain
from tests.utils.concurrency import in_thread

migration_module = importlib.import_module(
    "page_config.migrations.0048_privacy_quiz_rewards"
)

SCHEMA = "a-real-tenant"
HOST = "a-real-tenant.example.gr"
STORE = "A Real Tenant"
LANGUAGES = ("el", "en")


class _FakeConnection:
    def __init__(self, schema_name: str):
        self.schema_name = schema_name
        self.alias = connection.alias

    def cursor(self):
        return connection.cursor()


class _FakeSchemaEditor:
    def __init__(self, schema_name: str):
        self.connection = _FakeConnection(schema_name)


def _make_tenant() -> None:
    tenant = Tenant(schema_name=SCHEMA, name=STORE, store_name=STORE)
    tenant.auto_create_schema = False
    tenant.save()
    TenantDomain.objects.create(tenant=tenant, domain=HOST, is_primary=True)


def _run(schema_name: str = SCHEMA) -> None:
    migration_module.add_quiz_rewards(live_apps, _FakeSchemaEditor(schema_name))


def _render(body: str) -> str:
    return body.replace("{site_host}", HOST).replace("{store_name}", STORE)


def _previous(language: str) -> str:
    return _render(migration_module.PREVIOUS[language])


def _current(language: str) -> str:
    return _render(migration_module.CURRENT[language])


def _seed(*texts: tuple[str, str], revision: int | None = 11) -> ContentPage:
    page = ContentPage.objects.create(
        slug="privacy", is_published=True, legal_text_revision=revision
    )
    for language, body in texts:
        ContentPageTranslation.objects.create(
            master=page, language_code=language, title="T", body=body
        )
    return page


def _stored() -> tuple[dict[str, str], int | None]:
    page = ContentPage.objects.get(slug="privacy")
    return (
        dict(page.translations.values_list("language_code", "body")),
        page.legal_text_revision,
    )


def test_the_new_text_is_the_live_document_at_its_revision():
    """New stores are seeded from ``legal_texts``; migrated stores get the
    migration's copy. Both must be the same text at the same revision."""
    assert (migration_module.REVISION, migration_module.CURRENT) == (
        current_legal_revision("privacy"),
        PRIVACY,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_is_the_previous_one_with_the_section_added(language):
    added = f"{PRIVACY_QUIZ_REWARDS[language]}\n"
    current = migration_module.CURRENT[language]

    assert current.count(f'{added}<section id="required-data">') == 1
    assert current.replace(added, "") == migration_module.PREVIOUS[language]


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_survives_the_sanitiser(language):
    """Otherwise a rewritten page would not equal the text a later rollout
    compares it with."""
    assert sanitize_html(_current(language)) == _current(language)


@pytest.mark.parametrize(
    ("language", "account", "post"),
    [
        (
            "el",
            (
                "Αν διαγραφεί ο λογαριασμός σας, η καταγραφή αυτή και οι "
                "πόντοι σας διαγράφονται"
            ),
            (
                "Αν το κατάστημα διαγράψει το άρθρο, διαγράφεται η καταγραφή "
                "αυτή, ενώ οι πόντοι μένουν"
            ),
        ),
        (
            "en",
            (
                "If your account is deleted, this record and your points are "
                "deleted"
            ),
            (
                "If the store deletes the post, this record is deleted, while "
                "the points stay"
            ),
        ),
    ],
)
def test_says_what_goes_with_the_account_and_what_with_the_post(
    language, account, post
):
    """As ``tests/integration/blog/post/test_quiz.py`` finds them."""
    for fact in (account, post):
        assert fact in PRIVACY_QUIZ_REWARDS[language], fact


class TestPrivacyQuizRewards(TestCase):
    def setUp(self):
        _make_tenant()

    def test_rewrites_and_stamps_untouched_platform_text(self):
        _seed(*((language, _previous(language)) for language in LANGUAGES))

        for _ in range(2):
            with mock.patch.object(
                migration_module, "mark_model_stale"
            ) as mark:
                _run()

            assert _stored() == (
                {language: _current(language) for language in LANGUAGES},
                14,
            )
        # The second run changed nothing, so it purged nothing.
        assert mark.call_args_list == []

    def test_a_rewrite_marks_the_content_pages_stale(self):
        _seed(("el", _previous("el")))

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == [mock.call(ContentPage)]

    def test_an_edited_text_is_kept_and_offered_the_section(self):
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός", 1)
        _seed(("el", edited))

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert _stored() == ({"el": edited}, 11)
        assert mark.call_args_list == []
        assert [
            (page.slug, update.revision, update.sections)
            for page, update in pending_legal_reviews()
        ] == [("privacy", 14, PRIVACY_QUIZ_REWARDS)]

    def test_a_merchant_translation_keeps_the_page_flagged(self):
        own = "<p>Our own privacy policy.</p>"
        _seed(("el", _previous("el")), ("en", own))

        _run()

        assert _stored() == ({"el": _current("el"), "en": own}, 11)

    def test_skips_a_page_already_at_its_revision(self):
        _seed(("el", _previous("el")), revision=14)

        _run()

        assert _stored() == ({"el": _previous("el")}, 14)

    def test_skips_the_public_schema(self):
        host, store = migration_module._SERVER_LOGS._fallback_identity()
        seeded = migration_module._SERVER_LOGS._render(
            migration_module.PREVIOUS["el"], host, store
        )
        _seed(("el", seeded))

        _run(get_public_schema_name())

        assert _stored() == ({"el": seeded}, 11)


@pytest.mark.django_db(transaction=True)
def test_an_edit_saved_while_it_runs_is_kept():
    """The previous release serves meanwhile, its admin too: the migration
    waits for a save already under way and reads what it wrote."""
    _make_tenant()
    page = _seed(("el", _previous("el")))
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
    assert _stored() == ({"el": edited}, 11)
