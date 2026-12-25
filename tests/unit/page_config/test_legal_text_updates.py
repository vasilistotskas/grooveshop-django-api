"""The platform's legal-text revisions: the text, the seed, the flag.

``LEGAL_TEXT_UPDATES`` records each change to a seeded legal document.
The data migration applies one to pages still on platform text; these
tests cover everything around it: that the text says what the platform
actually does, that a new tenant is seeded as current, and that a page
the rollout could not touch is flagged to its merchant until they mark
it reviewed.
"""

import importlib
import json
import re
from io import StringIO
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.contrib import admin as django_admin
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.http import QueryDict
from django.test import RequestFactory, TestCase
from django.utils import translation
from django.utils.html import escape

from admin.dashboard.store.alerts import StoreAlerts
from core.utils.sanitize import sanitize_html
from page_config import admin as page_admin
from page_config import legal_documents
from page_config.admin import ContentPageAdmin
from page_config.content_pages import pending_legal_reviews, seed_content_pages
from page_config.forms import newest_legal_revision
from page_config.legal_documents import (
    LEGAL_DOCUMENT_SLUGS,
    LEGAL_DOCUMENTS,
    LEGAL_TEXT_UPDATES,
    LegalTextUpdate,
    current_legal_revision,
    pending_legal_updates,
    render_legal_document,
    render_legal_fragment,
)
from page_config.legal_texts import (
    COOKIES,
    PRIVACY,
    PRIVACY_BACKUPS_RETENTION,
    PRIVACY_CHECKOUT_REMINDERS,
    PRIVACY_COMPLAINTS,
    PRIVACY_CUSTOMER_MESSAGES,
    PRIVACY_EMAIL_LOG,
    PRIVACY_EMAIL_LOG_PURPOSE,
    PRIVACY_NEWSLETTER_CHOICE,
    PRIVACY_ORDER_ATTRIBUTION,
    PRIVACY_QUIZ_REWARDS,
    PRIVACY_SERVER_LOGS_SECTION,
    TERMS,
)
from page_config.models import ContentPage, ContentPageTranslation

User = get_user_model()
#: A page after a merchant added revisions 6 to 11 to it, as the admin's own
#: editor and save stored it (django#1209, 2026-12-23): not written by hand.
SAVED_IN_THE_EDITOR = json.loads(
    (
        Path(__file__).parents[2] / "fixtures" / "legal-additions-tinymce.json"
    ).read_text(encoding="utf-8")
)
#: That page once what revisions 14 and 15 add stands in it too, by language.
WITH_EVERY_ADDITION: dict[str, str] = {
    language: SAVED_IN_THE_EDITOR["source"][language]
    + section
    + PRIVACY_NEWSLETTER_CHOICE[language]
    for language, section in PRIVACY_QUIZ_REWARDS.items()
}
#: The platform's privacy policy at revision 5, by language.
BEFORE_THE_ADDITIONS: dict[str, str] = importlib.import_module(
    "page_config.migrations.0043_privacy_backups_retention"
).CURRENT
#: The platform's terms of use at revision 12, by language.
BEFORE_THE_PERIOD: dict[str, str] = importlib.import_module(
    "page_config.migrations.0046_terms_youtube_videos"
).CURRENT
LANGUAGE = settings.PARLER_DEFAULT_LANGUAGE_CODE


