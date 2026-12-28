"""Factory sequences restart on each seed_all run. Shared rows survive."""

import pytest

from releases.factories import ReleaseFactory, WhatsNewEntryFactory
from user.factories.account import UserAccountFactory
from user.factories.subscription import UserSubscriptionFactory


@pytest.mark.django_db
def test_repeated_release():
    release = ReleaseFactory()
    assert ReleaseFactory(tag=release.tag).pk == release.pk


@pytest.mark.django_db
def test_repeated_entry():
    entry = WhatsNewEntryFactory()
    entry.set_current_language("en")
    entry.title = "Edited title"
    entry.save()
    assert (
        WhatsNewEntryFactory(entry_id=entry.entry_id, release=entry.release).pk
        == entry.pk
    )
    entry.refresh_from_db()
    assert entry.safe_translation_getter("title", language_code="en") == (
        "Edited title"
    )


@pytest.mark.django_db
def test_repeated_subscription():
    subscription = UserSubscriptionFactory(user=UserAccountFactory(image=None))
    assert (
        UserSubscriptionFactory(
            user=subscription.user, topic=subscription.topic
        ).pk
        == subscription.pk
    )
