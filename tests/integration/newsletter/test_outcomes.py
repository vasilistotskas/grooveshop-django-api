"""What the provider reports after it took a campaign's mail, and how long
the list of who got it is kept."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone, translation

from emails import optout
from emails.events import EmailLogNotFound, process
from emails.models import EmailLog, EmailSuppression
from emails.status import Status
from newsletter import audience, batches, sending
from newsletter.emails import CAMPAIGN
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.tasks import purge_expired_campaign_recipients
from tests.integration.newsletter.conftest import started, subscriber
from tests.utils.store_settings import set_store_setting_int
from user.factories import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db

ADA = "ada@example.test"


def _sent(campaign) -> list[CampaignRecipient]:
    campaign.recipients.update(status="SENT", attempted_at=timezone.now())
    return list(campaign.recipients.order_by("pk"))


def _reported(recipient, kind: str, number: int = 0, **data) -> None:
    """The provider's event about the recipient's mail."""
    log, _created = EmailLog.objects.get_or_create(
        uuid=recipient.uuid,
        defaults={
            "type_key": "newsletter.campaign",
            "status": Status.SENT,
            "recipient_hash": recipient.address_hash,
            "provider_message_id": str(recipient.uuid),
        },
    )
    process(
        f"evt-{recipient.pk}-{kind}-{number}",
        {
            "type": kind,
            "created_at": "2026-12-24T10:00:00.000Z",
            "data": {
                "email_id": log.provider_message_id or str(log.uuid),
                "tags": {"schema": "acme", "log": str(log.uuid)},
                **data,
            },
        },
        team=EmailSuppression.Team.OWN,
    )


def _bounce(recipient, kind="Permanent") -> None:
    _reported(recipient, "email.bounced", bounce={"type": kind})


def _complain(recipient) -> None:
    _reported(recipient, "email.complained")


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        (
            "email.suppressed",
            {"suppressed": {"type": "OnAccountSuppressionList"}},
        ),
        ("email.failed", {"failed": {"reason": "reached_daily_quota"}}),
    ],
)
def test_a_report_that_is_no_bounce_ends_no_subscription(
    topic, sender, kind, data
):
    """Nobody complained and nothing bounced."""
    subscription = subscriber(topic, ADA)
    campaign = started(topic, sender)
    [recipient] = _sent(campaign)

    _reported(recipient, kind, **data)

    recipient.refresh_from_db()
    subscription.refresh_from_db()
    assert (recipient.status, subscription.status) == ("SENT", "ACTIVE")


def test_a_permanent_bounce_marks_every_row_of_the_mailbox(topic, sender):
    guest = subscriber(topic, ADA)
    own = subscriber(topic, "", user=UserAccountFactory(email=ADA))
    other = subscriber(topic, "bob@example.test")
    campaign = started(topic, sender)
    [first, _second] = _sent(campaign)

    _bounce(first)

    for row in (guest, own, other, first):
        row.refresh_from_db()
    assert [guest.status, own.status, other.status] == [
        "BOUNCED",
        "BOUNCED",
        "ACTIVE",
    ]
    assert first.status == "BOUNCED"


def test_a_passing_bounce_changes_nothing(topic, sender):
    row = subscriber(topic, ADA)
    campaign = started(topic, sender)
    [recipient] = _sent(campaign)

    _bounce(recipient, kind="Transient")

    row.refresh_from_db()
    recipient.refresh_from_db()
    assert (row.status, recipient.status) == ("ACTIVE", "SENT")


def test_a_complaint_ends_the_topic(topic, sender):
    row = subscriber(topic, ADA)
    campaign = started(topic, sender)
    [recipient] = _sent(campaign)

    _complain(recipient)

    row.refresh_from_db()
    recipient.refresh_from_db()
    assert (row.status, recipient.status) == ("UNSUBSCRIBED", "COMPLAINED")


def _lost_answer(campaign) -> CampaignRecipient:
    """The one recipient of *campaign*, in a request nobody answered: its
    log row is still queued and has no provider's id."""
    batch = batches.next_batch(campaign, 10)
    assert batch is not None
    batch.consult()
    batch.attempt(timezone.now())
    [recipient] = batch.rows
    EmailLog.objects.create(
        uuid=recipient.uuid,
        type_key="newsletter.campaign",
        status=Status.QUEUED,
        recipient_hash=recipient.address_hash,
    )
    return recipient


