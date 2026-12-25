"""What the Send page says before a campaign goes out: how many it will reach,
and which others may be in its way."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.utils import timezone

from core.utils.i18n import store_language
from newsletter import daily
from newsletter.audience import readers, subscriber_languages
from newsletter.mail import has_text
from newsletter.models import CampaignRecipient, NewsletterCampaign


@dataclass(frozen=True, slots=True)
class LanguageReach:
    name: str
    count: int


def reach(campaign: NewsletterCampaign) -> list[LanguageReach]:
    """How many will get the campaign in each language, if it is sent now:
    who reads one it has no text in gets the store's main one."""
    default = store_language()
    counts: Counter[str] = Counter()
    for language, count in subscriber_languages(campaign.topic).items():
        counts[language if has_text(campaign, language) else default] += count
    names = dict(settings.LANGUAGES)
    return [
        LanguageReach(name=str(names[code]), count=count)
        for code, count in sorted(counts.items())
    ]


@dataclass(frozen=True, slots=True)
class Ahead:
    """A campaign that may still be going out when another is to start."""

    name: str
    #: When it starts; None for the one being sent.
    starts: datetime | None
    #: On how many days it still goes out, at the store's daily limit.
    days: int


def ahead_of(campaign: NewsletterCampaign) -> list[Ahead]:
    """The one being sent and the scheduled ones, for whoever picks a time:
    one campaign is sent at a time."""
    Status = NewsletterCampaign.Status
    now = timezone.now()
    found = []
    for other in (
        NewsletterCampaign.objects.filter(
            status__in=(Status.SENDING, Status.SCHEDULED)
        )
        .exclude(pk=campaign.pk)
        .select_related("topic")
        .order_by("scheduled_for", "pk")
    ):
        if other.status == Status.SENDING:
            left = other.recipients.filter(
                status=CampaignRecipient.Status.PENDING
            ).count()
            found.insert(0, Ahead(str(other), None, daily.days_for(left, now)))
        else:
            starts = other.scheduled_for or now
            left = len(readers(other.topic))
            found.append(
                Ahead(str(other), starts, daily.days_for(left, starts))
            )
    return found
