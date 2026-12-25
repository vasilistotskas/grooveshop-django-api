"""The store admin's campaign pages: writing, what is missing, the preview
and the test send."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.timezone import localtime
from pytest_django.asserts import assertRedirects

from emails.models import EmailLog
from newsletter import daily
from newsletter.models import (
    MAX_PRODUCTS,
    CampaignProduct,
    NewsletterCampaign,
)
from product.factories.category import ProductCategoryFactory
from product.factories.product import ProductFactory
from product.models import Product
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.conftest import (
    campaign_of,
    legal_details,
    order,
    started,
    subscriber,
)
from tests.integration.texts.conftest import staff_client
from tests.utils.store_settings import switch_store_settings
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models import UserSubscription

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture
def writer(store):
    return staff_client(store, TenantMembershipRole.STAFF)


@pytest.fixture
def owner(store, sender):
    return staff_client(store, TenantMembershipRole.OWNER)


def url(name: str, *args) -> str:
    return reverse(f"admin:newsletter_newslettercampaign_{name}", args=args)


def _form(topic, *, products=(), **fields):
    """What the change form posts, with one line per product."""
    data = {
        "name": "Spring",
        "topic": topic.pk,
        "subject": "Θέμα",
        "preheader": "",
        "body": "<p>Κείμενο</p>",
        "button_label": "",
        "button_url": "",
        "campaign_products-TOTAL_FORMS": str(len(products)),
        "campaign_products-INITIAL_FORMS": "0",
        "campaign_products-MIN_NUM_FORMS": "0",
        "campaign_products-MAX_NUM_FORMS": str(MAX_PRODUCTS),
        **fields,
    }
    for number, product in enumerate(products):
        data[f"campaign_products-{number}-product"] = product.pk
        data[f"campaign_products-{number}-sort_order"] = number
    return data


def _products(count: int):
    return ProductFactory.create_batch(count, num_images=0, num_reviews=0)


def _problems(client, campaign) -> str:
    response = client.get(url("change", campaign.pk))
    assert response.status_code == 200
    found = response.context["readiness"]
    return " | ".join([*found.blockers, *found.warnings])


def test_staff_write_a_campaign_with_its_products(writer, topic):
    client, user = writer
    products = _products(2)

    response = client.post(
        url("add") + "?language=el", _form(topic, products=products)
    )

    assert response.status_code == 302, response.context["errors"]
    campaign = NewsletterCampaign.objects.get()
    assert campaign.created_by_id == user.pk
    campaign.set_current_language("el")
    assert campaign.subject == "Θέμα"
    assert [line.product_id for line in campaign.campaign_products.all()] == [
        product.pk for product in products
    ]


def test_a_campaign_takes_no_more_products_than_the_limit(writer, topic):
    client, _user = writer

    response = client.post(
        url("add") + "?language=el",
        _form(topic, products=_products(MAX_PRODUCTS + 1)),
    )

    assert response.status_code == 200
    assert not NewsletterCampaign.objects.exists()


def test_a_full_campaign_can_swap_one_product_in_one_save(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    *kept, replaced, added = _products(MAX_PRODUCTS + 1)
    lines = [
        CampaignProduct.objects.create(campaign=campaign, product=product)
        for product in (*kept, replaced)
    ]
    data = _form(
        topic,
        products=[*kept, replaced, added],
        **{
            "campaign_products-INITIAL_FORMS": str(len(lines)),
            f"campaign_products-{MAX_PRODUCTS - 1}-DELETE": "on",
        },
    )
    for number, line in enumerate(lines):
        data[f"campaign_products-{number}-id"] = line.pk
        data[f"campaign_products-{number}-campaign"] = campaign.pk

    response = client.post(url("change", campaign.pk) + "?language=el", data)

    assert response.status_code == 302, response.context["errors"]
    assert set(
        campaign.campaign_products.values_list("product_id", flat=True)
    ) == {product.pk for product in (*kept, added)}


@pytest.mark.parametrize(
    ("body", "refused"),
    [
        ("<p><img src='https://a.example/a.png'></p>", True),
        ("<p>ok</p>", False),
    ],
)
def test_the_form_holds_the_body_to_the_mail_rules(
    writer, topic, body, refused
):
    client, _user = writer

    client.post(url("add") + "?language=el", _form(topic, body=body))

    assert NewsletterCampaign.objects.exists() is not refused


def test_the_page_names_what_is_missing(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    for email in ("one@example.test", "two@example.test"):
        UserSubscriptionFactory(
            topic=topic, user=None, language="en", email=email
        )

    missing = _problems(client, campaign)

    assert "2 subscribers read English" in missing
    assert "main language" not in missing
    assert "legal details are incomplete" in missing
    assert "no sending domain of its own" in missing
    assert "102 KB" not in missing


def test_a_complete_campaign_of_a_store_with_a_domain_lacks_nothing(
    writer, topic, store
):
    client, _user = writer
    campaign = campaign_of(topic)
    legal_details()
    store.from_email = "news@store.test"
    store.from_email_verified = True
    store.save(update_fields=["from_email", "from_email_verified"])

    assert _problems(client, campaign) == ""


def test_the_page_names_the_products_a_reader_would_not_get(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    sold, gone, fine = ProductFactory.create_batch(
        3, num_images=0, num_reviews=0, active=True, stock=5
    )
    Product.objects.filter(pk=sold.pk).update(stock=0)
    Product.objects.filter(pk=gone.pk).update(active=False)
    for product in (sold, gone, fine):
        CampaignProduct.objects.create(campaign=campaign, product=product)

    warnings = [
        line
        for line in _problems(client, campaign).split(" | ")
        if "sold out" in line or "not for sale" in line
    ]

    assert len(warnings) == 2
    assert "sold out" in warnings[0]
    assert "not for sale" in warnings[1]


def test_the_page_says_the_main_language_has_no_text(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("en",))

    assert "no subject and body in Greek" in _problems(client, campaign)


def test_the_page_says_a_message_gmail_would_cut(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    campaign.set_current_language("el")
    campaign.body = "<p>" + "word " * 22_000 + "</p>"
    campaign.save()

    assert "over 102 KB" in _problems(client, campaign)


def test_the_preview_shows_the_saved_campaign_in_each_language(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))

    greek = client.get(url("preview", campaign.pk), {"language": "el"})
    english = client.get(url("preview", campaign.pk), {"language": "en"})

    assert greek.context["preview"].subject == "Ανοιξιάτικες προσφορές"
    assert greek.context["preview"].error is None
    assert english.context["preview"].html == ""
    assert "no saved subject and body" in english.context["preview"].error


def test_a_test_goes_to_the_signed_in_person_alone(writer, topic):
    client, user = writer
    campaign = campaign_of(topic)

    response = client.post(
        url("test_send", campaign.pk),
        {"language": "en", "to": "stranger@example.test"},
    )

    assert response.status_code == 302
    [message] = mail.outbox
    assert message.to == [user.email]
    assert message.subject == "[Test] Spring offers"
    assert EmailLog.objects.get().is_test


def test_a_test_is_never_sent_by_opening_its_address(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic)

    response = client.get(url("test_send", campaign.pk))

    assert response.status_code == 405
    assert mail.outbox == []


def test_no_store_staff_no_campaign_page(topic):
    campaign = campaign_of(topic)

    response = Client().post(url("test_send", campaign.pk), {"language": "en"})

    assert response.status_code == 302
    assert "login" in response.headers["Location"]
    assert mail.outbox == []


def test_a_subscriber_who_has_not_confirmed_is_not_counted(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    UserSubscriptionFactory(
        topic=topic,
        user=None,
        language="en",
        email="waiting@example.test",
        status="PENDING",
    )

    assert "English" not in _problems(client, campaign)


def test_test_sends_are_held_to_the_hourly_allowance(writer, topic, settings):
    client, _user = writer
    campaign = campaign_of(topic)
    settings.EMAIL_TEST_SENDS_PER_HOUR = 1

    for _attempt in range(2):
        client.post(url("test_send", campaign.pk), {"language": "en"})

    assert len(mail.outbox) == 1


def test_a_store_without_the_newsletter_has_no_campaign_page(writer):
    client, _user = writer
    switch_store_settings(NEWSLETTER_ENABLED=False)

    assert client.get(url("changelist")).status_code == 403


def test_a_message_that_cannot_be_built_leaves_the_page_editable(writer, topic):
    client, _user = writer
    campaign = campaign_of(topic, languages=("el",))
    product = ProductFactory(num_images=0, num_reviews=0, active=True)
    CampaignProduct.objects.create(campaign=campaign, product=product)
    Product.objects.filter(pk=product.pk).update(effective_price=None)

    assert "cannot be built" in _problems(client, campaign)


class TestSend:
    """The Send page and the buttons that follow."""

    @pytest.fixture
    def readers(self, topic):
        return [
            subscriber(topic, "ada@example.test"),
            subscriber(topic, "bob@example.test", language="en"),
        ]

    def _press(self, client, name: str, campaign):
        """The button's own URL, with its dialog confirmed."""
        return client.post(url(name, campaign.pk), {"_form_submitted": "on"})

    def test_the_page_says_who_gets_it_and_send_starts_it(
        self, owner, topic, readers, queued
    ):
        client, user = owner
        campaign = campaign_of(topic, languages=("el",))

        page = client.get(url("send", campaign.pk))
        assert [
            (each.name, each.count) for each in page.context["languages"]
        ] == [("Greek", 2)]
        assert (page.context["total"], page.context["days"]) == (2, 1)
        assert page.context["readiness"].blockers == []
        assert queued == []

        response = client.post(
            url("send", campaign.pk), {"seen": page.context["seen"]}
        )

        assert response.url == url("change", campaign.pk)
        campaign.refresh_from_db()
        assert (campaign.status, campaign.sent_by_id) == ("SENDING", user.pk)
        assert queued == [([campaign.pk, 1], 0)]

    def test_a_second_send_from_another_tab_is_told_so(
        self, owner, topic, readers, queued
    ):
        client, _user = owner
        campaign = campaign_of(topic)
        sent = {"seen": client.get(url("send", campaign.pk)).context["seen"]}
        client.post(url("send", campaign.pk), sent)

        second = client.post(url("send", campaign.pk), sent, follow=True)

        assert second.redirect_chain == [(url("change", campaign.pk), 302)]
        assert [str(each) for each in second.context["messages"]][-1] == (
            "The campaign has moved on since you opened the page."
        )
        assert queued == [([campaign.pk, 1], 0)]

    def test_a_send_of_no_campaign_is_not_found(self, owner):
        client, _user = owner

        response = client.post(url("send", 999), {"seen": "2026-03-14"})

        assert response.status_code == 404

    def test_the_page_calls_nobody_confirmed_who_was_not_asked_to(
        self, owner, topic
    ):
        client, _user = owner
        topic.requires_confirmation = False
        topic.save()
        subscriber(topic, "ada@example.test", confirmed_at=None)

        page = client.get(url("send", campaign_of(topic).pk))

        text = " ".join(page.content.decode().split())
        assert "1 subscriber of Weekly news (NEWSLETTER)." in text
        assert "confirmed" not in text

    def test_an_edit_meanwhile_asks_to_look_again(
        self, owner, topic, readers, queued
    ):
        client, _user = owner
        campaign = campaign_of(topic)
        seen = client.get(url("send", campaign.pk)).context["seen"]
        campaign.save()

        client.post(url("send", campaign.pk), {"seen": seen})

        campaign.refresh_from_db()
        assert campaign.status == "DRAFT"
        assert queued == []

    def test_what_is_missing_leaves_no_button(self, owner, topic, readers):
        client, _user = owner
        campaign = campaign_of(topic, languages=("en",))

        page = client.get(url("send", campaign.pk))

        assert len(page.context["readiness"].blockers) == 1
        assert b'name="seen"' not in page.content

    def test_staff_write_and_do_not_send(self, writer, sender, topic, readers):
        client, _user = writer
        campaign = campaign_of(topic)

        assert client.get(url("send", campaign.pk)).status_code == 403
        assert (
            client.post(
                url("send", campaign.pk),
                {"seen": campaign.updated_at.isoformat()},
            ).status_code
            == 403
        )
        assert client.get(url("change", campaign.pk)).status_code == 200

    def test_a_button_of_no_campaign_is_refused(self, owner, topic):
        client, _user = owner

        for name in ("open_send", "pause_sending", "cancel_sending"):
            assert client.get(url(name, "nonsense")).status_code == 403

    def test_pause_continue_and_cancel(self, owner, topic, readers, sender):
        client, _user = owner
        campaign = started(topic, sender)

        for name, status in (
            ("pause_sending", "PAUSED"),
            ("continue_sending", "SENDING"),
            ("cancel_sending", "CANCELLED"),
        ):
            self._press(client, name, campaign)
            campaign.refresh_from_db()
            assert campaign.status == status

    def test_the_page_says_when_a_waiting_campaign_goes_on(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        campaign = started(topic, sender)
        waits = "This campaign goes on after"

        def page(**fields):
            NewsletterCampaign.objects.filter(pk=campaign.pk).update(**fields)
            return client.get(url("change", campaign.pk))

        assert waits not in page().content.decode()
        tomorrow = daily.goes_on_at(timezone.now())
        waiting = page(next_batch_at=tomorrow)
        assert waiting.context["waits_until"] == tomorrow
        assert (
            f"{waits} {date_format(localtime(tomorrow), 'SHORT_DATETIME_FORMAT')}"
            in waiting.content.decode()
        )
        # One that is paused waits for a person.
        assert waits not in page(status="PAUSED").content.decode()

    def test_a_greek_page_is_greek_throughout(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        draft, sent = campaign_of(topic), started(topic, sender)

        with translation.override("el"):
            send = client.get(url("send", draft.pk))
            page = client.get(url("change", sent.pk))
            titles = [str(each.name) for each in page.context["adminform"]]

        # Though the checks above it built the English mail last.
        assert "του θέματος Εβδομαδιαία νέα" in send.content.decode()
        assert ("Αποστολή" in titles, "Στέλνεται" in titles) == (True, False)

    def test_a_scheduled_one_says_only_when_it_starts(self, owner, topic):
        client, _user = owner
        campaign = campaign_of(topic)
        NewsletterCampaign.objects.update(
            status="SCHEDULED", scheduled_for=timezone.now()
        )

        with translation.override("el"):
            page = client.get(url("change", campaign.pk))
            shown = {
                str(each.name): each.fields
                for each in page.context["adminform"]
            }

        assert shown["Αποστολή"] == ("scheduled_for",)

    def test_a_sent_campaign_is_read_only_and_can_be_duplicated(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        campaign = started(topic, sender)

        assert (
            client.post(
                url("change", campaign.pk) + "?language=el",
                _form(topic, name="Other"),
            ).status_code
            == 403
        )
        assert (
            client.post(url("delete", campaign.pk), {"post": "yes"}).status_code
            == 403
        )
        page = client.get(url("change", campaign.pk))
        assert [
            (str(line.label), line.count) for line in page.context["report"]
        ] == [
            ("Recipients", 2),
            ("Waiting for their turn", 2),
            ("Sent", 0),
            ("Delivered", 0),
            ("Bounced", 0),
            ("Marked as spam", 0),
            ("Unsubscribed", 0),
        ]

        self._press(client, "duplicate_campaign", campaign)

        copy = NewsletterCampaign.objects.exclude(pk=campaign.pk).get()
        assert (copy.status, copy.name) == ("DRAFT", "Spring offers")
        campaign.refresh_from_db()
        assert campaign.name == "Spring offers"

    def test_a_drafts_translation_can_be_deleted_and_no_others(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        draft, sent = campaign_of(topic), started(topic, sender)

        def delete(pk):
            return client.post(
                reverse(
                    "admin:newsletter_newslettercampaign_delete_translation",
                    args=[pk, "en"],
                ),
                {"post": "yes"},
            ).status_code

        assert [delete(draft.pk), delete(sent.pk), delete("nonsense")] == [
            302,
            403,
            404,
        ]
        assert list(draft.translations.values_list("language_code")) == [
            ("el",)
        ]
        assert sent.translations.count() == 2

    def _schedule(self, client, campaign, when: str):
        seen = client.get(url("send", campaign.pk)).context["seen"]
        return client.post(
            url("schedule", campaign.pk), {"seen": seen, "when": when}
        )

    def test_a_campaign_is_scheduled_and_taken_off_again(
        self, owner, topic, readers
    ):
        client, user = owner
        campaign = campaign_of(topic)

        self._schedule(client, campaign, "2099-07-01T10:00")

        campaign.refresh_from_db()
        assert campaign.status == "SCHEDULED"
        # Ten in the morning in Athens, in summer.
        assert campaign.scheduled_for == datetime(2099, 7, 1, 7, tzinfo=UTC)
        assert campaign.sent_by_id == user.pk
        # Read-only, and with no Send, until it is a draft again.
        assert (
            client.post(
                url("change", campaign.pk) + "?language=el",
                _form(topic, name="Other"),
            ).status_code
            == 403
        )
        assert client.get(url("send", campaign.pk)).status_code == 403
        assert (
            client.post(url("delete", campaign.pk), {"post": "yes"}).status_code
            == 403
        )

        self._press(client, "back_to_draft", campaign)

        campaign.refresh_from_db()
        assert (campaign.status, campaign.scheduled_for) == ("DRAFT", None)

    def test_a_time_in_the_past_stays_on_the_page_with_why(
        self, owner, topic, readers
    ):
        client, _user = owner
        campaign = campaign_of(topic)

        page = self._schedule(client, campaign, "2020-07-01T10:00")

        assert page.status_code == 200
        assert page.context["schedule_form"].errors == {
            "when": ["Choose a time at least 5 minutes from now."]
        }
        campaign.refresh_from_db()
        assert campaign.status == "DRAFT"

    def test_a_time_that_is_none_does_not_confirm_an_edit(
        self, owner, topic, readers
    ):
        """The page shown again would carry the edit, unseen, as seen."""
        client, _user = owner
        campaign = campaign_of(topic)
        seen = client.get(url("send", campaign.pk)).context["seen"]
        campaign.name = "Edited by a colleague"
        campaign.save()

        answer = client.post(
            url("schedule", campaign.pk), {"seen": seen, "when": "2099-02-30"}
        )

        assertRedirects(answer, url("change", campaign.pk))
        assert self._told(answer) == [
            (
                "The campaign was changed since you opened the page. Look at "
                "it again before you send it."
            )
        ]

    def test_a_time_that_is_none_stays_on_the_page_of_an_unedited_one(
        self, owner, topic, readers
    ):
        client, _user = owner
        campaign = campaign_of(topic)

        page = self._schedule(client, campaign, "2099-02-30T10:00")

        assert page.status_code == 200
        assert list(page.context["schedule_form"].errors) == ["when"]
        assert (
            datetime.fromisoformat(page.context["seen"]) == campaign.updated_at
        )

    def test_a_time_that_is_none_for_one_being_sent_says_it_moved_on(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        campaign = started(topic, sender)

        answer = client.post(
            url("schedule", campaign.pk),
            {"seen": campaign.updated_at.isoformat(), "when": "2099-02-30"},
        )

        assertRedirects(answer, url("change", campaign.pk))
        assert self._told(answer) == [
            "The campaign has moved on since you opened the page."
        ]

    @staticmethod
    def _told(answer) -> list[str]:
        return [str(each) for each in get_messages(answer.wsgi_request)]

    def test_the_page_reads_the_subscribers_of_a_topic_once(
        self, owner, topic, readers
    ):
        client, _user = owner
        other = SubscriptionTopicFactory(category=topic.category)
        subscriber(other, "eve@example.test")
        for on in (topic, topic, other, other):
            self._schedule(client, campaign_of(on), "2099-07-01T10:00")
        campaign = campaign_of(topic)

        with CaptureQueriesContext(connection) as queries:
            page = client.get(url("send", campaign.pk))

        assert [each.days for each in page.context["ahead"]] == [1, 1, 1, 1]
        table = UserSubscription._meta.db_table
        assert sum(f'FROM "{table}"' in each["sql"] for each in queries) == 2

    def test_staff_do_not_schedule(self, writer, sender, topic, readers):
        client, _user = writer
        campaign = campaign_of(topic)

        assert (
            client.post(
                url("schedule", campaign.pk),
                {
                    "seen": campaign.updated_at.isoformat(),
                    "when": "2099-07-01T10:00",
                },
            ).status_code
            == 403
        )

    def test_the_page_names_the_campaigns_in_the_way(
        self, owner, topic, readers, sender
    ):
        client, _user = owner
        started(topic, sender)
        planned = campaign_of(topic, name="Summer")
        self._schedule(client, planned, "2099-07-01T10:00")

        page = client.get(url("send", campaign_of(topic, name="Third").pk))

        assert [
            (other.name, other.starts is None, other.days)
            for other in page.context["ahead"]
        ] == [("Spring offers", True, 1), ("Summer", False, 1)]
        # It can be scheduled, not sent.
        text = page.content.decode()
        assert text.count('name="seen"') == 1
        assert url("schedule", page.context["campaign"].pk) in text

    def test_a_campaign_that_did_not_start_says_so_until_it_is_edited(
        self, owner, topic, readers
    ):
        client, _user = owner
        campaign = campaign_of(
            topic,
            scheduled_for=datetime(2026, 3, 14, 8, tzinfo=UTC),
            not_started_reason="ANOTHER_SENDING",
        )

        page = client.get(url("change", campaign.pk))
        text = " ".join(page.content.decode().split())
        assert "It was to be sent on March 14, 2026, 10 a.m. and nobody" in text
        assert "Another campaign was still being sent" in text

        client.post(url("change", campaign.pk) + "?language=el", _form(topic))

        campaign.refresh_from_db()
        assert (campaign.not_started_reason, campaign.scheduled_for) == (
            "",
            None,
        )


class TestWhoGetsIt:
    """The conditions on the campaign's page (``newsletter.forms``)."""

    @pytest.fixture
    def topics_buyer(self, topic, sender):
        for name in ("ada", "bob"):
            subscriber(topic, f"{name}@example.test")
        return order("ada@example.test")

    def _save(self, client, campaign, **fields):
        return client.post(
            url("change", campaign.pk) + "?language=en",
            _form(campaign.topic, **fields),
        )

    def test_what_is_picked_is_saved_shown_and_can_be_taken_off(
        self, writer, topic
    ):
        parent = ProductCategoryFactory.create(parent=None)
        child = ProductCategoryFactory.create(parent=parent)
        client, _user = writer
        campaign = campaign_of(topic)
        picked = {
            "part_language": "el",
            "part_bought": "yes",
            "part_last_from": "2026-01-01",
            "part_last_before": "2026-06-01",
            "part_category": str(child.pk),
        }

        assert self._save(client, campaign, **picked).status_code == 302

        campaign.refresh_from_db()
        assert campaign.part == {
            "language": "el",
            "bought": True,
            "last_from": "2026-01-01",
            "last_before": "2026-06-01",
            "category": child.pk,
        }
        form = client.get(url("change", campaign.pk)).context["adminform"].form
        assert {name: str(form[name].value()) for name in picked} == picked
        assert dict(form.fields["part_category"].choices)[child.pk] == (
            f"{parent.name} › {child.name}"
        )

        assert self._save(client, campaign).status_code == 302
        campaign.refresh_from_db()
        assert campaign.part == {}

    @pytest.mark.parametrize(
        ("picked", "field"),
        [
            (
                {"part_bought": "no", "part_last_from": "2026-01-01"},
                "part_bought",
            ),
            (
                {
                    "part_last_from": "2026-06-01",
                    "part_last_before": "2026-06-01",
                },
                "part_last_before",
            ),
            ({"part_category": "999999"}, "part_category"),
            ({"part_language": "xx"}, "part_language"),
        ],
    )
    def test_what_nobody_can_meet_is_refused_at_its_field(
        self, writer, topic, picked, field
    ):
        client, _user = writer
        campaign = campaign_of(topic)

        page = self._save(client, campaign, **picked)

        assert list(page.context["adminform"].form.errors) == [field]
        campaign.refresh_from_db()
        assert campaign.part == {}

    def test_both_pages_count_by_condition(self, owner, topic, topics_buyer):
        client, _user = owner
        campaign = campaign_of(topic, part={"bought": True, "language": "el"})

        page = client.get(url("change", campaign.pk)).content.decode()
        send = client.get(url("send", campaign.pk))

        for html in (page, send.content.decode()):
            for line in (
                "Of the 2 subscribers of the topic, by condition:",
                "<li>Has bought from the store: 1</li>",
                "<li>Reads Greek: 2</li>",
                "<li>All of them together: 1</li>",
            ):
                assert line in html
        assert send.context["total"] == 1

    def test_a_deleted_category_survives_a_save_until_it_is_taken_off(
        self, owner, topic, topics_buyer
    ):
        client, _user = owner
        gone = ProductCategoryFactory.create(parent=None)
        campaign = campaign_of(topic, part={"category": gone.pk})
        gone.delete()

        page = client.get(url("change", campaign.pk))
        form = page.context["adminform"].form
        assert dict(form.fields["part_category"].choices)[
            campaign.part["category"]
        ] == ("A category that was deleted")
        assert "from a category that was deleted." in page.content.decode()
        assert b"Send to" not in client.get(url("send", campaign.pk)).content

        kept = {"part_category": str(campaign.part["category"])}
        self._save(client, campaign, **kept)
        campaign.refresh_from_db()
        assert str(campaign.part["category"]) == kept["part_category"]
        self._save(client, campaign)
        campaign.refresh_from_db()
        assert campaign.part == {}

    def test_a_campaign_that_left_says_whom_it_was_for(
        self, owner, topic, topics_buyer, sender
    ):
        client, _user = owner
        everybody = started(topic, sender)
        NewsletterCampaign.objects.update(status="SENT")
        buyers = started(topic, sender, part={"bought": True})

        assert "All subscribers of the topic" in (
            client.get(url("change", everybody.pk)).content.decode()
        )
        page = client.get(url("change", buyers.pk)).content.decode()
        assert "Has bought from the store" in page
        assert "part_bought" not in page