class TestServerLogsSection:
    @pytest.mark.parametrize("language", ["el", "en"])
    def test_is_one_anchored_section(self, language):
        section = PRIVACY_SERVER_LOGS_SECTION[language]
        assert section.count('<section id="server-logs">') == 1
        assert section.count("<h2>") == 1
        assert section.rstrip().endswith("</section>")

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_states_the_retention_the_platform_runs(self, language):
        """14 days is VictoriaLogs' retentionPeriod. If the infra value
        moves, this text is wrong until a new revision ships."""
        assert "14" in PRIVACY_SERVER_LOGS_SECTION[language]

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_names_the_processors_and_the_authority(self, language):
        section = PRIVACY_SERVER_LOGS_SECTION[language]
        for name in ("Cloudflare", "Hetzner", "www.dpa.gr", "Data Privacy"):
            assert name in section, name

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_states_the_right_to_object_separately(self, language):
        """Art. 21(4): presented clearly and separately. Its own
        paragraph, opening with its own label."""
        label = {"el": "Δικαίωμα εναντίωσης.", "en": "Right to object."}
        assert (
            f"<p><strong>{label[language]}</strong>"
            in (PRIVACY_SERVER_LOGS_SECTION[language])
        )

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_names_the_authority_by_website_only(self, language):
        """The Hellenic DPA asks controllers to cite its website and
        not its e-mail address or telephone number."""
        section = PRIVACY_SERVER_LOGS_SECTION[language]
        assert "@dpa.gr" not in section
        assert "210" not in section

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        """The rollout recognises platform text by exact comparison, and
        the live model sanitises on save. A sanitiser that rewrote any of
        this would make seeded rows unrecognisable to the next rollout."""
        rendered = PRIVACY_SERVER_LOGS_SECTION[language].replace(
            "{site_host}", "example.gr"
        )
        rendered = rendered.replace("{store_name}", "Example")
        assert sanitize_html(rendered) == rendered

    def test_the_privacy_document_ends_with_it(self):
        assert LEGAL_DOCUMENTS["privacy"]["body"].endswith(
            PRIVACY_SERVER_LOGS_SECTION["el"]
        )

    def test_the_whole_privacy_document_survives_sanitization(self):
        body = render_legal_document(
            "privacy", site_host="example.gr", store_name="Example"
        )
        assert sanitize_html(body) == body

    def test_both_languages_carry_the_same_structure(self):
        el, en = (PRIVACY_SERVER_LOGS_SECTION[lang] for lang in ("el", "en"))
        for tag in ("<p>", "<li>", "<strong>"):
            assert el.count(tag) == en.count(tag), tag


class TestBackupsRetention:
    """Revision 5: what deleted data leave in the off-site backups."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_closes_the_retention_section(self, language):
        assert (
            f"</ul>{PRIVACY_BACKUPS_RETENTION[language]}</section>"
            in PRIVACY[language].split('<section id="retention">')[1]
        )

    @pytest.mark.parametrize(
        ("language", "facts"),
        [
            ("el", ("κρυπτογραφημένα", "πέντε εβδομάδων")),
            ("en", ("encrypted", "five weeks")),
        ],
    )
    def test_states_the_retention_the_backups_run(self, language, facts):
        """7 daily and 4 weekly restore points of volumes whose dumps keep
        a row 7 days (``grooveshop-infrastructure/docs/backups.md``). If
        the infra values move, this text is wrong until a new revision
        ships."""
        for fact in facts:
            assert fact in PRIVACY_BACKUPS_RETENTION[language], fact

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        paragraph = PRIVACY_BACKUPS_RETENTION[language]
        assert sanitize_html(paragraph) == paragraph

    @pytest.mark.django_db
    def test_admin_shows_the_paragraph_to_a_page_at_the_rewrite(self):
        """A merchant who reviewed revision 3 is shown what came after it
        alone, in both languages, to add to their own text."""
        page = _privacy("<p>Δική μας.</p>", revision=3)
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        html = str(model_admin.legal_update_text(page))

        assert html.count("<p>") == 16
        assert all(
            text[language] in html
            for text in (
                PRIVACY_BACKUPS_RETENTION,
                PRIVACY_CHECKOUT_REMINDERS,
                PRIVACY_COMPLAINTS,
                PRIVACY_CUSTOMER_MESSAGES,
                PRIVACY_EMAIL_LOG,
                PRIVACY_EMAIL_LOG_PURPOSE,
                PRIVACY_ORDER_ATTRIBUTION,
                PRIVACY_QUIZ_REWARDS,
                PRIVACY_NEWSLETTER_CHOICE,
            )
            for language in ("el", "en")
        )


class TestCheckoutReminders:
    """Revision 6: the marker of the section on the checkout reminders."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_right_after_the_purposes(self, language):
        assert (
            f"</ul></section>\n{PRIVACY_CHECKOUT_REMINDERS[language]}\n"
            f"{PRIVACY_QUIZ_REWARDS[language]}\n"
            f"{PRIVACY_NEWSLETTER_CHOICE[language]}\n"
            '<section id="required-data">'
        ) in PRIVACY[language]

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        marker = PRIVACY_CHECKOUT_REMINDERS[language]
        assert sanitize_html(marker) == marker

    @pytest.mark.django_db
    def test_admin_shows_the_code_of_the_boxes_and_of_nothing_else(self):
        """Copying a box's text alone would leave the box behind and show
        its note to shoppers, so a merchant is given its code. The updates
        between the two are plain text, copied as they are shown."""
        page = _privacy("<p>Δική μας.</p>", revision=5)
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        html = str(model_admin.legal_update_text(page))

        assert re.findall(r"<code>(.*?)</code>", html, re.DOTALL) == [
            escape(box[language])
            for box in (PRIVACY_CHECKOUT_REMINDERS, PRIVACY_EMAIL_LOG)
            for language in ("el", "en")
        ]

    @pytest.mark.django_db
    def test_admin_shows_a_whole_document_without_its_code(self):
        page = _privacy("<p>Δική μας.</p>", revision=None)
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        assert "<code>" not in str(model_admin.legal_update_text(page))


