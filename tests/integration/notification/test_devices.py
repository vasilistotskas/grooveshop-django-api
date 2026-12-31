from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from allauth.account.signals import password_changed
from allauth.usersessions.models import UserSession
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from py_vapid.utils import b64urlencode
from rest_framework import status
from rest_framework.test import APIClient

from core.api.tokens import SessionTokenStrategy, session_key_of
from core.session_store import SessionStore
from notification.models.push import PushSubscription
from notification.throttles import PushThrottle
from notification.views.push import PushDeviceSerializer
from tests.utils.login import signed_in_token
from tests.utils.push import ENDPOINT, Browser
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from user.models import UserAccount
from user.services import logins

pytestmark = pytest.mark.django_db


def signed_in(client, user):
    """*client* as *user*'s app: signed in with an API token of theirs."""
    token, _ = signed_in_token(user)
    client.force_authenticate(user=user, token=token)
    return client


@pytest.fixture
def customer():
    switch_store_settings(WEB_PUSH_ENABLED=True)
    return signed_in(APIClient(), UserAccountFactory())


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
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT
    device = PushSubscription.objects.get()
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT
    assert PushSubscription.objects.get().pk == device.pk
    assert device.family == "Firefox"
    response = customer.post(
        reverse("push-devices"), {"endpoint": ENDPOINT}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK
    [listed] = response.json()
    assert parse_datetime(listed.pop("created")) == device.created
    assert listed == {
        "id": device.pk,
        "family": "Firefox",
        "language": "en",
        "lastDelivered": None,
        "current": True,
    }
    assert customer.post(reverse("push-devices")).json()[0]["current"] is False
    assert (
        customer.delete(reverse("push-delete", args=[device.pk])).status_code
        == status.HTTP_204_NO_CONTENT
    )
    assert not PushSubscription.objects.exists()


def test_a_shared_browser_belongs_only_to_the_last_subscriber(customer):
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT
    original = PushSubscription.objects.get()
    second = UserAccountFactory()
    other = signed_in(APIClient(), second)
    assert (
        other.delete(reverse("push-delete", args=[original.pk])).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert register(other).status_code == status.HTTP_204_NO_CONTENT
    assert customer.post(reverse("push-devices")).json() == []
    assert (
        customer.post(
            reverse("push-unsubscribe"), {"endpoint": ENDPOINT}, format="json"
        ).status_code
        == status.HTTP_204_NO_CONTENT
    )
    current = PushSubscription.objects.get()
    assert current.account == second
    assert current.pk != original.pk


def test_signout_and_feature_off(customer):
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT
    pk = PushSubscription.objects.get().pk
    switch_store_settings(WEB_PUSH_ENABLED=False)
    assert register(customer).status_code == status.HTTP_404_NOT_FOUND
    assert (
        customer.post(reverse("push-devices")).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        customer.delete(reverse("push-delete", args=[pk])).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        customer.post(
            reverse("push-unsubscribe"), {"endpoint": ENDPOINT}, format="json"
        ).status_code
        == status.HTTP_204_NO_CONTENT
    )
    assert not PushSubscription.objects.exists()
    switch_store_settings(WEB_PUSH_ENABLED=True)
    signed_in(customer, UserAccountFactory())
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT
    assert PushSubscription.objects.get().pk != pk


def test_guest_gets_no_access(customer):
    client = APIClient()
    for route in ("push-devices", "push-unsubscribe", "push-subscribe"):
        assert (
            client.post(reverse(route)).status_code
            == status.HTTP_401_UNAUTHORIZED
        )
    assert (
        client.delete(reverse("push-delete", args=[1])).status_code
        == status.HTTP_401_UNAUTHORIZED
    )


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
        "https://" + "a" * 64 + ".push.apple.com/a",
        "https://a..push.apple.com/a",
        "https://-a.push.apple.com/a",
    ],
)
def test_refuse_endpoint(customer, endpoint):
    response = register(customer, endpoint)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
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
    assert response.status_code == status.HTTP_400_BAD_REQUEST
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
            == status.HTTP_204_NO_CONTENT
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
    assert (
        register(customer, ENDPOINT + "old").status_code
        == status.HTTP_204_NO_CONTENT
    )
    PushSubscription.objects.update(
        last_delivered=timezone.now() - timedelta(days=170),
        subscribed=timezone.now() - timedelta(days=200),
    )
    assert (
        register(customer, ENDPOINT + "new").status_code
        == status.HTTP_204_NO_CONTENT
    )
    new = PushSubscription.objects.get(endpoint=ENDPOINT + "new")
    assert (
        register(customer, ENDPOINT + "third").status_code
        == status.HTTP_204_NO_CONTENT
    )
    assert sorted(
        PushSubscription.objects.values_list("endpoint", flat=True)
    ) == [new.endpoint, ENDPOINT + "third"]


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://jmt17.google.com/fcm/send/abc",
        "https://" + "a" * 63 + ".push.apple.com/a",
    ],
    ids=["chrome_beta_and_chromium", "longest_label"],
)
def test_accept_endpoint(customer, endpoint):
    assert (
        register(customer, endpoint).status_code == status.HTTP_204_NO_CONTENT
    )


