"""The campaign's email: its text, products, links and unsubscribe."""

from __future__ import annotations

from html import unescape
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from django.urls import reverse
from extra_settings.models import Setting
from rest_framework.test import APIClient

from emails.recipients import Recipient, TopicSubscription
from emails.render import render
from emails.send import Status, send_email
from emails.types import RenderEnv
from newsletter.emails import CAMPAIGN
from newsletter.mail import CampaignTextMissing
from newsletter.models import NewsletterCampaign
from tenant.auth_backends import TenantRolePermissionBackend
from tenant.enum import TenantMembershipRole
from tenant.models import TenantDomain
from tests.integration.newsletter.conftest import campaign_of, shown_product
from tests.utils.golden import assert_golden, snapshot
from tests.utils.staff import store_staff
from tests.utils.store_settings import switch_store_settings
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models.subscription import UserSubscription

pytestmark = pytest.mark.django_db

GOLDEN = Path(__file__).parent / "golden"
READER = "reader@example.test"


def _subscription(campaign):
    return UserSubscriptionFactory(
        user=None, email=READER, topic=campaign.topic
    )


def _recipient(subscription, language="en"):
    return Recipient(
        READER,
        language,
        subscription=TopicSubscription(
            subscription.uuid, subscription.topic_id
        ),
    )


def _render(campaign, language="en"):
    return render(
        CAMPAIGN,
        campaign,
        RenderEnv(language=language, recipient=Recipient(READER, language)),
    )


def _links(body):
    return [unescape(part.split('"')[0]) for part in body.split('href="')[1:]]


@pytest.mark.parametrize("language", ["el", "en"])
def test_golden_campaign(language, topic):
    for key, value in {
        "INVOICE_SELLER_NAME": "Acme Gadgets ΙΚΕ",
        "INVOICE_SELLER_ADDRESS_LINE_1": "Ermou 1",
        "INVOICE_SELLER_CITY": "Athens",
        "INVOICE_SELLER_POSTAL_CODE": "10563",
    }.items():
        Setting.objects.update_or_create(
            name=key, defaults={"value_type": "string", "value_string": value}
        )
    campaign = campaign_of(
        topic, pk=41, button_url="https://shop.example/offers"
    )
    shown_product(campaign, 700_001, reduced_from="30.00")
    shown_product(campaign, 700_002)
    shown_product(campaign, 700_003, active=False)
    subscription = _subscription(campaign)
    subscription.uuid = "00000000-0000-4000-8000-0000000000b1"
    UserSubscription.objects.filter(pk=subscription.pk).update(
        uuid=subscription.uuid
    )

    # The signed token carries the clock: fixed, the files stay equal.
    with patch(
        "django.core.signing.TimestampSigner.timestamp", return_value="1AbCdE"
    ):
        [delivery] = send_email(
            CAMPAIGN.key,
            campaign,
            recipient=_recipient(subscription, language),
        )

    assert delivery.status is Status.SENT
    [message] = mail.outbox
    assert_golden(GOLDEN, "newsletter_campaign", language, snapshot(message))


def test_building_a_mail_leaves_the_campaign_in_the_readers_language(topic):
    campaign = campaign_of(topic)
    for each in (campaign, campaign.topic):
        each.set_current_language("el")

    assert "Weekly news" in _render(campaign, "en").html

    assert campaign.get_current_language() == "el"
    assert campaign.topic.get_current_language() == "el"


def test_every_link_to_the_store_names_the_campaign_and_no_other_does(topic):
    campaign = campaign_of(
        topic, button_url="https://shop.example/offers?utm_source=x&page=2"
    )
    product = shown_product(campaign, 700_001)

    links = _links(_render(campaign).html)

    tag = {
        "utm_source": ["newsletter"],
        "utm_medium": ["email"],
        "utm_campaign": [f"{campaign.pk}-spring-offers"],
    }
    by_path = {urlsplit(link).path: urlsplit(link) for link in links}
    assert parse_qs(by_path["/blog/12/news"].query) == tag
    assert by_path["/blog/12/news"].netloc == "shop.example"
    assert parse_qs(by_path["/offers"].query) == {"page": ["2"], **tag}
    assert parse_qs(by_path[f"/en{product.storefront_path}"].query) == tag
    assert "https://elsewhere.example/a?b=1" in links
    [unsubscribe] = [link for link in links if "/email/unsubscribe/" in link]
    assert not urlsplit(unsubscribe).query


def test_the_text_part_keeps_each_links_address(topic):
    campaign = campaign_of(topic)

    text = _render(campaign).text

    assert "Elsewhere (https://elsewhere.example/a?b=1)" in text


def test_an_image_of_the_body_is_absolute_and_not_tagged(topic):
    campaign = campaign_of(topic)
    campaign.set_current_language("en")
    campaign.body = '<p><img src="/media/a.png" alt="A"></p>'
    campaign.save()

    html = _render(campaign).html

    assert 'src="https://shop.example/media/a.png"' in html


def test_only_a_reduction_that_may_be_announced_shows_an_old_price(topic):
    campaign = campaign_of(topic)
    shown_product(campaign, 700_001)

    assert "line-through" not in _render(campaign).html