class TestComplaints:
    """Revision 7: where the Data Protection Authority is now."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_closes_the_rights_section(self, language):
        assert (
            f"{PRIVACY_COMPLAINTS[language]}</section>"
            in PRIVACY[language].split('<section id="rights">')[1]
        )

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        paragraph = PRIVACY_COMPLAINTS[language]
        assert sanitize_html(paragraph) == paragraph

    def test_no_text_gives_the_address_it_left(self):
        for text in (*PRIVACY.values(), *TERMS.values(), *COOKIES.values()):
            assert "115 23" not in text


class TestCustomerMessages:
    """Revision 8: the whole condition of law 3471/2006 art. 11(3)."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_among_the_purposes(self, language):
        purposes = PRIVACY[language].split('<section id="purposes">')[1]
        assert (
            PRIVACY_CUSTOMER_MESSAGES[language]
            in purposes.split("</section>")[0]
        )

    @pytest.mark.parametrize(
        ("language", "chances"),
        [
            (
                "el",
                "αυτό τόσο κατά τη συλλογή της όσο και σε κάθε μήνυμα.</li>",
            ),
            ("en", "both when it is collected and in every message.</li>"),
        ],
    )
    def test_names_both_chances_to_object(self, language, chances):
        assert PRIVACY_CUSTOMER_MESSAGES[language].endswith(chances)

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        item = PRIVACY_CUSTOMER_MESSAGES[language]
        assert sanitize_html(item) == item


class TestEmailLog:
    """Revisions 9 and 10: the log of the store's emails, in the retention
    list and among the purposes."""

    @pytest.mark.parametrize(
        ("language", "basis"),
        [
            ("el", "(άρθρο 6 παρ. 1 στοιχ. στ΄ ΓΚΠΔ)."),
            ("en", "(Article 6(1)(f) GDPR)."),
        ],
    )
    def test_its_purpose_and_legal_basis_stand_among_the_purposes(
        self, language, basis
    ):
        """GDPR art. 13(1)(c) and (d)."""
        purposes = PRIVACY[language].split('<section id="purposes">')[1]
        item = PRIVACY_EMAIL_LOG_PURPOSE[language]

        assert item in purposes.split("</section>")[0]
        assert basis in item
        assert sanitize_html(item) == item

    @pytest.mark.parametrize(
        ("language", "stays"),
        [
            ("el", ("μέχρι να αρθεί ο αποκλεισμός", "πότε άρθηκε")),
            ("en", ("until the block is lifted", "when it was lifted")),
        ],
    )
    def test_says_what_outlives_the_log(self, language, stays):
        """``EmailSuppression`` until it is removed, then the time of the
        removal by the address's hash (``EmailSuppressionRemoval``)."""
        for fact in stays:
            assert fact in PRIVACY_EMAIL_LOG_PURPOSE[language], fact

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_in_the_retention_list(self, language):
        retention = PRIVACY[language].split('<section id="retention">')[1]
        assert PRIVACY_EMAIL_LOG[language] in retention.split("</ul>")[0]

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_survives_sanitization_byte_for_byte(self, language):
        item = PRIVACY_EMAIL_LOG[language]
        assert sanitize_html(item) == item


