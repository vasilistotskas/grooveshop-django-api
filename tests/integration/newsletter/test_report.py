"""What a campaign brought: its people, and the orders of its links."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from emails import optout
from emails.events import process
from emails.models import EmailLog, EmailOptOut, EmailSuppression
from newsletter import report
from newsletter.mail import utm_campaign
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.tasks import purge_expired_campaign_recipients
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.attribution import OrderAttributionFactory
from order.factories.order import OrderFactory
from order.models.vat_line import OrderVatLine
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.conftest import (
    campaign_of,
    started,
    subscriber,
)
from tests.integration.newsletter.provider import ADA, BOB, run
from tests.integration.texts.conftest import staff_client
from tests.utils.store_settings import set_store_setting_int
from user.services.subscription import (
    unsubscribe_by_mail,
    unsubscribe_from_all_marketing,
)

pytestmark = pytest.mark.django_db

Source = EmailOptOut.Source


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


def _seeded(topic) -> NewsletterCampaign:
    """A campaign that ended in every way at once."""
    campaign = campaign_of(
        topic, status="SENT", started_at=timezone.now(), counts_results=True
    )
    now = timezone.now()
    rows = [
        ("SENT", "", True, False),
        ("SENT", "", True, True),
        ("SENT", "", False, False),
        ("BOUNCED", "", False, False),
        ("COMPLAINED", "", True, False),
        ("SKIPPED", "OPTED_OUT", False, False),
        ("SKIPPED", "NOT_SUBSCRIBED", False, False),
        ("SKIPPED", "NOT_SUBSCRIBED", False, False),
        ("FAILED", "", False, False),
        ("UNKNOWN", "", False, False),
        # Its request was never answered, and the provider says it arrived.
        ("UNKNOWN", "", True, False),
        ("PENDING", "", False, False),
    ]
    CampaignRecipient.objects.bulk_create(
        CampaignRecipient(
            campaign=campaign,
            address_hash=str(number),
            language="el",
            status=status,
            skip_reason=reason,
            delivered_at=now if delivered else None,
            unsubscribed_at=now if left else None,
        )
        for number, (status, reason, delivered, left) in enumerate(rows)
    )
    return campaign


EXPECTED = report.Report(
    recipients=12,
    waiting=1,
    sent=6,
    delivered=4,
    failed=1,
    unknown=1,
    bounced=1,
    complained=1,
    unsubscribed=1,
    skipped=3,
    skipped_by=[
        ("No longer a subscriber", 2),
        ("Opted out of marketing emails", 1),
    ],
)


def test_every_recipient_is_counted_once(topic):
    assert report.report(_seeded(topic)) == EXPECTED


def test_the_numbers_outlive_the_recipients(topic):
    set_store_setting_int("EMAIL_LOG_RETENTION_DAYS", 30)
    campaign = _seeded(topic)
    campaign.finished_at = timezone.now() - timedelta(days=31)
    campaign.save()

    assert purge_expired_campaign_recipients() == {"deleted": 12}

    campaign.refresh_from_db()
    assert report.report(campaign) == EXPECTED


@pytest.mark.parametrize("purged", [False, True])
def test_one_started_before_we_recorded_them_shows_no_zero(
    store, topic, purged
):
    set_store_setting_int("EMAIL_LOG_RETENTION_DAYS", 30)
    campaign = campaign_of(
        topic,
        status="SENT",
        started_at=timezone.now(),
        finished_at=timezone.now() - timedelta(days=31),
    )
    CampaignRecipient.objects.create(
        campaign=campaign, address_hash="1", language="el", status="SENT"
    )
    if purged:
        purge_expired_campaign_recipients()
        campaign.refresh_from_db()
        assert campaign.totals
    client, _user = staff_client(store, TenantMembershipRole.OWNER)

    page = client.get(
        reverse(
            "admin:newsletter_newslettercampaign_change", args=[campaign.pk]
        )
    )
    assert {
        str(line.label): (line.count, str(line.note))
        for line in page.context["report"]
        if line.label in ("Sent", "Delivered", "Unsubscribed")
    } == {
        "Sent": (1, "The email provider took them."),
        "Delivered": (None, "Not counted yet when this campaign was sent."),
        "Unsubscribed": (None, "Not counted yet when this campaign was sent."),
    }
    assert "None" not in _cells(page)
    assert _cells(page).count("-") == 2

    listed = client.get(
        reverse("admin:newsletter_newslettercampaign_changelist")
    )
    [row] = listed.context["cl"].result_list
    shown = listed.context["cl"].model_admin
    assert (shown.sent_display(row), shown.delivered_display(row)) == (1, "-")


def _cells(page) -> list[str]:
    """The numbers of the campaign's page."""
    return re.findall(
        r'<td class="text-right[^>]*>([^<]*)</td>', page.content.decode()
    )


def test_a_campaign_nobody_sent_has_no_report(topic):
    assert report.report(campaign_of(topic)) is None


@pytest.mark.parametrize("people", [1, 1000])
def test_the_number_of_queries_does_not_grow(topic, people):
    campaign = campaign_of(topic, status="SENT")
    CampaignRecipient.objects.bulk_create(
        CampaignRecipient(
            campaign=campaign,
            address_hash=str(number),
            language="el",
            status="SENT",
        )
        for number in range(people)
    )

    with CaptureQueriesContext(connection) as queries:
        found = report.report(campaign)
        report.orders(campaign)

    assert found is not None
    assert found.sent == people
    assert len(queries) == 2