def _uncertain(campaign) -> None:
    pass


def _cancelled(campaign) -> None:
    sending.cancel(campaign.pk)
    assert sending.finish(campaign.pk)


def _expired(campaign) -> None:
    open_batch = batches.open_batch(campaign)
    assert open_batch is not None
    open_batch.give_up()


@pytest.mark.parametrize(
    ("event", "log_status", "became", "subscription", "refused"),
    [
        ("email.complained", "complained", "COMPLAINED", "UNSUBSCRIBED", True),
        ("email.bounced", "bounced", "BOUNCED", "BOUNCED", False),
    ],
)
@pytest.mark.parametrize(
    ("moment", "before"),
    [
        (_uncertain, "PENDING"),
        (_cancelled, "UNKNOWN"),
        (_expired, "UNKNOWN"),
    ],
)
def test_a_report_after_a_lost_answer_ends_the_subscription(
    topic,
    sender,
    moment,
    before,
    event,
    log_status,
    became,
    subscription,
    refused,
):
    row = subscriber(topic, ADA)
    campaign = started(topic, sender)
    recipient = _lost_answer(campaign)
    moment(campaign)
    recipient.refresh_from_db()
    assert recipient.status == before

    _reported(recipient, event, bounce={"type": "Permanent"})

    row.refresh_from_db()
    recipient.refresh_from_db()
    log = EmailLog.objects.get(uuid=recipient.uuid)
    assert (log.status, recipient.status, row.status) == (
        log_status,
        became,
        subscription,
    )
    assert log.provider_message_id == str(recipient.uuid)
    assert EmailSuppression.objects.filter(
        address_hash=recipient.address_hash
    ).exists()
    assert optout.is_opted_out(ADA, CAMPAIGN) is refused
    assert audience.readers(topic) == []


def test_an_event_about_a_mail_that_has_not_left_waits_for_its_row(
    topic, sender
):
    row = subscriber(topic, ADA)
    campaign = started(topic, sender)
    recipient = _lost_answer(campaign)
    campaign.recipients.update(attempted_at=None)

    with pytest.raises(EmailLogNotFound):
        _complain(recipient)

    row.refresh_from_db()
    assert row.status == "ACTIVE"


def test_a_bounce_at_an_address_left_since_spares_the_subscription(
    topic, sender
):
    account = UserAccountFactory(email=ADA)
    row = subscriber(topic, "", user=account)
    campaign = started(topic, sender)
    [recipient] = _sent(campaign)
    account.email = "new@example.test"
    account.save()

    _bounce(recipient)

    row.refresh_from_db()
    assert row.status == "ACTIVE"


def _campaign_of(count: int, topic, staff) -> NewsletterCampaign:
    """A campaign being sent whose mail went to *count* mailboxes."""
    subscriber(topic, ADA)
    campaign = started(topic, staff)
    CampaignRecipient.objects.bulk_create(
        CampaignRecipient(
            campaign=campaign, address_hash=f"hash-{number}", language="el"
        )
        for number in range(count - 1)
    )
    return campaign


def _state(campaign) -> tuple[str, str]:
    campaign.refresh_from_db()
    return campaign.status, campaign.pause_reason


def test_over_four_in_a_hundred_bounces_pause_it(topic, sender):
    campaign = _campaign_of(100, topic, sender)
    rows = _sent(campaign)

    for row in rows[:4]:
        _bounce(row)
    assert _state(campaign) == ("SENDING", "")

    _bounce(rows[4])
    assert _state(campaign) == ("PAUSED", "BOUNCES")