class TestOrderAttribution:
    """Revision 11: what an order keeps of the visit it came from."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_stands_among_the_categories(self, language):
        categories = PRIVACY[language].split('<section id="data-categories">')
        item = PRIVACY_ORDER_ATTRIBUTION[language]

        assert item in categories[1].split("</section>")[0]
        assert sanitize_html(item) == item

    @pytest.mark.parametrize(
        ("language", "consent", "facts"),
        [
            (
                "el",
                "Αν έχετε δεχθεί τα cookies",
                (
                    "άρθρο 6 παρ. 1 στοιχ. στ΄",
                    "άρθρο 21",
                    "μόνο στην καρτέλα",
                    "μπορεί να περιέχει και κάτι που σας προσδιορίζει",
                ),
            ),
            (
                "en",
                "If you have accepted statistics",
                (
                    "Article 6(1)(f)",
                    "Article 21",
                    "only in your browser's tab",
                    "may contain something that identifies you",
                ),
            ),
        ],
    )
    def test_the_channel_is_kept_without_consent(
        self, language, consent, facts
    ):
        """``OrderAttribution`` is written for every order, so its basis is
        no consent; what follows it needs one."""
        channel, visit = PRIVACY_ORDER_ATTRIBUTION[language].split("</li><li>")

        assert (consent in channel, visit.startswith(consent)) == (False, True)
        for fact in facts:
            assert fact in channel, fact


@pytest.mark.django_db
class TestAdminShowsEachParagraphOnce:
    """What the admin offers a privacy page at each revision: the rewrite
    already holds the backups paragraph, so it is not shown a second
    time."""

    @staticmethod
    def _shown(revision: int | None) -> str:
        page = _privacy("<p>Δική μας.</p>", revision=revision)
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        return str(model_admin.legal_update_text(page))

    @pytest.mark.parametrize("revision", [None, 1, 2])
    def test_a_page_before_the_rewrite_sees_the_paragraph_once_per_language(
        self, revision
    ):
        html = self._shown(revision)

        assert {
            language: html.count(PRIVACY_BACKUPS_RETENTION[language])
            for language in ("el", "en")
        } == {"el": 1, "en": 1}

    @pytest.mark.parametrize("revision", [3, 4])
    def test_a_page_after_the_rewrite_sees_the_additions_alone(self, revision):
        html = self._shown(revision)

        assert (html.count("<p>"), html.count("<section")) == (16, 4)
        assert all(
            PRIVACY_BACKUPS_RETENTION[language] in html
            for language in ("el", "en")
        )


class TestOutdatedWords:
    """What a correction puts right, by which a page that still says it is
    known: words of the text before it that the current one has not."""

    @pytest.mark.parametrize("language", ["el", "en"])
    def test_are_in_the_text_before_and_not_in_the_current_one(self, language):
        outdated = {
            update.revision: update.outdated[language]
            for update in LEGAL_TEXT_UPDATES
            if update.outdated
        }

        assert list(outdated) == [7, 8, 13]
        for revision in (7, 8):
            assert BEFORE_THE_ADDITIONS[language].count(outdated[revision]) == 1
            assert outdated[revision] not in PRIVACY[language]
        assert BEFORE_THE_PERIOD[language].count(outdated[13]) == 1
        assert outdated[13] not in TERMS[language]


class TestPendingLegalUpdates:
    def test_a_document_is_current_at_its_own_newest_update(self):
        """Revisions are numbered across the documents: the cookie
        policy's revision 4 is not the privacy policy's."""
        assert {
            slug: current_legal_revision(slug)
            for slug in (*LEGAL_DOCUMENT_SLUGS, "faq")
        } == {"terms": 13, "privacy": 15, "cookies": 4, "faq": None}

    def test_an_unstamped_page_is_shown_the_latest_rewrite(self):
        """Revision 3 rewrote the whole privacy policy, the server-log
        section of revision 1 and what revisions 5 to 15 changed included, so
        it is the only one to adopt."""
        assert [u.revision for u in pending_legal_updates("privacy", None)] == [
            3
        ]

    @pytest.mark.parametrize("revision", [1, 2])
    def test_a_page_before_the_rewrite_is_shown_the_rewrite_alone(
        self, revision
    ):
        assert [
            u.revision for u in pending_legal_updates("privacy", revision)
        ] == [3]

    @pytest.mark.parametrize("revision", [3, 4])
    def test_a_page_after_the_rewrite_is_shown_the_additions_alone(
        self, revision
    ):
        assert [
            u.revision for u in pending_legal_updates("privacy", revision)
        ] == [5, 6, 7, 8, 9, 10, 11, 14, 15]

    def test_an_update_the_rewrite_does_not_hold_is_still_pending(
        self, monkeypatch
    ):
        """Only text the replacement already holds is left out; an update
        made after it that it lacks, in either language, is shown."""
        rewrite = LegalTextUpdate(
            revision=10,
            slug="faq",
            sections={"el": "<p>a</p>", "en": "<p>a</p>"},
            replaces_document=True,
        )
        held = LegalTextUpdate(
            revision=11, slug="faq", sections={"el": "<p>a</p>"}
        )
        missing_in_one_language = LegalTextUpdate(
            revision=12,
            slug="faq",
            sections={"el": "<p>a</p>", "en": "<p>b</p>"},
        )
        missing = LegalTextUpdate(
            revision=13, slug="faq", sections={"el": "<p>c</p>"}
        )
        monkeypatch.setattr(
            legal_documents,
            "LEGAL_TEXT_UPDATES",
            (rewrite, held, missing_in_one_language, missing),
        )

        assert [u.revision for u in pending_legal_updates("faq", None)] == [
            10,
            12,
            13,
        ]

    def test_a_page_at_the_rewrite_is_shown_what_was_added(self):
        assert [
            (u.revision, u.sections, u.replaces_document)
            for u in pending_legal_updates("privacy", 3)
        ] == [
            (5, PRIVACY_BACKUPS_RETENTION, False),
            (6, PRIVACY_CHECKOUT_REMINDERS, False),
            (7, PRIVACY_COMPLAINTS, False),
            (8, PRIVACY_CUSTOMER_MESSAGES, False),
            (9, PRIVACY_EMAIL_LOG, False),
            (10, PRIVACY_EMAIL_LOG_PURPOSE, False),
            (11, PRIVACY_ORDER_ATTRIBUTION, False),
            (14, PRIVACY_QUIZ_REWARDS, False),
            (15, PRIVACY_NEWSLETTER_CHOICE, False),
        ]

    def test_a_current_page_has_none(self):
        assert (
            pending_legal_updates("privacy", current_legal_revision("privacy"))
            == []
        )

    def test_a_slug_nobody_updated_has_none(self):
        assert pending_legal_updates("faq", None) == []

    def test_updates_name_only_legal_documents(self):
        for update in LEGAL_TEXT_UPDATES:
            assert update.slug in LEGAL_DOCUMENT_SLUGS


def _privacy(body: str, *, revision: int | None = None) -> ContentPage:
    page = ContentPage.objects.create(
        slug="privacy", is_published=True, legal_text_revision=revision
    )
    ContentPageTranslation.objects.create(
        master=page, language_code=LANGUAGE, title="T", body=body
    )
    return page


def _request(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


class TestSeedAndReview(TestCase):
    def test_seed_stamps_legal_documents_as_current(self):
        seed_content_pages()

        for slug in LEGAL_DOCUMENT_SLUGS:
            page = ContentPage.objects.get(slug=slug)
            assert page.legal_text_revision == current_legal_revision(slug), (
                slug
            )
        assert pending_legal_reviews() == []

    def test_seed_leaves_other_pages_unstamped(self):
        seed_content_pages()

        assert ContentPage.objects.get(slug="faq").legal_text_revision is None

    def test_seeded_privacy_policy_carries_the_section(self):
        seed_content_pages()

        body = (
            ContentPage.objects.get(slug="privacy")
            .translations.get(language_code=LANGUAGE)
            .body
        )
        assert 'id="server-logs"' in body

    def test_an_unstamped_privacy_page_is_pending(self):
        page = _privacy("<p>Δική μας.</p>")

        pending = pending_legal_reviews()

        assert [(p.pk, u.revision) for p, u in pending] == [(page.pk, 3)]

    def test_admin_shows_the_text_to_add_on_a_pending_page(self):
        page = _privacy("<p>Δική μας.</p>")
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )

        fieldsets = model_admin.get_fieldsets(_request(user), page)
        html = str(model_admin.legal_update_text(page))

        assert fieldsets[0][1]["fields"] == ("legal_update_text",)
        assert 'id="server-logs"' in html
        # Both languages, so a bilingual store has its English text too.
        assert "Αρχεία καταγραφής διακομιστή" in html
        assert "Server logs" in html
        assert "{store_name}" not in html

    def test_admin_offers_a_language_only_what_it_lacks(self):
        """A rollout rewrote the Greek text and left the merchant's English:
        the Greek one is named as done, whatever the store is called."""
        site_host, _name = page_admin.tenant_document_context()
        page = _privacy(
            render_legal_document(
                "privacy", site_host=site_host, store_name="Α & Β"
            ),
            revision=5,
        )
        ContentPageTranslation.objects.create(
            master=page,
            language_code="en",
            title="T",
            body=f"<p>Ours.</p>{PRIVACY_COMPLAINTS['en']}",
        )
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        with (
            mock.patch.object(
                page_admin,
                "tenant_document_context",
                return_value=(site_host, "Α & Β"),
            ),
            translation.override("en"),
        ):
            later = str(model_admin.legal_update_text(page))
            page.legal_text_revision = None
            rewrite = str(model_admin.legal_update_text(page))

        updates = (
            PRIVACY_CHECKOUT_REMINDERS,
            PRIVACY_COMPLAINTS,
            PRIVACY_CUSTOMER_MESSAGES,
            PRIVACY_EMAIL_LOG,
            PRIVACY_EMAIL_LOG_PURPOSE,
            PRIVACY_ORDER_ATTRIBUTION,
            PRIVACY_QUIZ_REWARDS,
            PRIVACY_NEWSLETTER_CHOICE,
        )
        assert [
            (text["el"] in later, text["en"] in later) for text in updates
        ] == [
            (False, True),
            (False, False),
            (False, True),
            (False, True),
            (False, True),
            (False, True),
            (False, True),
            (False, True),
        ]
        assert (
            later.count("Greek: your page already has this text."),
            later.count("English: your page already has this text."),
        ) == (8, 1)
        assert (
            rewrite.count("Greek: your page already has this text."),
            "Εισαγωγή" in rewrite,
            "Introduction" in rewrite,
        ) == (1, False, True)

    def test_a_text_added_in_the_editor_is_not_offered_again(self):
        """The pages as the bundled TinyMCE saved them, after a merchant put
        every addition in: all of it through Source code, and what is no box
        copied from the page and pasted."""
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        boxes = {"checkout-reminders", "email-log"}

        for way, left in {"source": set(), "pasted": boxes}.items():
            with self.subTest(way=way), translation.override("en"):
                ContentPage.objects.filter(slug="privacy").delete()
                page = _privacy(SAVED_IN_THE_EDITOR[way]["el"], revision=5)
                ContentPageTranslation.objects.create(
                    master=page,
                    language_code="en",
                    title="T",
                    body=SAVED_IN_THE_EDITOR[way]["en"],
                )

                html = str(model_admin.legal_update_text(page))

                offered = set(re.findall(r'<div id="([a-z-]+)">', html))
                assert offered == left
                for language in ("Greek", "English"):
                    held = f"{language}: your page already has this text."
                    assert html.count(held) == 6 - len(left)

    def _offered(self, page: ContentPage) -> set[tuple[int, str]]:
        """The revision and language of each text the page is offered."""
        html = str(
            ContentPageAdmin(ContentPage, django_admin.site).legal_update_text(
                page
            )
        )
        site_host, store_name = page_admin.tenant_document_context()
        return {
            (update.revision, language)
            for update in pending_legal_updates(
                page.slug, page.legal_text_revision
            )
            for language, text in update.sections.items()
            if render_legal_fragment(
                text, site_host=site_host, store_name=store_name
            )
            in html
        }

    def test_an_old_passage_left_beside_the_new_one_is_offered_again(self):
        """Shoppers would read both: the address the Authority left, and the
        condition for messages to customers without its first half."""
        for way, old, revisions in (
            ("alone", "", set()),
            ("beside the old text", BEFORE_THE_ADDITIONS, {7, 8}),
        ):
            with self.subTest(way=way):
                ContentPage.objects.filter(slug="privacy").delete()
                page = _privacy(
                    WITH_EVERY_ADDITION["el"] + (old and old["el"]),
                    revision=5,
                )
                ContentPageTranslation.objects.create(
                    master=page,
                    language_code="en",
                    title="T",
                    body=WITH_EVERY_ADDITION["en"] + (old and old["en"]),
                )

                assert self._offered(page) == {
                    (revision, language)
                    for revision in revisions
                    for language in ("el", "en")
                }

    def test_a_new_document_beside_the_old_one_is_offered_again(self):
        """It holds the corrections made since it."""
        site_host, store_name = page_admin.tenant_document_context()
        document = render_legal_document(
            "privacy", site_host=site_host, store_name=store_name
        )
        page = _privacy(document)
        assert self._offered(page) == {(3, "en")}

        page.translations.update(body=document + BEFORE_THE_ADDITIONS["el"])

        assert self._offered(ContentPage.objects.get(pk=page.pk)) == {
            (3, "el"),
            (3, "en"),
        }

    def test_a_boxs_note_may_stand_in_its_box_alone(self):
        """Outside it, in either language, shoppers read it."""
        for revision, box in (
            (6, PRIVACY_CHECKOUT_REMINDERS),
            (9, PRIVACY_EMAIL_LOG),
        ):
            for language in ("el", "en"):
                with self.subTest(revision=revision, note=language):
                    ContentPage.objects.filter(slug="privacy").delete()
                    note = re.sub(r"</?(div|li|p)[^>]*>", "", box[language])
                    page = _privacy(
                        f"{WITH_EVERY_ADDITION['el']}<p>{note}</p>",
                        revision=5,
                    )

                    assert {
                        offered
                        for offered, code in self._offered(page)
                        if code == "el"
                    } == {revision}

    def test_a_box_counts_whatever_its_note_says(self):
        """The page shows the store's facts in its place."""
        for note in (
            "",
            "Δική μας σημείωση.",
            re.sub(r"</?div[^>]*>", "", PRIVACY_CHECKOUT_REMINDERS["en"]),
        ):
            with self.subTest(note=note):
                ContentPage.objects.filter(slug="privacy").delete()
                page = _privacy(
                    f'<p>Δική μας.</p><div id="checkout-reminders">{note}</div>'
                    f'<ul><li><div id="email-log">{note}</div></li></ul>',
                    revision=5,
                )

                assert {
                    revision
                    for revision, language in self._offered(page)
                    if language == "el"
                } == {7, 8, 10, 11, 14, 15}

    def test_what_the_page_hides_is_offered_again(self):
        """Shoppers read neither the words nor the boxes there, an old
        passage included."""
        added = WITH_EVERY_ADDITION["el"]
        for body, offered in (
            (
                f"<p>Δική μας.</p><div hidden>{added}</div>",
                {*range(6, 12), 14, 15},
            ),
            (f"{added}<div hidden>{BEFORE_THE_ADDITIONS['el']}</div>", set()),
        ):
            with self.subTest(offered=offered):
                ContentPage.objects.filter(slug="privacy").delete()
                page = _privacy(body, revision=5)

                assert {
                    revision
                    for revision, language in self._offered(page)
                    if language == "el"
                } == offered

    def test_the_page_looks_up_the_stores_domain_once(self):
        """Not once per update and language it compares."""
        page = _privacy("<p>Δική μας.</p>", revision=5)
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        with mock.patch.object(
            page_admin,
            "tenant_document_context",
            wraps=page_admin.tenant_document_context,
        ) as looked_up:
            response = model_admin.changeform_view(_request(user), str(page.pk))
            response.render()

        assert PRIVACY_COMPLAINTS["el"] in response.content.decode()
        assert looked_up.call_count == 1

    def test_a_box_copied_without_its_code_is_still_offered(self):
        """Shoppers would read its note."""
        note = re.sub(r"</?div[^>]*>", "", PRIVACY_CHECKOUT_REMINDERS["el"])
        page = _privacy(note, revision=5)
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)

        assert PRIVACY_CHECKOUT_REMINDERS["el"] in str(
            model_admin.legal_update_text(page)
        )

    def _help(self, page: ContentPage) -> str:
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        with translation.override("en"):
            return model_admin.get_fieldsets(_request(User()), page)[0][1][
                "description"
            ]

    def test_the_help_names_the_languages_that_lack_the_text(self):
        """The rollout updated the Greek text and left the English one."""
        page = _privacy(WITH_EVERY_ADDITION["el"], revision=5)
        assert "Still without" not in self._help(page)
        english = ContentPageTranslation.objects.create(
            master=page, language_code="en", title="T", body="<p>Ours.</p>"
        )
        page = ContentPage.objects.get(pk=page.pk)
        assert "Still without all of the new text: English. " in self._help(
            page
        )

        page.legal_text_revision = None
        assert "Still without the new text: Greek, English. " in self._help(
            page
        )

        page.legal_text_revision = 5
        english.body = WITH_EVERY_ADDITION["en"]
        english.save()
        page = ContentPage.objects.get(pk=page.pk)
        assert self._help(page) == (
            "Every language of this page already has the platform's new text. "
            'Select the page in the list and run "Mark platform legal update '
            'as reviewed".'
        )

    def test_the_help_names_a_served_language_with_no_text(self):
        page = _privacy(WITH_EVERY_ADDITION["el"], revision=5)

        with mock.patch.object(
            page_admin, "served_locales", return_value=frozenset({"el", "en"})
        ):
            assert "new text: English. " in self._help(page)

    def test_admin_escapes_the_store_name_it_substitutes(self):
        page = _privacy("<p>Δική μας.</p>")
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        original = page_admin.tenant_document_context
        page_admin.tenant_document_context = lambda: (
            "example.gr",
            "<script>x</script>",
        )
        try:
            html = str(model_admin.legal_update_text(page))
        finally:
            page_admin.tenant_document_context = original

        assert "<script>" not in html

    def test_admin_adds_nothing_to_a_current_page(self):
        page = _privacy("<p>x</p>", revision=current_legal_revision("privacy"))
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )

        fieldsets = model_admin.get_fieldsets(_request(user), page)

        assert all(
            "legal_update_text" not in options["fields"]
            for _name, options in fieldsets
        )

    def test_marking_reviewed_clears_the_flag(self):
        _privacy("<p>Δική μας.</p>")
        ContentPage.objects.create(slug="cookies")
        ContentPage.objects.create(slug="faq")
        model_admin = ContentPageAdmin(ContentPage, django_admin.site)
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )

        request = _request(user)
        request.POST = QueryDict(
            f"newest_legal_revision={newest_legal_revision()}"
        )
        model_admin.mark_legal_update_reviewed(
            request, ContentPage.objects.all()
        )

        assert pending_legal_reviews() == []
        # Each page at its own document's newest update; the FAQ is no
        # legal document: nothing to review, nothing stamped.
        assert dict(
            ContentPage.objects.values_list("slug", "legal_text_revision")
        ) == {"privacy": 15, "cookies": 4, "faq": None}


