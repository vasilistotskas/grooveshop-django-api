"""Exercises page_config/migrations/0042_legal_texts_compliance_review.

The rollout of revisions 2, 3 and 4 of the platform's legal text, the
rewrite of the terms, the privacy policy and the cookie policy. The rule
0032 set holds: a page still on the platform's text is rewritten and
stamped, a merchant's text is never touched and stays flagged.

Rows are written through the LIVE model, whose ``save()`` sanitises the
body, as ``seed_content_pages`` stored every store provisioned after 0033:
the cookie policy's links come out of it with another ``rel``, which the
migration must still recognise as the platform's text.
"""

import importlib
from unittest import mock

import pytest
from django.apps import apps as live_apps
from django.conf import settings
from django.db import connection
from django.test import TestCase
from django_tenants.utils import get_public_schema_name

from core.utils.sanitize import sanitize_html
from page_config.legal_documents import LEGAL_DOCUMENTS, LEGAL_TEXT_UPDATES
from page_config.models import ContentPage, ContentPageTranslation
from tenant.models import Tenant, TenantDomain

migration_module = importlib.import_module(
    "page_config.migrations.0042_legal_texts_compliance_review"
)
seed_module = importlib.import_module(
    "page_config.migrations.0022_correct_legal_document_identity"
)

LANGUAGE = settings.PARLER_DEFAULT_LANGUAGE_CODE
SCHEMA = "a-real-tenant"
HOST = "a-real-tenant.example.gr"
STORE = "A Real Tenant"
SLUGS = ("terms", "privacy", "cookies")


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
    migration_module.rewrite_legal_texts(
        live_apps, _FakeSchemaEditor(schema_name)
    )


def _render(body: str, host: str = HOST, store: str = STORE) -> str:
    return body.replace("{site_host}", host).replace("{store_name}", store)


def _previous(slug: str, host: str = HOST, store: str = STORE) -> str:
    return _render(migration_module.PREVIOUS[slug][0], host, store)


def _current(slug: str) -> str:
    return _render(migration_module.REWRITES[slug][1])


def _revision(slug: str) -> int:
    return migration_module.REWRITES[slug][0]


def _seed(slug: str, body: str, *, language: str = LANGUAGE) -> ContentPage:
    page = ContentPage.objects.filter(slug=slug).first()
    if page is None:
        page = ContentPage.objects.create(slug=slug, is_published=True)
    ContentPageTranslation.objects.create(
        master=page, language_code=language, title="T", body=body
    )
    return page


def _page(slug: str) -> ContentPage:
    return ContentPage.objects.get(slug=slug)


def _body(slug: str, language: str = LANGUAGE) -> str:
    return _page(slug).translations.get(language_code=language).body


class TestMigrationCopiesMatchTheLiveText(TestCase):
    """New stores are seeded from ``legal_texts``; migrated stores get the
    migration's copies. Both must be the same text at the same revision,
    or the copy must be the text a later revision brings forward."""

    def test_each_rewrite_is_the_live_document_or_brought_forward(self):
        newest = {update.slug: update for update in LEGAL_TEXT_UPDATES}
        backups = importlib.import_module(
            "page_config.migrations.0043_privacy_backups_retention"
        )
        reminders = importlib.import_module(
            "page_config.migrations.0045_privacy_checkout_reminders"
        )

        videos = importlib.import_module(
            "page_config.migrations.0046_terms_youtube_videos"
        )
        guarantee = importlib.import_module(
            "page_config.migrations.0047_terms_guarantee_period"
        )
        quiz = importlib.import_module(
            "page_config.migrations.0048_privacy_quiz_rewards"
        )
        choice = importlib.import_module(
            "page_config.migrations.0049_privacy_newsletter_choice"
        )
        page_forms = importlib.import_module(
            "page_config.migrations.0050_privacy_page_forms"
        )

        reading = importlib.import_module(
            "page_config.migrations.0051_privacy_reading_streak"
        )
        note = importlib.import_module(
            "page_config.migrations.0052_privacy_reading_record_note"
        )

        assert {
            slug: (revision, LEGAL_DOCUMENTS[slug]["body"])
            for slug, (revision, _text) in migration_module.REWRITES.items()
            if newest[slug].revision == revision
        } == {"cookies": migration_module.REWRITES["cookies"]}
        # Revisions 5 to 18 changed the privacy policy after it: a page this
        # migration left on revision 3 is not stranded there.
        assert migration_module.REWRITES["privacy"] == (
            3,
            backups.PREVIOUS["el"],
        )
        assert reminders.PREVIOUS == backups.CURRENT
        assert quiz.PREVIOUS == reminders.CURRENT
        assert choice.PREVIOUS == quiz.CURRENT
        assert page_forms.PREVIOUS == choice.CURRENT
        assert reading.PREVIOUS == page_forms.CURRENT
        assert note.PREVIOUS == reading.CURRENT
        assert newest["privacy"].revision == note.REVISION
        # Nor is a terms page it left on revision 2, which 12 and 13 changed.
        assert migration_module.REWRITES["terms"] == (2, videos.PREVIOUS["el"])
        assert guarantee.PREVIOUS == videos.CURRENT
        assert newest["terms"].revision == guarantee.REVISION

    def test_the_previous_texts_are_the_seeded_ones(self):
        assert migration_module.PREVIOUS["terms"] == (
            seed_module.LEGAL_DOCUMENTS["terms"]["body"],
        )
        assert migration_module.PREVIOUS["cookies"] == (
            seed_module.LEGAL_DOCUMENTS["cookies"]["body"],
        )


