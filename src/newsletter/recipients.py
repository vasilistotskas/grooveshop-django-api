"""The languages a topic's confirmed subscribers read."""

from __future__ import annotations

from collections import Counter

from core.utils.i18n import get_user_language
from user.models import SubscriptionTopic, UserSubscription


def subscriber_languages(topic: SubscriptionTopic) -> Counter[str]:
    """How many of *topic*'s active subscriptions read each language: the
    subscription's own, else the account's, else the store's."""
    subscriptions = (
        UserSubscription.objects.filter(
            topic=topic, status=UserSubscription.SubscriptionStatus.ACTIVE
        )
        .select_related("user")
        .only("language", "user__language_code")
    )
    return Counter(
        each.language or get_user_language(each.user)
        for each in subscriptions.iterator()
    )