def _legal_alerts(user) -> list:
    """The dashboard's legal-update alerts, as ``user`` would see them."""
    request = RequestFactory().get("/admin/")
    request.user = user
    return StoreAlerts(request=request)._legal_updates()


class TestDashboardBanner(TestCase):
    def test_lists_pending_pages_for_someone_who_edits_them(self):
        page = _privacy("<p>Δική μας.</p>")
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )

        alerts = _legal_alerts(user)

        assert len(alerts) == 1
        assert (
            f"/page_config/contentpage/{page.pk}/change/"
            in alerts[0]["items"][0]
        )

    def test_hidden_from_someone_who_cannot_edit_them(self):
        _privacy("<p>Δική μας.</p>")
        user = User.objects.create_user(
            email="viewer@example.com", password="x"
        )

        assert _legal_alerts(user) == []

    def test_empty_when_nothing_is_pending(self):
        _privacy("<p>x</p>", revision=current_legal_revision("privacy"))
        user = User.objects.create_superuser(
            email="owner@example.com", password="x"
        )

        assert _legal_alerts(user) == []


class TestLegalTextStatusCommand(TestCase):
    def test_reports_success_with_no_tenants_behind(self):
        out = StringIO()
        call_command("legal_text_status", stdout=out)

        assert "current" in out.getvalue()
