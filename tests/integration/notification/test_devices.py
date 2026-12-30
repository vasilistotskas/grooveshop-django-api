from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from py_vapid.utils import b64urlencode
from rest_framework.test import APIClient

from notification.models.push import PushSubscription
from tests.utils.push import ENDPOINT, Browser
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer():
    switch_store_settings(WEB_PUSH_ENABLED=True)
    client = APIClient()
    client.force_authenticate(user=UserAccountFactory())
    return client


def register(client, endpoint=ENDPOINT, **keys):
    return client.post(
        reverse("push-subscribe"),
        {
            "endpoint": endpoint,
            "keys": {**Browser().keys, **keys},
            "language": "en",
        },
        format="json",
        HTTP_USER_AGENT="Mozilla/5.0 private Firefox/145.0",
    )


def test_only_device_metadata_leaves_the_store(customer):
    assert register(customer).status_code == 204
    device = PushSubscription.objects.get()
    assert register(customer).status_code == 204
    assert PushSubscription.objects.get().pk == device.pk
    assert device.family == "Firefox"
    response = customer.post(
        reverse("push-devices"), {"endpoint": ENDPOINT}, format="json"
    )
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": device.pk,
            "family": "Firefox",
            "language": "en",
            "lastDelivered": None,
            "created": response.data[0]["created"],
            "current": True,
        }
    ]
    assert customer.post(reverse("push-devices")).json()[0]["current"] is False
    assert (
        customer.delete(reverse("push-delete", args=[device.pk])).status_code
        == 204
    )
    assert not PushSubscription.objects.exists()


def test_a_shared_browser_belongs_only_to_the_last_subscriber(customer):
    assert register(customer).status_code == 204
    original = PushSubscription.objects.get()
    second = UserAccountFactory()
    other = APIClient()
    other.force_authenticate(user=second)
    assert (
        other.delete(reverse("push-delete", args=[original.pk])).status_code
        == 404
    )
    assert register(other).status_code == 204
    assert customer.post(reverse("push-devices")).json() == []
    assert (
        customer.post(
            reverse("push-unsubscribe"), {"endpoint": ENDPOINT}, format="json"
        ).status_code
        == 204
    )
    current = PushSubscription.objects.get()
    assert current.account == second
    assert current.pk != original.pk


def test_signout_and_feature_off(customer):
    assert register(customer).status_code == 204
    pk = PushSubscription.objects.get().pk
    switch_store_settings(WEB_PUSH_ENABLED=False)
    assert register(customer).status_code == 404
    assert customer.post(reverse("push-devices")).status_code == 404
    assert customer.delete(reverse("push-delete", args=[pk])).status_code == 404
    assert (
        customer.post(
            reverse("push-unsubscribe"), {"endpoint": ENDPOINT}, format="json"
        ).status_code
        == 204
    )
    assert not PushSubscription.objects.exists()
    switch_store_settings(WEB_PUSH_ENABLED=True)
    customer.force_authenticate(user=UserAccountFactory())
    assert register(customer).status_code == 204
    assert PushSubscription.objects.get().pk != pk


def test_guest_gets_no_access(customer):
    client = APIClient()
    for route in ("push-devices", "push-unsubscribe", "push-subscribe"):
        assert client.post(reverse(route)).status_code == 401
    assert client.delete(reverse("push-delete", args=[1])).status_code == 401


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/a",
        "https://fcm.googleapis.com:443/a",
        "https://user@fcm.googleapis.com/a",
        "https://fcm.googleapis.com.evil.example/a",
        "https://127.0.0.1/a",
        "https://notpush.apple.com/a",
        "https://push.apple.com/a",
        "https://a.fcm.googleapis.com/a",
        "https://evil.example\\@a.push.apple.com/a",
        "https://[bad/a",
        "https://fcm.googleapis.com/a#x",
        "https://fcm.googleapis.com:/a",
    ],
)
def test_refuse_endpoint(customer, endpoint):
    response = register(customer, endpoint)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid"
    assert not PushSubscription.objects.exists()


@pytest.mark.parametrize(
    "keys",
    [
        {"auth": b64urlencode(bytes(15))},
        {"auth": "!" * 22},
        # The other base64 alphabet, which no browser sends.
        {"auth": "+/" + "A" * 20},
        {"p256dh": b64urlencode(b"\x04" + bytes(64))},
        {"p256dh": "bad"},
    ],
)
def test_bad_keys(customer, keys):
    response = register(customer, **keys)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid"
    assert not PushSubscription.objects.exists()


def test_limit_and_long_endpoints(customer, settings):
    settings.PUSH_DEVICES_PER_ACCOUNT = 2
    for host in [
        "updates.push.services.mozilla.com",
        "one.push.apple.com",
        "two.notify.windows.com",
    ]:
        assert (
            register(
                customer, "https://" + host + "/" + ("a" * 4000)
            ).status_code
            == 204
        )
        if PushSubscription.objects.count() == 2 and host.startswith("one"):
            first, second = PushSubscription.objects.order_by("pk")
            first.last_delivered = timezone.now()
            first.save()
            second.last_delivered = timezone.now() - timedelta(days=2)
            second.save()
    assert list(
        PushSubscription.objects.order_by("pk").values_list(
            "last_delivered", flat=True
        )
    ) == [first.last_delivered, None]


def test_a_new_device_outlasts_one_that_stopped_answering(customer, settings):
    settings.PUSH_DEVICES_PER_ACCOUNT = 2
    assert register(customer, ENDPOINT + "old").status_code == 204
    PushSubscription.objects.update(
        last_delivered=timezone.now() - timedelta(days=170),
        subscribed=timezone.now() - timedelta(days=200),
    )
    assert register(customer, ENDPOINT + "new").status_code == 204
    new = PushSubscription.objects.get(endpoint=ENDPOINT + "new")
    assert register(customer, ENDPOINT + "third").status_code == 204
    assert sorted(
        PushSubscription.objects.values_list("endpoint", flat=True)
    ) == [new.endpoint, ENDPOINT + "third"]
