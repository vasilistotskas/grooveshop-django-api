"""What the mail provider reports about a campaign's mail after it took it:
an address that does not exist, or a person who marked it as spam.

Both end the subscription, and too many of either pause the campaign: the
provider may stop a store's whole account over them, order mail included.
"""

from __future__ import annotations

from uuid import UUID

from django.db import transaction
from django.utils import timezone

from emails.models import EmailLog
from emails.status import Status as Reported
from newsletter import sending
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
    PauseReason,
)
from user.services import subscription as subscriptions

Status = CampaignRecipient.Status

#: Resend may close an account over 4% bounces or 0.08% spam complaints
#: (https://resend.com/legal/acceptable-use).
MAX_BOUNCED = 0.04
MAX_COMPLAINED = 0.0008
#: Below this many sent, a rate of bounces says nothing yet.
BOUNCES_JUDGED_FROM = 100
#: One complaint among a few hundred is over the rate, and is one person.
COMPLAINTS_JUDGED_FROM = 2

#: The mail the provider took.
WENT_OUT = (Status.SENT, Status.BOUNCED, Status.COMPLAINED)


def may_have_left(log: EmailLog) -> bool:
    """Whether a request with *log*'s mail was made whose answer is not known
    (``EmailType.may_have_left``): while the batch is uncertain, and for good
    once its recipients are ``UNKNOWN``."""
    return CampaignRecipient.objects.filter(
        uuid=log.uuid, attempted_at__isnull=False
    ).exists()


def record_delivery(log: EmailLog) -> None:
    """The recipient's server took *log*'s mail (``EmailType.on_delivered``)."""
    CampaignRecipient.objects.filter(
        uuid=log.uuid, delivered_at__isnull=True
    ).update(delivered_at=timezone.now())


def record_unsubscribe(mail_uuid: UUID) -> None:
    """Somebody unsubscribed through this mail (``EmailType.on_unsubscribe``).
    Repeating it keeps the first time."""
    CampaignRecipient.objects.filter(
        uuid=mail_uuid, unsubscribed_at__isnull=True
    ).update(unsubscribed_at=timezone.now())


def record_refusal(log: EmailLog, reported: Reported) -> None:
    """Apply a permanent bounce or a complaint about *log*'s mail
    (``EmailType.on_refusal``), in the event's own transaction.

    Any other report ends no subscription: an address on the provider's own
    list has its hold on the suppression list (``emails.suppression``), and a
    mail the provider could not send says nothing of the address.
    A test send, and a mail whose recipient's row the retention sweep has
    deleted, have no row and change nothing here.
    """
    if reported not in (Reported.BOUNCED, Reported.COMPLAINED):
        return
    recipient = CampaignRecipient.objects.filter(uuid=log.uuid).first()
    if recipient is None:
        return
    # Before the counts: two events at once must not each miss the other's.
    campaign = NewsletterCampaign.objects.select_for_update(no_key=True).get(
        pk=recipient.campaign_id
    )
    bounced = reported == Reported.BOUNCED
    CampaignRecipient.objects.filter(pk=recipient.pk).update(
        status=Status.BOUNCED if bounced else Status.COMPLAINED,
        skip_reason="",
    )
    if bounced:
        subscriptions.end_bounced(log.recipient_hash, campaign.topic_id)
    else:
        subscriptions.end_topic(log.recipient_hash, campaign.topic_id)
    if reason := _too_many(campaign):
        sending.pause_for(campaign.pk, reason)


@transaction.atomic
def judge_batch(campaign_id: int, number: int) -> PauseReason | None:
    """Pause the campaign over the reports that came before the answer to
    batch *number* was recorded, and so were judged against too few sent. One
    without any is left alone: whoever pressed Continue after such a pause
    has accepted the reports before it."""
    campaign = NewsletterCampaign.objects.select_for_update(no_key=True).get(
        pk=campaign_id
    )
    if not campaign.recipients.filter(
        batch=number, status__in=(Status.BOUNCED, Status.COMPLAINED)
    ).exists():
        return None
    reason = _too_many(campaign)
    if reason and sending.pause_for(campaign_id, reason):
        return reason
    return None


def _too_many(campaign: NewsletterCampaign) -> PauseReason | None:
    sent = campaign.recipients.filter(status__in=WENT_OUT).count()
    bounced = campaign.recipients.filter(status=Status.BOUNCED).count()
    complained = campaign.recipients.filter(status=Status.COMPLAINED).count()
    if (
        complained >= COMPLAINTS_JUDGED_FROM
        and complained > sent * MAX_COMPLAINED
    ):
        return PauseReason.COMPLAINTS
    if sent >= BOUNCES_JUDGED_FROM and bounced > sent * MAX_BOUNCED:
        return PauseReason.BOUNCES
    return None