def test_bounces_of_a_small_campaign_say_nothing(topic, sender):
    campaign = _campaign_of(99, topic, sender)

    for row in _sent(campaign)[:10]:
        _bounce(row)

    assert _state(campaign) == ("SENDING", "")


def test_the_second_complaint_pauses_it(topic, sender):
    campaign = _campaign_of(20, topic, sender)
    rows = _sent(campaign)

    _complain(rows[0])
    assert _state(campaign) == ("SENDING", "")

    _complain(rows[1])
    assert _state(campaign) == ("PAUSED", "COMPLAINTS")


def test_two_complaints_in_a_large_campaign_are_within_the_rate(topic, sender):
    campaign = _campaign_of(2500, topic, sender)
    rows = _sent(campaign)

    _complain(rows[0])
    _complain(rows[1])

    assert _state(campaign) == ("SENDING", "")


def _ended(topic, staff, *, days_ago: int) -> NewsletterCampaign:
    campaign = started(topic, staff)
    _sent(campaign)
    assert sending.finish(campaign.pk)
    NewsletterCampaign.objects.filter(pk=campaign.pk).update(
        finished_at=timezone.now() - timedelta(days=days_ago)
    )
    return campaign


def test_the_list_goes_with_the_email_log_and_its_numbers_stay(topic, sender):
    set_store_setting_int("EMAIL_LOG_RETENTION_DAYS", 30)
    subscriber(topic, ADA)
    subscriber(topic, "bob@example.test")
    old = _ended(topic, sender, days_ago=31)
    CampaignRecipient.objects.filter(campaign=old, subscription=None).delete()
    first = old.recipients.first()
    assert first is not None
    CampaignRecipient.objects.filter(pk=first.pk).update(
        status="SKIPPED", skip_reason="OPTED_OUT"
    )
    recent = _ended(topic, sender, days_ago=29)
    going = started(topic, sender)

    assert purge_expired_campaign_recipients() == {"deleted": 2}

    old.refresh_from_db()
    assert old.totals == {
        "SKIPPED:OPTED_OUT": 1,
        "SENT": 1,
        "DELIVERED": 0,
        "UNSUBSCRIBED": 0,
    }
    assert old.recipients.count() == 0
    assert (recent.recipients.count(), going.recipients.count()) == (2, 2)


def test_no_limit_keeps_the_list(topic, sender):
    set_store_setting_int("EMAIL_LOG_RETENTION_DAYS", 0)
    subscriber(topic, ADA)
    campaign = _ended(topic, sender, days_ago=5000)

    assert purge_expired_campaign_recipients() == {"deleted": 0}
    assert campaign.recipients.count() == 1


def test_the_data_export_lists_the_campaigns(topic, sender):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    subscriber(topic, "bob@example.test")
    campaign = started(topic, sender)
    [recipient, _other] = _sent(campaign)
    assert recipient.attempted_at is not None

    assert compile_user_data(account)["newsletter_campaigns"] == [
        {
            "campaign_id": campaign.pk,
            "subject": "Ανοιξιάτικες προσφορές",
            "language": "el",
            "chosen_by": [],
            "status": "SENT",
            "sent_at": recipient.attempted_at.isoformat(),
            "delivered_at": None,
            "unsubscribed_at": None,
        }
    ]
    # In the language of their mail, whatever the export runs in.
    NewsletterCampaign.objects.update(part={"bought": False, "language": "el"})
    with translation.override("en"):
        [listed] = compile_user_data(account)["newsletter_campaigns"]
    assert listed["chosen_by"] == [
        "Διαβάζει Ελληνικά",
        "Δεν έχει αγοράσει ποτέ από το κατάστημα",
    ]


def test_an_erasure_leaves_no_link_to_the_person(topic, sender):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    campaign = started(topic, sender)
    anonymise_and_delete_user(account)

    recipient = campaign.recipients.get()
    assert recipient.subscription_id is None
    assert recipient.address_hash == optout.address_hash(ADA)
