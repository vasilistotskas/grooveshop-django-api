"""Exercises page_config/migrations/0045_privacy_checkout_reminders.

The rollout of revisions 6 to 11 of the platform's legal text: the marker
of the section on the checkout reminders, the address the Data Protection
Authority moved to, the whole condition for messages to customers, the
email log and why it is kept, and what an order keeps of its visit. The rule 0032 set holds, in both languages: a translation still on the platform's text is rewritten, a
merchant's text is never touched, and the page is stamped only when the
platform owns every translation of it.

Rows are written through the LIVE model, whose ``save()`` sanitises the
body, as ``seed_content_pages`` and the admin store them.
"""

import importlib
from collections.abc import Callable
from datetime import timedelta
from unittest import mock

import pytest
from django.apps import apps as live_apps
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone
from django_tenants.utils import get_public_schema_name

from core.utils.sanitize import sanitize_html
from page_config.content_pages import pending_legal_reviews
from page_config.legal_documents import current_legal_revision
from page_config.legal_texts import (
    PRIVACY,
    PRIVACY_CHECKOUT_REMINDERS,
    PRIVACY_COMPLAINTS,
    PRIVACY_CUSTOMER_MESSAGES,
    PRIVACY_EMAIL_LOG,
    PRIVACY_EMAIL_LOG_PURPOSE,
    PRIVACY_ORDER_ATTRIBUTION,
)
from page_config.models import ContentPage, ContentPageTranslation
from tenant.models import Tenant, TenantDomain
from tests.utils.concurrency import in_thread

migration_module = importlib.import_module(
    "page_config.migrations.0045_privacy_checkout_reminders"
)

SCHEMA = "a-real-tenant"
HOST = "a-real-tenant.example.gr"
STORE = "A Real Tenant"
LANGUAGES = ("el", "en")
REQUIRED_DATA = '\n<section id="required-data">'
#: The item of the retention list the email log stands before.
SERVER_LOGS_KEPT = {
    "el": "<li>Τα αρχεία καταγραφής διακομιστή: 14 ημέρες,",
    "en": "<li>Server logs: 14 days,",
}
#: The purpose the email log's stands before.
SITE_SECURITY = {
    "el": "<li><strong>Ασφάλεια του ιστοτόπου</strong>",
    "en": "<li><strong>Security of the site</strong>",
}
#: The category of data an order's visit stands before.
TECHNICAL_DETAILS = {
    "el": "<li>Τεχνικά στοιχεία της επίσκεψής σας",
    "en": "<li>Technical details of your visit",
}
#: The complaint paragraph with the address the Authority left.
PREVIOUS_COMPLAINTS = {
    "el": PRIVACY_COMPLAINTS["el"].replace(
        "Νεαπόλεως 1Α-3, 151 23 Μαρούσι", "Κηφισίας 1-3, 115 23 Αθήνα"
    ),
    "en": PRIVACY_COMPLAINTS["en"].replace(
        "Neapoleos 1A-3, 151 23 Marousi", "Kifisias 1-3, 115 23 Athens"
    ),
}
#: The condition for messages to customers, without the chance to object as
#: the address is collected.
PREVIOUS_CUSTOMER_MESSAGES = {
    "el": PRIVACY_CUSTOMER_MESSAGES["el"]
    .replace("διάταξη: να σας", "διάταξη: σας")
    .replace("στη συλλογή και τη χρησιμοποίηση", "στη χρησιμοποίηση")
    .replace("αυτό τόσο κατά τη συλλογή της όσο και σε", "αυτό σε"),
    "en": PRIVACY_CUSTOMER_MESSAGES["en"]
    .replace("sets: that you", "sets: you")
    .replace(
        "to the collection of your address and to such use of it",
        "to such use of your address",
    )
    .replace("both when it is collected and in every", "and this in every"),
}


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
    migration_module.add_checkout_reminders(
        live_apps, _FakeSchemaEditor(schema_name)
    )


def _render(body: str) -> str:
    return body.replace("{site_host}", HOST).replace("{store_name}", STORE)


def _previous(language: str) -> str:
    return _render(migration_module.PREVIOUS[language])


def _current(language: str) -> str:
    return _render(migration_module.CURRENT[language])


def _seed(body: str, *, language: str = "el") -> ContentPage:
    page = ContentPage.objects.filter(slug="privacy").first()
    if page is None:
        page = ContentPage.objects.create(slug="privacy", is_published=True)
    ContentPageTranslation.objects.create(
        master=page, language_code=language, title="T", body=body
    )
    return page


def _page() -> ContentPage:
    return ContentPage.objects.get(slug="privacy")


def _body(language: str = "el") -> str:
    return _page().translations.get(language_code=language).body