def test_a_campaign_is_never_written_in_another_languages_text(topic):
    campaign = campaign_of(topic, languages=("el",))

    with pytest.raises(CampaignTextMissing):
        _render(campaign, "en")


def test_the_one_click_link_of_the_sent_mail_ends_the_subscription(topic):
    campaign = campaign_of(topic)
    subscription = _subscription(campaign)

    send_email(CAMPAIGN.key, campaign, recipient=_recipient(subscription))

    [message] = mail.outbox
    url = message.extra_headers["List-Unsubscribe"].rsplit("<", 1)[1][:-1]
    token = url.rsplit("/", 1)[1]
    response = APIClient().post(
        reverse("email-unsubscribe", kwargs={"token": token})
    )
    assert response.status_code == 200
    subscription.refresh_from_db()
    assert (
        subscription.status == UserSubscription.SubscriptionStatus.UNSUBSCRIBED
    )


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            '<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>',
            "campaign_embed",
        ),
        ('<p><img src="https://a.example/a.png"></p>', "campaign_image_alt"),
        (
            '<p><img src="https://a.example/a.png" alt=" "></p>',
            "campaign_image_alt",
        ),
    ],
)
def test_a_body_a_mail_program_cannot_show_is_refused_on_save(
    topic, body, code
):
    campaign = campaign_of(topic)
    campaign.set_current_language("en")
    campaign.body = body

    with pytest.raises(ValidationError) as refused:
        campaign.save()

    [error] = refused.value.error_dict["body"]
    assert error.code == code


@pytest.mark.parametrize(
    ("role", "sends"),
    [
        (TenantMembershipRole.STAFF, False),
        (TenantMembershipRole.ADMIN, True),
        (TenantMembershipRole.OWNER, True),
    ],
)
def test_staff_write_drafts_and_admins_may_send(store, role, sends):
    user = store_staff(store, role=role)
    permissions = TenantRolePermissionBackend().get_all_permissions(user)

    assert {
        "newsletter.add_newslettercampaign",
        "newsletter.change_newslettercampaign",
    } <= permissions
    assert ("newsletter.send_campaign" in permissions) is sends


def test_the_sample_is_a_whole_mail_in_every_language():
    for language in ("el", "en"):
        env = RenderEnv(
            language=language, recipient=Recipient(READER, language)
        )
        rendered = render(CAMPAIGN, CAMPAIGN.sample(env), env)

        assert rendered.subject
        assert "/email/unsubscribe/" in rendered.html
    assert not NewsletterCampaign.objects.exists()


def test_a_campaign_is_never_sent_for_another_topics_subscription(topic):
    campaign = campaign_of(topic)
    other = UserSubscriptionFactory(
        user=None, email=READER, topic=SubscriptionTopicFactory()
    )

    with pytest.raises(ValueError, match="is for topic"):
        send_email(CAMPAIGN.key, campaign, recipient=_recipient(other))

    assert mail.outbox == []


@pytest.mark.parametrize("body", ["<p></p>", "<p>&nbsp;</p>", "  "])
def test_an_emptied_body_is_no_text(topic, body):
    campaign = campaign_of(topic, languages=("en",))
    campaign.set_current_language("en")
    campaign.body = body
    campaign.save()

    with pytest.raises(CampaignTextMissing):
        _render(campaign)


def test_the_text_part_leaves_out_what_the_html_hides(topic):
    campaign = campaign_of(topic, languages=("en",))
    campaign.set_current_language("en")
    campaign.body = (
        '<p>Shown</p><p hidden>Hidden <a href="/x">link</a></p>'
        "<details><summary>Question</summary>Answer</details>"
        "<section>One</section><section>Two</section>"
    )
    campaign.save()

    text = _render(campaign).text

    assert "Hidden" not in text
    assert "Shown\n\nQuestion\n\nAnswer\n\nOne\n\nTwo" in text


def test_a_store_without_the_newsletter_sends_no_campaign(topic):
    campaign = campaign_of(topic)
    subscription = _subscription(campaign)
    switch_store_settings(NEWSLETTER_ENABLED=False)

    [delivery] = send_email(
        CAMPAIGN.key, campaign, recipient=_recipient(subscription)
    )

    assert delivery.status is Status.SKIPPED_FEATURE_OFF
    assert mail.outbox == []


def test_a_link_to_another_domain_of_the_store_is_tagged(store, topic):
    TenantDomain.objects.create(domain="shop.example", tenant=store)
    TenantDomain.objects.create(
        domain="www.acme.example", tenant=store, is_primary=False
    )
    campaign = campaign_of(topic, button_url="https://www.acme.example/sale")

    links = _links(_render(campaign).html)

    [button] = [
        link for link in links if urlsplit(link).netloc == "www.acme.example"
    ]
    assert parse_qs(urlsplit(button).query)["utm_source"] == ["newsletter"]


def test_a_prior_price_that_announces_nothing_shows_no_old_price(topic):
    campaign = campaign_of(topic)
    shown_product(campaign, 700_001, reduced_from="10.00")

    assert "line-through" not in _render(campaign).html


def test_a_topic_with_a_campaign_cannot_be_deleted(topic):
    campaign_of(topic)

    with pytest.raises(ProtectedError):
        topic.delete()