class TestWhatTheMailTells:
    @pytest.fixture
    def sent(self, topic, sender, resend):
        subscriber(topic, ADA)
        subscriber(topic, BOB)
        campaign = started(topic, sender)
        run(campaign)
        return campaign

    @staticmethod
    def _claims(resend, address: str) -> optout.TokenClaims:
        """What the one-click link of the mail to *address* carries."""
        [message] = [
            each
            for _key, messages in resend.requests
            for each in messages
            if each["to"] == [address]
        ]
        link = message["headers"]["List-Unsubscribe"].strip("<>")
        return optout.read_token(link.rsplit("/", 1)[-1])

    def _counts(self, campaign) -> tuple[int, int | None, int | None]:
        found = report.report(campaign)
        assert found is not None
        return found.sent, found.delivered, found.unsubscribed

    def test_the_providers_word_that_it_arrived(self, sent):
        log = EmailLog.objects.get(uuid=sent.recipients.first().uuid)
        process(
            "evt-1",
            {
                "type": "email.delivered",
                "created_at": "2026-03-14T10:00:00.000Z",
                "data": {
                    "email_id": log.provider_message_id,
                    "tags": {"schema": "acme", "log": str(log.uuid)},
                },
            },
            team=EmailSuppression.Team.OWN,
        )

        assert self._counts(sent) == (2, 1, 0)

    @pytest.mark.parametrize(
        "leave", [unsubscribe_by_mail, unsubscribe_from_all_marketing]
    )
    def test_who_left_through_it_is_counted_once(self, sent, resend, leave):
        claims = self._claims(resend, ADA)

        leave(claims, source=Source.ONE_CLICK)
        leave(claims, source=Source.ONE_CLICK)

        assert self._counts(sent) == (2, 0, 1)

    def test_who_left_another_way_is_not(self, sent, topic):
        topic.subscribers.get(email=ADA).unsubscribe()

        assert self._counts(sent) == (2, 0, 0)

    def test_a_link_sent_before_it_named_its_mail_still_works(
        self, sent, topic
    ):
        row = topic.subscribers.get(email=ADA)
        token = optout.make_token(
            ADA,
            "newsletter.campaign",
            subscription=optout.TopicSubscription(row.uuid, topic.pk),
        )

        unsubscribe_by_mail(optout.read_token(token), source=Source.LINK)

        row.refresh_from_db()
        assert row.status == "UNSUBSCRIBED"
        assert self._counts(sent) == (2, 0, 0)


def _order(tag: str, net: str = "100.00", source: str = "newsletter", **fields):
    order = OrderFactory(
        **{
            "status": OrderStatus.PROCESSING,
            "payment_status": PaymentStatus.COMPLETED,
            **fields,
        }
    )
    OrderAttributionFactory(
        order=order,
        source_type="campaign",
        source=source,
        medium="email",
        campaign=tag,
    )
    OrderVatLine.objects.filter(order=order).delete()
    for kind, amount in (("goods", net), ("shipping", "3.00")):
        OrderVatLine.objects.create(
            order=order,
            kind=kind,
            vat_rate=Decimal("24.0"),
            net=Decimal(amount),
            vat=Decimal(amount) * Decimal("0.24"),
        )
    return order


class TestOrders:
    def test_the_purchases_of_its_links_and_no_others(self, topic):
        campaign = campaign_of(topic)
        tag = utm_campaign(campaign)
        _order(tag)
        _order(tag, "50.00")
        # Another campaign, whose id only starts the same.
        _order(f"{campaign.pk}1-other")
        _order(tag, source="instagram")

        assert report.orders(campaign) == report.CampaignOrders(
            count=2, value=Decimal("186.00")
        )

    @pytest.mark.parametrize(
        "undone",
        [
            {"status": OrderStatus.CANCELED},
            {"status": OrderStatus.RETURNED},
            {"payment_status": PaymentStatus.REFUNDED},
            {"payment_status": PaymentStatus.PENDING},
        ],
    )
    def test_one_unpaid_or_undone_does_not_count(self, topic, undone):
        campaign = campaign_of(topic)
        _order(utm_campaign(campaign), **undone)

        assert report.orders(campaign) == report.CampaignOrders(
            count=0, value=Decimal(0)
        )

    def test_the_pages_show_them(self, store, topic):
        client, _user = staff_client(store, TenantMembershipRole.OWNER)
        campaign = _seeded(topic)
        order = _order(utm_campaign(campaign))
        _order("99999-other")

        page = client.get(
            reverse(
                "admin:newsletter_newslettercampaign_change",
                args=[campaign.pk],
            )
        )
        assert page.context["orders"].count == 1
        listed = client.get(page.context["orders_url"])
        assert [row.pk for row in listed.context["cl"].result_list] == [
            order.pk
        ]

        campaigns = client.get(
            reverse("admin:newsletter_newslettercampaign_changelist")
        )
        [row] = campaigns.context["cl"].result_list
        assert (
            row.result_sent,
            row.result_delivered,
            row.result_orders,
        ) == (6, 4, 1)

        about = client.get(
            reverse("admin:user_subscriptiontopic_change", args=[topic.pk])
        )
        assert "Spring offers</a>" in about.content.decode()