def _stamp(revision: int | None) -> None:
    ContentPage.objects.filter(slug="privacy").update(
        legal_text_revision=revision
    )


class TestMigrationCopiesMatchTheLiveText(TestCase):
    """New stores are seeded from ``legal_texts``; migrated stores get the
    migration's copies. Both must be the same text at the same revision."""

    def test_the_new_text_is_the_live_document_at_its_revision(self):
        assert (
            migration_module.REVISION,
            migration_module.CURRENT,
        ) == (current_legal_revision("privacy"), PRIVACY)

    def test_the_new_text_is_the_previous_one_with_the_six_changes(self):
        for language in LANGUAGES:
            previous = migration_module.PREVIOUS[language]
            assert previous.count(REQUIRED_DATA) == 1
            assert previous.count(PREVIOUS_COMPLAINTS[language]) == 1
            assert previous.count(PREVIOUS_CUSTOMER_MESSAGES[language]) == 1
            assert previous.count(SERVER_LOGS_KEPT[language]) == 1
            assert previous.count(SITE_SECURITY[language]) == 1
            assert previous.count(TECHNICAL_DETAILS[language]) == 1
            assert migration_module.CURRENT[language] == previous.replace(
                REQUIRED_DATA,
                f"\n{PRIVACY_CHECKOUT_REMINDERS[language]}{REQUIRED_DATA}",
            ).replace(
                PREVIOUS_COMPLAINTS[language], PRIVACY_COMPLAINTS[language]
            ).replace(
                PREVIOUS_CUSTOMER_MESSAGES[language],
                PRIVACY_CUSTOMER_MESSAGES[language],
            ).replace(
                SERVER_LOGS_KEPT[language],
                PRIVACY_EMAIL_LOG[language] + SERVER_LOGS_KEPT[language],
            ).replace(
                SITE_SECURITY[language],
                PRIVACY_EMAIL_LOG_PURPOSE[language] + SITE_SECURITY[language],
            ).replace(
                TECHNICAL_DETAILS[language],
                PRIVACY_ORDER_ATTRIBUTION[language]
                + TECHNICAL_DETAILS[language],
            )


class TestPrivacyCheckoutReminders(TestCase):
    def setUp(self):
        _make_tenant()

    def test_rewrites_and_stamps_untouched_platform_text(self):
        _seed(_previous("el"))
        _stamp(5)

        _run()

        assert (_body(), _page().legal_text_revision) == (_current("el"), 11)

    def test_rewrites_the_english_platform_text_too(self):
        """The admin offers the English text for an English translation;
        one that is still that text is the platform's."""
        for language in LANGUAGES:
            _seed(_previous(language), language=language)

        _run()

        assert (
            {language: _body(language) for language in LANGUAGES},
            _page().legal_text_revision,
        ) == ({language: _current(language) for language in LANGUAGES}, 11)

    def test_moves_the_last_updated_date(self):
        _seed(_previous("el"))
        earlier = timezone.now() - timedelta(days=30)
        ContentPage.objects.filter(slug="privacy").update(updated_at=earlier)

        _run()

        assert _page().updated_at > earlier

    def test_stamps_a_page_already_on_the_new_text(self):
        _seed(_current("el"))
        updated_at = _page().updated_at

        _run()

        assert (_body(), _page().legal_text_revision, _page().updated_at) == (
            _current("el"),
            11,
            updated_at,
        )

    def test_leaves_an_edited_platform_text_alone_and_unstamped(self):
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός")
        _seed(edited)
        _stamp(5)

        _run()

        assert (_body(), _page().legal_text_revision) == (edited, 5)

    def test_a_merchant_translation_keeps_the_page_flagged(self):
        english = "<p>Our own privacy policy.</p>"
        _seed(_previous("el"))
        _seed(english, language="en")
        _stamp(5)

        _run()

        assert (_body(), _body("en"), _page().legal_text_revision) == (
            _current("el"),
            english,
            5,
        )

    def test_an_empty_translation_does_not_block_the_stamp(self):
        _seed(_previous("el"))
        _seed("", language="en")

        _run()

        assert _page().legal_text_revision == 11

    def test_skips_a_page_already_at_its_revision(self):
        _seed(_previous("el"))
        _stamp(11)

        _run()

        assert (_body(), _page().legal_text_revision) == (_previous("el"), 11)

    def test_skips_the_public_schema(self):
        """Seeded under the fallback identity, the one a schema without a
        tenant row resolves to, so only the skip keeps it as it is."""
        host, store = migration_module._SERVER_LOGS._fallback_identity()
        previous = migration_module.PREVIOUS["el"]
        seeded = previous.replace("{site_host}", host).replace(
            "{store_name}", store
        )
        _seed(seeded)

        _run(get_public_schema_name())

        assert (_body(), _page().legal_text_revision) == (seeded, None)

    def test_is_idempotent(self):
        for language in LANGUAGES:
            _seed(_previous(language), language=language)

        _run()
        once = (_body("el"), _body("en"), _page().legal_text_revision)
        _run()

        assert (_body("el"), _body("en"), _page().legal_text_revision) == once

    def test_every_text_the_platform_ever_seeded_ends_on_the_new_one(self):
        """Each store went through the rollouts in turn, from the text it
        was created with. A second run of them all changes nothing."""
        rollouts = [
            importlib.import_module(f"page_config.migrations.{name}")
            for name in (
                "0032_privacy_server_logs_section",
                "0042_legal_texts_compliance_review",
                "0043_privacy_backups_retention",
            )
        ]
        server_logs, compliance, backups = rollouts
        seeded = {
            None: server_logs.PREVIOUS_BODY,
            1: server_logs.CURRENT_BODY,
            3: backups.PREVIOUS["el"],
            5: backups.CURRENT["el"],
        }

        def migrate() -> None:
            editor = _FakeSchemaEditor(SCHEMA)
            server_logs.add_server_logs_section(live_apps, editor)
            compliance.rewrite_legal_texts(live_apps, editor)
            backups.add_backups_retention(live_apps, editor)
            _run()

        for revision, text in seeded.items():
            with self.subTest(revision=revision):
                ContentPage.objects.filter(slug="privacy").delete()
                _seed(_render(text))
                _stamp(revision)

                migrate()
                once = (_body(), _page().legal_text_revision)
                updated_at = _page().updated_at
                migrate()

                assert once == (_current("el"), 11)
                assert (_body(), _page().legal_text_revision) == once
                assert _page().updated_at == updated_at

    def test_a_merchants_own_text_is_kept_and_offered_the_changes(self):
        own = "<p>Η δική μας πολιτική απορρήτου.</p>"
        _seed(own)
        _stamp(5)

        for _ in range(2):
            _run()

            assert (_body(), _page().legal_text_revision) == (own, 5)
            assert [
                (page.slug, update.revision)
                for page, update in pending_legal_reviews()
            ] == [
                ("privacy", 6),
                ("privacy", 7),
                ("privacy", 8),
                ("privacy", 9),
                ("privacy", 10),
                ("privacy", 11),
            ]

    def test_a_store_without_the_page_is_left_as_it_is(self):
        _run()

        assert not ContentPage.objects.filter(slug="privacy").exists()


