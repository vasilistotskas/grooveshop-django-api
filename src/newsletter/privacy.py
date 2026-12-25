"""What a data export (``user.services.gdpr``) lists of the campaigns a person
was on the list of. An erasure needs nothing from here: it deletes their
subscriptions, which clears the rows' link to them."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db.models import Q, QuerySet
from django.utils import translation

from emails import optout
from newsletter.audience import describe
from newsletter.models import CampaignRecipient
from newsletter.part import Part
from user.models import UserSubscription


def _chosen_by(recipient: CampaignRecipient) -> list[str]:
    """The conditions the person was chosen by, in the language of their
    mail; none when the whole topic got the campaign."""
    with translation.override(recipient.language):
        return list(describe(Part.read(recipient.campaign.part)).values())


def export_campaigns(
    subscriptions: QuerySet[UserSubscription], verified_emails: Iterable[str]
) -> list[dict[str, Any]]:
    """The campaigns sent, or not, to one of the person's *subscriptions* or
    verified addresses. A row holds the address's hash only."""
    recipients = CampaignRecipient.objects.filter(
        Q(subscription__in=subscriptions)
        | Q(
            address_hash__in=[
                optout.address_hash(email) for email in verified_emails
            ]
        )
    )
    return [
        {
            "campaign_id": each.campaign_id,
            "subject": each.campaign.safe_translation_getter(
                "subject", language_code=each.language, any_language=True
            ),
            "language": each.language,
            "chosen_by": _chosen_by(each),
            "status": each.status,
            "sent_at": (
                each.attempted_at.isoformat() if each.attempted_at else None
            ),
            "delivered_at": (
                each.delivered_at.isoformat() if each.delivered_at else None
            ),
            "unsubscribed_at": (
                each.unsubscribed_at.isoformat()
                if each.unsubscribed_at
                else None
            ),
        }
        for each in recipients.select_related("campaign").prefetch_related(
            "campaign__translations"
        )
    ]
