import json
from datetime import timedelta

import pytest
from django.core import serializers
from django.utils import timezone

from notification.models import PushSubscription
from notification.tasks import purge_stale_push_subscriptions
from tests.utils.push import ENDPOINT, Browser
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user, compile_user_data

pytestmark = pytest.mark.django_db


def test_only_the_customers_device_metadata_is_exported():
    user = UserAccountFactory()
    browser = Browser()
    mine = browser.register(user)
    browser.register(UserAccountFactory(), endpoint=ENDPOINT + "other")
    data = compile_user_data(user)
    assert data["push_subscriptions"] == [
        {
            "id": mine.pk,
            "family": "Firefox",
            "language": "en",
            "created": mine.created.isoformat(),
            "subscribed": mine.subscribed.isoformat(),
            "last_delivered": None,
        }
    ]
    for output in (
        json.dumps(data, default=str),
        serializers.serialize("json", [mine]),
    ):
        for secret in (
            mine.endpoint,
            mine.digest,
            mine.session_key,
            mine.p256dh,
            mine.auth,
        ):
            assert secret not in output


@pytest.mark.parametrize("erase", [True, False])
def test_erasure_and_account_deletion_remove_devices(erase):
    user = UserAccountFactory()
    browser = Browser()
    browser.register(user)
    other = browser.register(UserAccountFactory(), endpoint=ENDPOINT + "other")
    if erase:
        anonymise_and_delete_user(user)
    else:
        user.delete()
    assert list(PushSubscription.objects.all()) == [other]


def test_both_delivery_and_resubscription_restart_retention(settings):
    settings.PUSH_SUBSCRIPTION_RETENTION_DAYS = 7
    settings.RETENTION_PURGE_BATCH_SIZE = 1
    user = UserAccountFactory()
    browser = Browser()
    never, old, fresh, renewed = [
        browser.register(user, endpoint=ENDPOINT + suffix)
        for suffix in ("1", "2", "3", "4")
    ]
    then = timezone.now() - timedelta(days=8)
    PushSubscription.objects.update(
        created=then, subscribed=then, last_delivered=then
    )
    PushSubscription.objects.filter(pk=never.pk).update(last_delivered=None)
    PushSubscription.objects.filter(pk=fresh.pk).update(
        last_delivered=timezone.now()
    )
    assert browser.register(user, endpoint=renewed.endpoint).pk == renewed.pk
    assert purge_stale_push_subscriptions.run() == 2
    assert list(PushSubscription.objects.order_by("pk")) == [fresh, renewed]
    assert not PushSubscription.objects.filter(pk=old.pk).exists()
