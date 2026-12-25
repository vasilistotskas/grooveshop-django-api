"""What the admin's pages say about a campaign's recipients: how many it will
reach, and how far it has got."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.db.models import Count
from django.utils import timezone
from django_stubs_ext import StrOrPromise

from core.utils.i18n import store_language
from newsletter import daily
from newsletter.audience import subscriber_languages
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
class Progress:
    #: How many recipients are in each state, by its name.
    lines: list[tuple[StrOrPromise, int]]
    total: int
    #: When it goes on, if the store's limit or the provider's was reached.
    waits_until: datetime | None


def progress(campaign: NewsletterCampaign) -> Progress | None:
    """How far a campaign that was sent has got; None for a draft, and once
    its recipients are deleted (``newsletter.tasks``)."""
    if campaign.status == NewsletterCampaign.Status.DRAFT:
        return None
    counts = dict(
        campaign.recipients.values_list("status")
        .annotate(count=Count("pk"))
        .order_by()
    )
    if not counts:
        return None
    return Progress(
        lines=[
            (status.label, counts[status])
            for status in CampaignRecipient.Status
            if status in counts
        ],
        total=sum(counts.values()),
        waits_until=daily.waits_until(campaign, timezone.now()),
    )
