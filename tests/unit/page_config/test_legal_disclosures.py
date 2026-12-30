"""What the legal pages state about the store is generated from its setup.

``page_config.legal_disclosures`` turns the store's configuration into
the cookie table, the recipients table, the seller and the data
protection officer, each time a legal page is read, so a store that
switches a service on or off is described as it is.
"""

from __future__ import annotations

import re

import pytest
from django.test import override_settings
from django.utils import timezone, translation
from extra_settings.models import Setting
from rest_framework.test import APIClient, APIRequestFactory

from order.checkout.legal_acceptance import (
    LegalAcceptance,
    LegalDocumentChangedError,
    OrderLegalAcceptanceService,
)
from order.enum.legal_acceptance import LegalAcceptanceSource
from order.factories import OrderFactory
from order.models.legal_acceptance import OrderLegalAcceptance
from order.payments.payment import registered_provider_codes
from page_config import legal_disclosures
from page_config.legal_disclosures import (
    AI_PROVIDER_TRANSFERS,
    CARRIER_TRANSFERS,
    GENERATED_BLOCKS,
    GOOGLE_ANALYTICS,
    PAYMENT_RECIPIENTS,
    TIKTOK_PIXEL,
    browser_services,
    expand_generated_blocks,
    recipients,
    split_boxes,
)
from page_config.legal_texts import (
    COOKIES,
    PRIVACY,
    PRIVACY_PAGE_FORMS,
    TERMS,
)
from page_config.models import (
    ContentPage,
    ContentPageTranslation,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from shipping.interfaces import registered_providers
from shipping.models import ShippingProvider
from tenant.enum import AIProvider
from tests.utils.legal import publish_checkout_legal_documents
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from videos.models import EmbeddedVideo

pytestmark = pytest.mark.django_db

PLATFORM = [
    "The provider of the GrooveShop platform the store runs on",
    "Hetzner Online GmbH",
    "Cloudflare, Inc.",
]


@pytest.fixture
def store():
    tenant = store_tenant("acme", default_locale="en")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


def _names(found) -> list[str]:
    with translation.override("en"):
        return [str(recipient.name) for recipient in found]


def _write(**values: str) -> None:
    for name, value in values.items():
        Setting.objects.update_or_create(
            name=name,
            defaults={"value_type": Setting.TYPE_STRING, "value_string": value},
        )


class TestEveryProviderIsDescribed:
    """A provider the platform can use with no entry here would make the
    store's privacy policy fail to render: each list is complete."""

    def test_every_payment_provider(self):
        assert set(PAYMENT_RECIPIENTS) == set(registered_provider_codes())

    def test_every_carrier(self):
        assert {carrier.code for carrier in registered_providers()} <= set(
            CARRIER_TRANSFERS
        )
        assert set(CARRIER_TRANSFERS) == {"acs", "boxnow", "flat_rate"}

    def test_every_ai_provider(self):
        assert set(AI_PROVIDER_TRANSFERS) == set(AIProvider)


class TestBrowserServices:
    def test_a_store_with_nothing_switched_on_has_none(self, store):
        assert browser_services(store) == []

    def test_the_services_the_store_switched_on(self, store):
        store.ga_tracking_id = "G-ABC123"
        store.tiktok_pixel_id = "C0ABCDEFGH123"

        assert browser_services(store) == [GOOGLE_ANALYTICS, TIKTOK_PIXEL]


class TestRecipients:
    @override_settings(EMAIL_TRANSPORT="smtp")
    def test_a_bare_store_discloses_to_the_platform_alone(self, store):
        assert _names(recipients(store)) == PLATFORM

    @override_settings(EMAIL_TRANSPORT="resend")
    def test_the_providers_the_store_uses_now(self, store):
        PayWayFactory.create_online_payment(provider_code="stripe")
        PayWayFactory.create_online_payment(
            provider_code="viva_wallet", active=False
        )
        PayWayFactory.create_offline_payment()
        # Every carrier is seeded switched off; the store switches ACS on
        # and its own delivery, which hands the parcel to no one.
        ShippingProvider.objects.filter(code__in=("acs", "flat_rate")).update(
            is_active=True
        )
        store.meta_capi_access_token = "token"
        switch_store_settings(MYDATA_ENABLED=True)

        assert _names(recipients(store)) == [
            *PLATFORM,
            "Resend",
            "Stripe",
            "ACS Courier",
            "Meta (Facebook, Instagram)",
            "Independent Authority for Public Revenue (ΑΑΔΕ)",
        ]

    @override_settings(EMAIL_TRANSPORT="smtp")
    @pytest.mark.parametrize("widget", [True, False], ids=["shown", "hidden"])
    def test_the_ai_provider_while_agent_commerce_is_on(self, store, widget):
        """The shopping chat answers at ``/chat`` whether or not the store
        shows its widget."""
        store.ai_provider = AIProvider.MISTRAL
        store.agent_commerce_enabled = True
        switch_store_settings(
            AGENT_COMMERCE_ENABLED=True, CHAT_WIDGET_ENABLED=widget
        )

        found = recipients(store)

        assert _names(found) == [*PLATFORM, "Mistral AI"]
        with translation.override("en"):
            assert str(found[-1].outside_eu) == "No"

    @override_settings(EMAIL_TRANSPORT="smtp")
    @pytest.mark.parametrize(
        ("plan", "switch"),
        [(False, True), (True, False)],
        ids=["plan-off", "switched-off"],
    )
    def test_no_ai_provider_while_agent_commerce_is_off(
        self, store, plan, switch
    ):
        store.ai_provider = AIProvider.MISTRAL
        store.agent_commerce_enabled = plan
        switch_store_settings(
            AGENT_COMMERCE_ENABLED=switch, CHAT_WIDGET_ENABLED=True
        )

        assert _names(recipients(store)) == PLATFORM


class TestExpandGeneratedBlocks:
    def test_a_body_without_markers_is_returned_as_it_is(self, store):
        body = "<p>Our own terms.</p>"

        assert expand_generated_blocks(body, language="en") is body

    def test_the_markers_are_replaced_with_the_store_facts(self, store):
        _write(
            INVOICE_SELLER_NAME="Acme Gadgets",
            INVOICE_SELLER_VAT_ID="EL123456789",
            DATA_PROTECTION_OFFICER_CONTACT="dpo@acme.test",
        )
        body = (
            '<h2>Who</h2><div id="store-identity"><p>note</p></div>'
            '<div id="data-protection-officer"><p>note</p></div>'
            '<div id="cookie-services"><p>note</p></div>'
        )

        expanded = expand_generated_blocks(body, language="en")

        assert expanded == (
            "<h2>Who</h2>"
            "<p>Acme Gadgets<br>VAT number (ΑΦΜ): EL123456789</p>\n"
            "<p>The store has appointed a data protection officer, whom "
            "you can reach at: dpo@acme.test</p>\n"
            "<p>The store does not use cookies or similar technologies of "
            "third parties at the moment.</p>\n"
        )

    def test_a_marker_whose_id_follows_other_attributes(self, store):
        body = (
            '<div class="note" id="cookie-services"><p>note</p></div>'
            '<div data-id="store-identity"><p>kept</p></div>'
        )

        assert expand_generated_blocks(body, language="en") == (
            "<p>The store does not use cookies or similar technologies of "
            "third parties at the moment.</p>\n"
            '<div data-id="store-identity"><p>kept</p></div>'
        )

    def test_a_marker_whose_note_holds_a_div_is_replaced_whole(self, store):
        body = (
            '<div id="cookie-services"><div>note</div><p>more</p></div>'
            "<p>after</p>"
        )

        assert expand_generated_blocks(body, language="en") == (
            "<p>The store does not use cookies or similar technologies of "
            "third parties at the moment.</p>\n"
            "<p>after</p>"
        )

    def test_a_marker_after_other_line_breaks_is_found_where_it_stands(
        self, store
    ):
        body = (
            '<p>one\u2028two</p>\r\n<div id="cookie-services"><p>note</p></div>'
        )

        assert expand_generated_blocks(body, language="en") == (
            "<p>one\u2028two</p>\r\n"
            "<p>The store does not use cookies or similar technologies of "
            "third parties at the moment.</p>\n"
        )

    def test_blank_facts_state_nothing(self, store):
        body = (
            '<div id="store-identity"><p>note</p></div>'
            '<div id="data-protection-officer"><p>note</p></div>'
        )

        assert expand_generated_blocks(body, language="en") == "\n\n"

    def test_in_the_language_of_the_page(self, store):
        store.clarity_project_id = "a1b2c3d4e5"
        store.save()

        expanded = expand_generated_blocks(
            '<div id="cookie-services"><p>note</p></div>', language="el"
        )

        assert (
            "<td>_clck: δεν δημοσιεύεται από τον πάροχο<br>"
            "_clsk: δεν δημοσιεύεται από τον πάροχο<br>"
            "CLID: δεν δημοσιεύεται από τον πάροχο<br>"
            "MUID: δεν δημοσιεύεται από τον πάροχο</td>"
            "<td>Ναι (ΗΠΑ)</td>"
        ) in expanded


@pytest.mark.parametrize(
    ("days", "language", "kept"),
    [
        (None, "en", "are deleted at the latest 365 days after you send them."),
        (None, "el", "διαγράφονται το αργότερο 365 ημέρες αφού τις στείλετε."),
        (1, "en", "are deleted at the latest 1 day after you send them."),
        (1, "el", "διαγράφονται το αργότερο 1 ημέρα αφού τις στείλετε."),
        (0, "en", "No time limit is set for your answers"),
        (0, "el", "Δεν έχει οριστεί χρονικό όριο για τις απαντήσεις σας"),
    ],
)
def test_the_answers_to_a_form_are_kept_for_the_days_the_store_set(
    store, days, language, kept
):
    """The number the nightly purge deletes by
    (``forms.tasks.purge_expired_form_answers``)."""
    if days is not None:
        set_store_setting_int("FORM_ANSWERS_RETENTION_DAYS", days)

    expanded = expand_generated_blocks(
        PRIVACY_PAGE_FORMS[language], language=language
    )

    assert expanded.count(kept) == 1
    assert "form-answers" not in expanded


@pytest.mark.parametrize(
    ("days", "language", "kept"),
    [
        (None, "en", "90 days."),
        (None, "el", "90 ημέρες."),
        (1, "en", "1 day."),
        (1, "el", "1 ημέρα."),
        (0, "en", "no time limit is set."),
        (0, "el", "δεν έχει οριστεί χρονικό όριο."),
    ],
)
def test_the_email_log_is_kept_for_the_days_the_store_set(
    store, days, language, kept
):
    """The number the nightly purge deletes by
    (``emails.tasks.purge_expired_email_logs``): the setting's default, the
    store's own, or 0, which keeps every row."""
    if days is not None:
        set_store_setting_int("EMAIL_LOG_RETENTION_DAYS", days)

    expanded = expand_generated_blocks(
        '<li><div id="email-log">note</div></li>', language=language
    )

    assert (
        expanded
        == {
            "en": (
                "<li>The log of the emails the store sends you (for each one its "
                "type, subject and language, when it was sent and whether it was "
                "delivered, with your address in a partly hidden and in a hashed "
                f"form, without the text of the email): {kept} The list of who "
                "each newsletter went to (your address in a hashed form, the "
                "language, when it was sent, whether it was delivered and "
                "whether you unsubscribed through it) is kept as long, counted from the end of its sending.\n</li>"
            ),
            "el": (
                "<li>Το αρχείο των email που σας στέλνει το κατάστημα (για κάθε "
                "email το είδος, το θέμα και η γλώσσα του, πότε στάλθηκε και αν "
                "παραδόθηκε, με τη διεύθυνσή σας σε μερικώς κρυμμένη και σε "
                "κατακερματισμένη (hashed) μορφή, χωρίς το κείμενο του email): "
                f"{kept} Η λίστα με το σε ποιους στάλθηκε κάθε newsletter (η "
                "διεύθυνσή σας σε κατακερματισμένη (hashed) μορφή, η γλώσσα, "
                "πότε στάλθηκε, αν παραδόθηκε και αν διαγραφήκατε από αυτό) "
                "τηρείται για το ίδιο διάστημα, "
                "από το τέλος της αποστολής του.\n</li>"
            ),
        }[language]
    )


@override_settings(EMAIL_TRANSPORT="smtp")
@pytest.mark.parametrize(
    ("language", "row"),
    [
        (
            "el",
            (
                "<tr><td>Cloudflare, Inc.</td><td>Παραδίδει τον ιστότοπο και τον "
                "προστατεύει από επιθέσεις: κάθε αίτημα διέρχεται από το δίκτυό "
                "της. Αποθηκεύει επίσης, στην ΕΕ, τα κρυπτογραφημένα αντίγραφα "
                "ασφαλείας της πλατφόρμας.</td><td>Ναι (ΗΠΑ)</td></tr>"
            ),
        ),
        (
            "en",
            (
                "<tr><td>Cloudflare, Inc.</td><td>Delivers the site and protects "
                "it from attacks: every request passes through its network. It "
                "also stores the platform&#x27;s encrypted backups, in the "
                "EU.</td><td>Yes (USA)</td></tr>"
            ),
        ),
    ],
)
def test_the_recipients_name_where_the_backups_are_stored(store, language, row):
    """Cloudflare's row says it holds the platform's encrypted backups, in
    the EU (grooveshop-django-api#1163); its transfer flag stays the one
    its network carries."""
    expanded = expand_generated_blocks(
        '<div id="data-recipients"><p>note</p></div>', language=language
    )

    assert row in expanded


@override_settings(EMAIL_TRANSPORT="smtp")
@pytest.mark.parametrize(
    ("language", "row"),
    [
        (
            "el",
            (
                "<tr><td>Google (YouTube)</td><td>Ορισμένες σελίδες του "
                "καταστήματος δείχνουν βίντεο του YouTube, μέσω των υπηρεσιών "
                "YouTube API Services. Μόνο όταν παίξετε ένα βίντεο ή το "
                "ανοίξετε στο YouTube, η Google λαμβάνει τη διεύθυνση IP σας, "
                "την ταυτότητα του προγράμματος περιήγησής σας, τον ιστότοπο "
                "από τον οποίο ήρθατε και ποιο βίντεο βλέπετε, και μπορεί να "
                "αποθηκεύσει στοιχεία στη συσκευή σας. "
                '<a href="https://policies.google.com/privacy" target="_blank" '
                'rel="noopener noreferrer">Πολιτική απορρήτου της Google</a>'
                "</td><td>Ναι (ΗΠΑ)</td></tr>"
            ),
        ),
        (
            "en",
            (
                "<tr><td>Google (YouTube)</td><td>Some of the store&#x27;s "
                "pages show YouTube videos, through YouTube API Services. Only "
                "when you play a video, or open it on YouTube, does Google "
                "receive your IP address, your browser&#x27;s identification, "
                "the site you came from and which video you watch, and it may "
                "store data on your device. "
                '<a href="https://policies.google.com/privacy" target="_blank" '
                'rel="noopener noreferrer">Google Privacy Policy</a>'
                "</td><td>Yes (USA)</td></tr>"
            ),
        ),
    ],
)
def test_youtube_is_named_while_a_text_embeds_a_video(store, language, row):
    """YouTube's developer policies, III.A.2 (grooveshop-django-api#1265)."""
    marker = '<div id="data-recipients"><p>note</p></div>'
    assert "YouTube" not in expand_generated_blocks(marker, language=language)

    video = EmbeddedVideo.objects.create(
        video_id="dQw4w9WgXcQ", seen_at=timezone.now()
    )
    assert row in expand_generated_blocks(marker, language=language)

    video.delete()
    assert "YouTube" not in expand_generated_blocks(marker, language=language)


class TestSplitBoxes:
    """What the review of a legal update reads: what shoppers see."""

    BOX = '<div id="email-log">Note.</div>'

    @pytest.mark.parametrize(
        ("body", "text", "boxes"),
        [
            (f"<p>a</p>{BOX}<p>b</p>", "<p>a</p><p>b</p>", {"email-log": BOX}),
            (f"<p>a</p><div hidden><p>x</p>{BOX}</div>b", "<p>a</p>b", {}),
            (
                f'<ul class="hidden"><li>x<br>x</li><li>{BOX}</li></ul><p>b</p>',
                "<p>b</p>",
                {},
            ),
            (
                f'<div style="display:none"><section>{BOX}</section></div>{BOX}',
                "",
                {"email-log": BOX},
            ),
        ],
        ids=["shown", "ancestor", "list", "one hidden, one shown"],
    )
    def test_what_an_element_hides_is_left_out(self, body, text, boxes):
        assert split_boxes(body) == (text, boxes)

    @pytest.mark.parametrize(
        "box",
        [
            '<div hidden id="email-log">Note.</div>',
            '<div id="email-log"><p class="hidden">Note.</p></div>',
        ],
        ids=["its own tag", "its note"],
    )
    def test_a_box_that_hides_itself_is_shown(self, store, box):
        """The page has the store's facts in its place, all of it replaced."""
        body = f"<p>a</p>{box}<p>b</p>"

        assert split_boxes(body) == ("<p>a</p><p>b</p>", {"email-log": box})
        assert expand_generated_blocks(body, language="en") == (
            expand_generated_blocks(
                f"<p>a</p>{self.BOX}<p>b</p>", language="en"
            )
        )


class TestTheSeededTexts:
    """Every block the documents mark is one the module fills in, in both
    languages alike, and the review's findings are gone."""

    @pytest.mark.parametrize(
        "texts", [TERMS, PRIVACY, COOKIES], ids=["terms", "privacy", "cookies"]
    )
    def test_both_languages_mark_the_same_known_blocks(self, texts):
        blocks = {
            language: re.findall(r'<div id="([a-z-]+)">', text)
            for language, text in texts.items()
        }
        sections = {
            language: re.findall(r'<section id="([a-z0-9-]+)">', text)
            for language, text in texts.items()
        }

        assert blocks["el"] == blocks["en"]
        assert set(blocks["el"]) <= set(GENERATED_BLOCKS)
        assert sections["el"] == sections["en"]

    def test_which_blocks_each_document_marks(self):
        def blocks(text: str) -> list[str]:
            return re.findall(r'<div id="([a-z-]+)">', text)

        assert blocks(TERMS["el"]) == ["store-identity"]
        assert blocks(PRIVACY["el"]) == [
            "store-identity",
            "data-protection-officer",
            "checkout-reminders",
            "reading-streak",
            "form-answers",
            "data-recipients",
            "email-log",
        ]
        assert blocks(COOKIES["el"]) == ["cookie-services"]

    @pytest.mark.parametrize(
        "phrase",
        [
            # Consent and acceptance by browsing (C-673/17; ν. 2251/1994).
            "Χρησιμοποιώντας την ιστοσελίδα μας συμφωνείς",
            "αποτελεί τεκμήριο ότι ο επισκέπτης",
            # A unilateral change without notice.
            "χωρίς προειδοποίηση",
            # Statistics-only and anonymous claims.
            "αποκλειστικά στατιστικούς σκοπούς",
            "συλλέγοντας και αναφέροντας ανώνυμα",
            # Consent given to the third party (C-40/17).
            "απευθείας στον κάτοχο του εν λόγω cookie",
            # Data the platform does not collect, and the typo.
            "ημερομηνία γέννησης",
            "FAX",
            "μπομπορείς",
        ],
    )
    def test_the_review_findings_are_gone(self, phrase):
        for texts in (TERMS, PRIVACY, COOKIES):
            assert phrase not in texts["el"]


def test_the_module_reads_the_bound_store(store, monkeypatch):
    """The page is expanded for the store serving the request."""
    seen = []
    monkeypatch.setitem(
        legal_disclosures.GENERATED_BLOCKS,
        "cookie-services",
        lambda tenant: seen.append(tenant) or "",
    )

    expand_generated_blocks(
        '<div id="cookie-services"><p>note</p></div>', language="en"
    )

    assert seen == [store]


def test_offline_pay_ways_name_no_payment_provider(store):
    PayWayFactory.create_offline_payment(
        provider_code="boxnow_pay_on_the_go",
        settlement=PaySettlement.CARRIER_TERMINAL,
    )

    with override_settings(EMAIL_TRANSPORT="smtp"):
        assert _names(recipients(store)) == PLATFORM


def _cookie_policy() -> None:
    page = ContentPage.objects.create(slug="cookies", is_published=True)
    page.set_current_language("en")
    page.title = "Cookie Policy"
    page.body = '<h2>Services</h2><div id="cookie-services"><p>note</p></div>'
    page.save()


def test_the_page_is_served_with_the_services_switched_on_now(store):
    """The text is stored once; the table follows the store's setup."""
    _cookie_policy()

    def table() -> str:
        return (
            APIClient()
            .get("/api/v1/content-page/cookies")
            .json()["translations"]["en"]["body"]
        )

    assert table() == (
        "<h2>Services</h2><p>The store does not use cookies or similar "
        "technologies of third parties at the moment.</p>\n"
    )

    store.openai_pixel_id = "8MktrqpXN1MRdD2NUfkXmU"
    store.save()

    assert "<td>__oppref: 30 days<br>__obref: 365 days</td>" in table()
    assert ContentPage.objects.get(slug="cookies").translations.get().body == (
        '<h2>Services</h2><div id="cookie-services"><p>note</p></div>'
    )


@override_settings(EMAIL_TRANSPORT="smtp")
def test_an_order_records_the_policy_the_shopper_was_served(store):
    """Checkout records the privacy policy as the page serves it at that
    moment, and a later order the table after the store's change, while
    the first keeps what its shopper read."""
    publish_checkout_legal_documents()
    ContentPageTranslation.objects.filter(
        master__slug="privacy", language_code="en"
    ).update(body='<div id="data-recipients"><p>note</p></div>')

    def served() -> str:
        return (
            APIClient()
            .get("/api/v1/content-page/privacy")
            .json()["translations"]["en"]["body"]
        )

    def placed():
        order = OrderFactory(language_code="en")
        OrderLegalAcceptanceService.record(
            order,
            LegalAcceptance(
                source=LegalAcceptanceSource.CHECKOUT_CONSENT,
                documents=OrderLegalAcceptanceService.documents_in_force("en"),
            ),
        )
        return order

    def recorded(order) -> str:
        return OrderLegalAcceptance.objects.get(
            order=order, document__page__slug="privacy"
        ).document.body

    read_first, first = served(), placed()
    PayWayFactory.create_online_payment(provider_code="stripe")
    read_second, second = served(), placed()

    assert "<td>Stripe</td>" not in read_first
    assert "<td>Stripe</td>" in read_second
    assert (recorded(first), recorded(second)) == (read_first, read_second)


@override_settings(EMAIL_TRANSPORT="smtp")
def test_the_version_served_follows_the_store_and_is_the_one_checkout_compares(
    store,
):
    """The hash a legal page is served with is the version checkout
    records, generated blocks included: a store change that rewrites one
    moves the hash with the text, and an order that sends the hash shown
    before is refused, naming that text alone (#1140)."""
    publish_checkout_legal_documents()
    ContentPageTranslation.objects.filter(
        master__slug="privacy", language_code="en"
    ).update(body='<div id="data-recipients"><p>note</p></div>')

    def shown() -> dict[str, str]:
        return {
            slug: APIClient()
            .get(f"/api/v1/content-page/{slug}")
            .json()["contentHashes"]["en"]
            for slug in ("terms", "privacy")
        }

    def in_force() -> dict[str, str]:
        documents = OrderLegalAcceptanceService.documents_in_force("en")
        return {
            document.page.slug: document.content_hash for document in documents
        }

    first = shown()
    assert first == in_force()
    PayWayFactory.create_online_payment(provider_code="stripe")
    second = shown()

    assert second == in_force()
    assert second["terms"] == first["terms"]
    assert second["privacy"] != first["privacy"]
    request = APIRequestFactory().post("/api/v1/order")
    with (
        translation.override("en"),
        pytest.raises(LegalDocumentChangedError) as refused,
    ):
        OrderLegalAcceptanceService.accept(request, shown=first)
    assert refused.value.documents == ("privacy",)


@override_settings(EMAIL_TRANSPORT="smtp")
def test_a_provider_with_two_pay_ways_is_named_once(store):
    first = PayWayFactory.create_online_payment(provider_code="stripe")
    second = PayWayFactory.create_online_payment(provider_code="stripe")
    assert first.sort_order != second.sort_order

    assert _names(recipients(store)) == [*PLATFORM, "Stripe"]


@override_settings(EMAIL_TRANSPORT="smtp")
def test_a_provider_code_is_read_as_the_payment_registry_reads_it(store):
    """The registry takes ``Stripe`` for ``stripe``; so does the table,
    which names the provider once."""
    PayWayFactory.create_online_payment(provider_code="Stripe")
    PayWayFactory.create_online_payment(provider_code="stripe")

    assert _names(recipients(store)) == [*PLATFORM, "Stripe"]


@override_settings(EMAIL_TRANSPORT="smtp")
def test_a_provider_the_platform_does_not_know_is_named_as_it_is(store):
    PayWayFactory.create_online_payment(provider_code="paypal")
    ShippingProvider.objects.create(
        code="dhl", name="DHL Express", is_active=True
    )

    with translation.override("en"):
        assert [
            (str(found.name), str(found.outside_eu))
            for found in recipients(store)[len(PLATFORM) :]
        ] == [("paypal", "Ask the store"), ("DHL Express", "Ask the store")]


@override_settings(EMAIL_TRANSPORT="smtp")
def test_checkout_records_a_policy_that_names_an_unknown_provider(store):
    """The privacy policy a checkout records lists the store's providers:
    one the platform does not know never fails the order."""
    publish_checkout_legal_documents()
    ContentPageTranslation.objects.filter(
        master__slug="privacy", language_code="en"
    ).update(body='<div id="data-recipients"><p>note</p></div>')
    PayWayFactory.create_online_payment(provider_code="paypal")

    privacy = next(
        version
        for version in OrderLegalAcceptanceService.documents_in_force("en")
        if version.page.slug == "privacy"
    )

    assert (
        "<tr><td>paypal</td><td>Takes your payment: receives the amount and "
        "the order&#x27;s details.</td><td>Ask the store</td></tr>"
    ) in privacy.body


@pytest.mark.parametrize(
    ("language", "message"),
    [
        (
            "en",
            "If you turn on device notifications, your browser’s push service receives a subscription address and an encrypted message about your order or a favourite back in stock.",
        ),
        (
            "el",
            "Αν ενεργοποιήσετε τις ειδοποιήσεις στη συσκευή σας, η υπηρεσία ειδοποιήσεων του προγράμματος περιήγησής σας λαμβάνει μια διεύθυνση εγγραφής και ένα κρυπτογραφημένο μήνυμα για την παραγγελία σας ή για αγαπημένο προϊόν που είναι ξανά διαθέσιμο.",
        ),
    ],
)
def test_push_services_are_named_only_while_available(store, language, message):
    marker = '<div id="data-recipients"><p>note</p></div>'
    names = "Google, Mozilla, Apple, Microsoft"
    assert names not in expand_generated_blocks(marker, language=language)
    switch_store_settings(WEB_PUSH_ENABLED=True)
    assert f"<td>{names}</td><td>{message}</td>" in expand_generated_blocks(
        marker, language=language
    )
    switch_store_settings(CUSTOMER_ACCOUNTS_ENABLED=False)
    assert names not in expand_generated_blocks(marker, language=language)
