"""Two stores send a campaign at once: neither touches the other's list,
limit or lock, and each mail says which store it is of."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from django_tenants.utils import tenant_context

from emails import optout
from emails.models import EmailLog
from newsletter import daily, delivery
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
    PauseReason,
)
from newsletter.readiness import Readiness
from newsletter.tasks import queue_due_campaigns
from user.models.subscription import SubscriptionTopic, UserSubscription


@pytest.fixture(autouse=True)
def _cleanup(mt_tenant, mt_tenant_b):
    yield
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            NewsletterCampaign.objects.all().delete()
            EmailLog.objects.all().delete()
            SubscriptionTopic.objects.filter(slug="mt-letters").delete()


def _sending(tenant, address: str) -> NewsletterCampaign:
    """A campaign of *tenant* that is being sent to one subscriber."""
    with tenant_context(tenant):
        topic = SubscriptionTopic.objects.create(
            slug="mt-letters",
            name="Letters",
            category=SubscriptionTopic.TopicCategory.NEWSLETTER,
        )
        subscription = UserSubscription.objects.create(
            topic=topic, email=address, language="el"
        )
        campaign = NewsletterCampaign(
            topic=topic,
            name="Letter",
            status="SENDING",
            step=1,
            next_batch_at=timezone.now(),
        )
        campaign.set_current_language("el")
        campaign.subject = "Νέα"
        campaign.body = "<p>Νέα</p>"
        campaign.save()
        CampaignRecipient.objects.create(
            campaign=campaign,
            subscription=subscription,
            address_hash=optout.address_hash(address),
            language="el",
        )
        return campaign


@pytest.mark.django_db
def test_two_stores_send_at_once(mt_tenant, mt_tenant_b, monkeypatch):
    monkeypatch.setattr("newsletter.sending.obstacle", lambda campaign: None)
    first = _sending(mt_tenant, "ada@example.test")
    second = _sending(mt_tenant_b, "bob@example.test")
    posted: list[tuple[str, str, list[str]]] = []

    def post(email_type, messages, *, key) -> bool:
        posted.append(
            (
                connection.schema_name,
                key,
                [recipient.address for recipient, _ in messages.values()],
            )
        )
        if connection.schema_name == mt_tenant.schema_name:
            # The other store's run, while this store's request is out.
            with tenant_context(mt_tenant_b):
                assert delivery.run(second.pk, 1) == "batch sent"
        return True

    monkeypatch.setattr("newsletter.delivery.send_batch", post)
    monkeypatch.setattr(
        "newsletter.tasks.send_campaign_batch.apply_async",
        lambda **options: None,
    )

    with tenant_context(mt_tenant):
        assert delivery.run(first.pk, 1) == "batch sent"

    assert posted == [
        (
            mt_tenant.schema_name,
            f"newsletter/{first.uuid}/1",
            ["ada@example.test"],
        ),
        (
            mt_tenant_b.schema_name,
            f"newsletter/{second.uuid}/1",
            ["bob@example.test"],
        ),
    ]
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            assert CampaignRecipient.objects.get().status == "SENT"
            # The other store's mail does not count here.
            assert daily.room(timezone.now()) == 49


@pytest.mark.django_db
def test_the_sweep_starts_each_stores_own_campaign(
    mt_tenant, mt_tenant_b, monkeypatch
):
    """Through the tasks themselves: each start runs with its store bound, and
    one that cannot start tells its own store."""
    told: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "newsletter.tasks.send_campaign_batch.apply_async",
        lambda **options: None,
    )
    monkeypatch.setattr(
        "emails.send.send_email",
        lambda key, campaign: told.append((connection.schema_name, key)) or [],
    )
    # The second store may not send: it has no domain of its own.
    monkeypatch.setattr(
        "newsletter.sending.obstacle",
        lambda campaign: (
            None
            if connection.schema_name == mt_tenant.schema_name
            else PauseReason.SWITCHED_OFF
        ),
    )
    monkeypatch.setattr(
        "newsletter.sending.readiness", lambda campaign: Readiness([], [])
    )
    for tenant in (mt_tenant, mt_tenant_b):
        campaign = _sending(tenant, "ada@example.test")
        with tenant_context(tenant):
            CampaignRecipient.objects.all().delete()
            NewsletterCampaign.objects.filter(pk=campaign.pk).update(
                status="SCHEDULED",
                step=0,
                next_batch_at=None,
                scheduled_for=timezone.now(),
            )

    for tenant in (mt_tenant, mt_tenant_b):
        with (
            tenant_context(tenant),
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            queue_due_campaigns.delay()

    states = []
    for tenant in (mt_tenant, mt_tenant_b):
        with tenant_context(tenant):
            campaign = NewsletterCampaign.objects.get()
            states.append(
                (
                    campaign.status,
                    campaign.not_started_reason,
                    campaign.recipients.count(),
                )
            )
    assert states == [("SENDING", "", 1), ("DRAFT", "SWITCHED_OFF", 0)]
    assert told == [(mt_tenant_b.schema_name, "team.campaign_not_started")]
