"""The languages a topic's confirmed subscribers read."""

from __future__ import annotations

from collections import Counter

from django.db.models import Count

from core.utils.i18n import store_language
from user.models import SubscriptionTopic, UserSubscription


def subscriber_languages(topic: SubscriptionTopic) -> Counter[str]:
    """How many of *topic*'s active subscriptions read each language: the
    subscription's own, else the account's, else the store's."""
    rows = (
        UserSubscription.objects.filter(
            topic=topic, status=UserSubscription.SubscriptionStatus.ACTIVE
        )
        .values_list("language", "user__language_code")
        .annotate(count=Count("pk"))
        .order_by()
    )
    default = store_language()
    readers: Counter[str] = Counter()
    for own, account, count in rows:
        readers[own or account or default] += count
    return readers