@pytest.mark.parametrize(
    "route",
    ["push-subscribe", "push-unsubscribe", "push-devices", "push-delete"],
)
def test_the_device_routes_share_one_budget(customer, monkeypatch, route):
    monkeypatch.setattr(
        PushThrottle,
        "THROTTLE_RATES",
        {**PushThrottle.THROTTLE_RATES, PushThrottle.scope: "1/minute"},
    )
    assert register(customer).status_code == status.HTTP_204_NO_CONTENT

    if route == "push-delete":
        response = customer.delete(reverse(route, args=[1]))
    else:
        response = customer.post(reverse(route))

    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def _password_changed(user, session_key):
    user.set_password("another-passphrase")
    user.save()
    password_changed.send(sender=UserAccount, request=None, user=user)


def _deactivated(user, session_key):
    user.is_active = False
    user.save()


def _signed_out(user, session_key):
    logins.clear_up([session_key])
    SessionStore().delete(session_key)


def _expired(user, session_key):
    Session.objects.filter(session_key=session_key).update(
        expire_date=timezone.now()
    )


@pytest.fixture(params=["token", "session"])
def app(request, settings):
    """A customer, a client signed in as them and the key of the session
    that is its login, as each way of signing a request in."""
    # The engine of production; the suite's conftest sets Django's own.
    settings.SESSION_ENGINE = "core.session_store"
    switch_store_settings(WEB_PUSH_ENABLED=True)
    user = UserAccountFactory()
    client = APIClient()
    if request.param == "token":
        token, key = signed_in_token(user)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        return user, client, session_key_of(token)
    client.force_login(user)
    return user, client, client.session.session_key


@pytest.mark.parametrize(
    "ending", [_password_changed, _deactivated, _signed_out, _expired]
)
def test_a_registration_overtaken_by_the_end_of_its_login_is_refused(
    app, ending
):
    """The request is authenticated already when the login ends."""
    user, client, session_key = app

    def meanwhile(agent):
        ending(UserAccount.objects.get(pk=user.pk), session_key)
        return "Firefox"

    # Read by the view after it has authenticated, before it registers.
    with patch(
        "notification.views.push.browser_family", side_effect=meanwhile
    ) as ran:
        response = register(client)

    ran.assert_called_once()
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json()["code"] == "not_authenticated"
    assert not PushSubscription.objects.exists()


def _another_token(user, session_key):
    """What a changed email address does for the session that changed it."""
    request = SimpleNamespace(session=SessionStore(session_key), user=user)
    logins.end_other_logins(request, user)
    assert SessionTokenStrategy().create_access_token(request)


def _another_key(user, session_key):
    session = SessionStore(session_key)
    assert session.get(SESSION_KEY) == str(user.pk)
    session.cycle_key()


@pytest.mark.parametrize("change", [_another_token, _another_key])
def test_a_registration_goes_to_a_login_that_goes_on(
    customer, settings, change
):
    """The request came with a token, or by a key, that its session has no
    longer."""
    settings.SESSION_ENGINE = "core.session_store"
    user = UserAccountFactory()
    token, key = signed_in_token(user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    session_key = session_key_of(token)

    def meanwhile(agent):
        change(user, session_key)
        return "Firefox"

    with patch(
        "notification.views.push.browser_family", side_effect=meanwhile
    ) as ran:
        response = register(client)

    ran.assert_called_once()
    assert response.status_code == status.HTTP_204_NO_CONTENT
    [session] = Session.objects.filter(
        session_key__in=UserSession.objects.filter(user=user).values(
            "session_key"
        )
    )
    assert PushSubscription.objects.get().session_key == session.session_key


def test_either_login_registers(app):
    user, client, session_key = app

    assert register(client).status_code == status.HTTP_204_NO_CONTENT
    device = PushSubscription.objects.get()
    assert (device.account, device.session_key) == (user, session_key)


def test_the_schema_promises_every_field_of_a_device():
    assert all(
        field.read_only for field in PushDeviceSerializer().fields.values()
    )