@pytest.mark.django_db(transaction=True)
class TestAMerchantSavesWhileTheMigrationRuns:
    """The previous release serves meanwhile, its admin too: the migration
    waits for a save already under way and reads what it wrote."""

    @staticmethod
    def _run_during(save: Callable[[], object]) -> None:
        def migrate() -> None:
            with transaction.atomic():
                _run()

        failures: list[BaseException] = []
        with transaction.atomic():
            save()
            migration = in_thread(migrate, failures)
            waited = migration.blocked_within(20)
        migration.finish(30)
        assert (failures, waited) == ([], True)

    def test_an_edit_of_the_text_is_kept_and_left_to_the_merchant(self):
        _make_tenant()
        page = _seed(_previous("el"))
        _stamp(5)
        edited = _previous("el").replace("Εισαγωγή", "Σκοπός")

        self._run_during(
            lambda: ContentPageTranslation.objects.filter(master=page).update(
                body=edited
            )
        )

        assert (_body(), _page().legal_text_revision) == (edited, 5)

    def test_a_language_being_added_keeps_the_page_flagged(self):
        _make_tenant()
        _seed(_previous("el"))
        _stamp(5)
        english = "<p>Our own privacy policy.</p>"

        def save() -> None:
            # The admin writes the page, then its translation.
            _page().save()
            _seed(english, language="en")

        self._run_during(save)

        assert (_body(), _body("en"), _page().legal_text_revision) == (
            _current("el"),
            english,
            5,
        )


class TestPrivacyCheckoutRemindersPurgesTheStorefront(TestCase):
    """The migration saves through the historical models, which no cache
    receiver hears, so it marks the content surface stale itself."""

    def setUp(self):
        _make_tenant()

    def test_a_rewrite_marks_the_content_pages_stale(self):
        _seed(_previous("el"))

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == [mock.call(ContentPage)]

    def test_a_store_whose_page_did_not_change_purges_nothing(self):
        _seed("<p>The merchant's own policy.</p>")

        with mock.patch.object(migration_module, "mark_model_stale") as mark:
            _run()

        assert mark.call_args_list == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_text_survives_the_sanitiser(language):
    """Otherwise a rewritten page would not equal the text a later
    rollout compares it with."""
    assert sanitize_html(_current(language)) == _current(language)