class TestLegalTextsRewrite(TestCase):
    def setUp(self):
        _make_tenant()

    def test_rewrites_and_stamps_untouched_platform_text(self):
        for slug in SLUGS:
            _seed(slug, _previous(slug))

        _run()

        assert {slug: _body(slug) for slug in SLUGS} == {
            slug: _current(slug) for slug in SLUGS
        }
        assert {slug: _page(slug).legal_text_revision for slug in SLUGS} == {
            "terms": 2,
            "privacy": 3,
            "cookies": 4,
        }

    def test_the_stored_cookie_policy_differs_from_the_seed_yet_is_recognised(
        self,
    ):
        """The sanitiser rewrote its links' ``rel`` on the way in."""
        _seed("cookies", _previous("cookies"))
        assert _body("cookies") != _previous("cookies")

        _run()

        assert _body("cookies") == _current("cookies")

    def test_recognises_the_privacy_policy_before_revision_one(self):
        server_logs = importlib.import_module(
            "page_config.migrations.0032_privacy_server_logs_section"
        )
        _seed("privacy", _render(server_logs.PREVIOUS_BODY))

        _run()

        assert _body("privacy") == _current("privacy")

    def test_recognises_the_fallback_identity(self):
        host = getattr(settings, "APP_MAIN_HOST_NAME", "") or ""
        _seed("terms", _previous("terms", host, STORE))

        _run()

        assert _body("terms") == _current("terms")
        assert _page("terms").legal_text_revision == 2

    def test_leaves_a_merchant_text_alone_and_unstamped(self):
        own = "<p>Οι δικοί μας όροι.</p>"
        _seed("terms", own)

        _run()

        assert _body("terms") == own
        assert _page("terms").legal_text_revision is None

    def test_an_edited_platform_text_counts_as_the_merchants(self):
        edited = _previous("terms").replace("Πεδίο εφαρμογής", "Σκοπός")
        _seed("terms", edited)

        _run()

        assert _body("terms") == edited
        assert _page("terms").legal_text_revision is None

    def test_another_language_keeps_the_page_flagged(self):
        english = "<p>Our own cookie policy.</p>"
        _seed("cookies", _previous("cookies"))
        _seed("cookies", english, language="en")

        _run()

        assert _body("cookies") == _current("cookies")
        assert _body("cookies", "en") == english
        assert _page("cookies").legal_text_revision is None

    def test_a_page_at_an_older_revision_is_brought_forward(self):
        """0032 stamped the privacy policy 1; the rewrite is 3."""
        page = _seed("privacy", _previous("privacy"))
        ContentPage.objects.filter(pk=page.pk).update(legal_text_revision=1)

        _run()

        assert _page("privacy").legal_text_revision == 3

    def test_skips_a_page_already_at_its_revision(self):
        """A page stamped at the rewrite's revision was reviewed: even one
        whose text is still the platform's previous one, which the rewrite
        would otherwise replace, is left as it is."""
        page = _seed("privacy", _previous("privacy"))
        ContentPage.objects.filter(pk=page.pk).update(legal_text_revision=3)
        updated_at = _page("privacy").updated_at

        _run()

        assert (
            _body("privacy"),
            _page("privacy").legal_text_revision,
            _page("privacy").updated_at,
        ) == (_previous("privacy"), 3, updated_at)

    def test_skips_the_public_schema(self):
        """Seeded under the fallback identity, the one a schema without a
        tenant row resolves to, so only the skip keeps it as it is."""
        fallback = migration_module._SERVER_LOGS._fallback_identity()
        seeded = _previous("terms", *fallback)
        _seed("terms", seeded)

        _run(get_public_schema_name())

        assert (_body("terms"), _page("terms").legal_text_revision) == (
            seeded,
            None,
        )

    def test_is_idempotent(self):
        for slug in SLUGS:
            _seed(slug, _previous(slug))

        _run()
        once = {s: (_body(s), _page(s).legal_text_revision) for s in SLUGS}
        _run()

        assert {
            s: (_body(s), _page(s).legal_text_revision) for s in SLUGS
        } == once


class TestLegalTextsRewritePurgesTheStorefront(TestCase):
    """The migration saves through the historical models, which no cache
    receiver hears, so it marks the content surface stale itself."""

    def setUp(self):
        _make_tenant()

    def test_a_rewrite_marks_the_content_pages_stale(self):
        _seed("terms", _previous("terms"))

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == [mock.call(ContentPage)]

    def test_a_store_whose_pages_did_not_change_purges_nothing(self):
        _seed("terms", "<p>The merchant's own terms.</p>")

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == []


@pytest.mark.parametrize("slug", SLUGS)
def test_the_new_text_survives_the_sanitiser(slug):
    """Otherwise a rewritten page would not equal the text a later
    rollout compares it with."""
    assert sanitize_html(_current(slug)) == _current(slug)
